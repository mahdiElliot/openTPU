"""Batched FFT and streaming overlap-add for LFM's 24 kHz waveform."""
from __future__ import annotations

from functools import lru_cache
from time import perf_counter

import numpy as np
from scipy.fft import irfft

from .audio_synthesis import (FFT_SIZE,HOP,ISTFT_TAIL,STFT_PER_CODE,
                              LEVEL_WINDOW,MIN_PAUSE_WINDOWS,MIN_PHRASE_WINDOWS)

BINS = FFT_SIZE // 2 + 1
FEATURES = 2 * BINS


def _phrase_end(pcm,start,end):
    """Apply the existing PCM pause rule with vectorized 20-ms window statistics."""
    count=(end-start)//LEVEL_WINDOW
    if count<MIN_PHRASE_WINDOWS+MIN_PAUSE_WINDOWS:
        return start
    blocks=pcm[start:start+count*LEVEL_WINDOW].reshape(count,LEVEL_WINDOW)
    # Every squared int16 sample and each window sum is exactly representable
    # in float64, preserving the former sequential double-precision reduction.
    rms=np.sqrt(np.einsum('ij,ij->i',blocks,blocks,dtype=np.float64)/LEVEL_WINDOW)
    peaks=np.maximum(blocks.max(axis=1).astype(np.int32),
                     -blocks.min(axis=1).astype(np.int32))
    quiet=(rms<=min(196.,float(rms.max())*.04))&(peaks<=786)
    active=np.flatnonzero(~quiet)
    if not len(active):
        return start
    intervals=np.flatnonzero(np.diff(np.r_[False,quiet,False])).reshape(-1,2)
    if not len(intervals):
        return start
    left,right=intervals.T
    voiced=np.r_[0,np.cumsum(~quiet)]
    eligible=(right-left>=MIN_PAUSE_WINDOWS)&(left-active[0]>=MIN_PHRASE_WINDOWS)&(voiced[left]>=12)
    matches=np.flatnonzero(eligible)
    if not len(matches):
        return start
    last=matches[-1]
    return start+int((left[last]+right[last])*LEVEL_WINDOW//2)


@lru_cache(maxsize=4)
def _windows(capacity):
    window = np.hanning(FFT_SIZE + 1)[:-1]
    power = window * window
    # Four windows overlap at HOP=FFT_SIZE/4. Build the denominator once,
    # including the start of the stream and two future hops for final flushing.
    phases = power.reshape(4, HOP)
    envelope = np.tile(phases.sum(axis=0), capacity + 4)
    for count in range(1, 4):
        envelope[(count - 1) * HOP:count * HOP] = phases[:count].sum(axis=0)
    inverse = 1.0 / np.maximum(envelope, 1e-12)
    for array in (window, power, envelope, inverse):
        array.flags.writeable = False
    return window, power, envelope, inverse


def prepare():
    """Prepare reusable NumPy window tables before a request."""
    _windows(500 * STFT_PER_CODE)


class WaveformReconstructor:
    """Consume each STFT row once and finalize the exact same-padded tail."""
    def __init__(self, codec_capacity=500, *, workers=2, batch_rows=128):
        begin = perf_counter()
        if codec_capacity < 1 or workers < 1 or batch_rows < 1:
            raise ValueError('Positive reconstruction limits required')
        self.capacity = codec_capacity * STFT_PER_CODE
        self.window, self.power, self.envelope, self.inverse = _windows(self.capacity)
        self.signal = np.zeros(self.capacity * HOP + FFT_SIZE, np.float64)
        self.pcm = np.empty(self.capacity * HOP, '<i2')
        self.pcm_work = np.empty(self.capacity * HOP,np.float64)
        self.features = np.empty((batch_rows, FEATURES), np.float64)
        self.magnitude = np.empty((batch_rows, BINS), np.float64)
        self.spectrum = np.empty((batch_rows, BINS), np.complex128)
        self.rows = self.samples = self.sent = 0
        self.workers, self.batch_rows = workers, batch_rows
        self.finished = False
        self.seconds = perf_counter() - begin

    def append(self, first_row, features):
        begin = perf_counter()
        values = np.asarray(features)
        if (self.finished or first_row != self.rows or values.ndim != 2
                or values.shape[1] != FEATURES or not len(values)
                or self.rows + len(values) > self.capacity or not np.isfinite(values).all()):
            raise ValueError('Invalid or out-of-order STFT rows')
        for first in range(0, len(values), self.batch_rows):
            count = min(self.batch_rows, len(values) - first)
            work = self.features[:count]
            np.copyto(work, values[first:first + count])
            spectrum, magnitude = self.spectrum[:count], self.magnitude[:count]
            np.exp(work[:, :BINS], out=magnitude)
            np.cos(work[:, BINS:], out=spectrum.real)
            np.sin(work[:, BINS:], out=spectrum.imag)
            np.multiply(spectrum, magnitude, out=spectrum)
            frames = irfft(spectrum, n=FFT_SIZE, axis=-1, workers=self.workers,
                           overwrite_x=True)
            if not np.isfinite(frames).all():
                raise ValueError('Nonfinite reconstructed waveform')
            np.multiply(frames,self.window,out=frames)
            # Keep the original chronological addition order for samples where
            # windows overlap; each row's samples run as one NumPy operation.
            for row in range(count):
                offset=(self.rows+row)*HOP
                self.signal[offset:offset+FFT_SIZE]+=frames[row]
            self.rows += count
        end = max(0, self.rows * HOP - ISTFT_TAIL)
        self._convert(end)
        self.seconds += perf_counter() - begin
        return end

    def _convert(self, end):
        if end <= self.samples:
            return
        start = self.samples
        offset = start + ISTFT_TAIL
        self._write_pcm(start,end,self.inverse[offset:offset+end-start])
        self.samples = end

    def _write_pcm(self,start,end,inverse):
        size=end-start
        offset=start+ISTFT_TAIL
        work=self.pcm_work[:size]
        np.multiply(self.signal[offset:offset+size],inverse,out=work)
        work*=2.
        np.clip(work,-.98,.98,out=work)
        work*=32767.
        # Assignment to int16 truncates toward zero, matching the previous PCM
        # conversion after clipping has bounded every value.
        self.pcm[start:end]=work

    def finish(self, rows):
        begin = perf_counter()
        if self.finished or rows != self.rows:
            raise ValueError('Reconstruction ended at the wrong STFT row')
        if self.rows:
            self._convert(max(0, self.rows * HOP - ISTFT_TAIL))
            start = self.samples
            end = self.rows * HOP
            offset = start + ISTFT_TAIL
            envelope = self.envelope[offset:offset + end - start].copy()
            # The cached envelope includes future windows. Remove the two
            # future hops that touch the final half-window.
            at = offset - self.rows * HOP
            envelope -= self.power[at:at + len(envelope)]
            if at + len(envelope) > HOP:
                first = max(0, HOP - at)
                envelope[first:] -= self.power[max(0, at - HOP):at + len(envelope) - HOP]
            inverse = 1.0 / np.maximum(envelope, 1e-12)
            self._write_pcm(start,end,inverse)
            self.samples = end
        self.finished = True
        self.seconds += perf_counter() - begin
        return self.samples

    def take_phrase(self, *, final=False):
        begin = perf_counter()
        if final:
            if not self.finished:
                raise ValueError('The final waveform has not been flushed')
            end = self.samples
        else:
            end = _phrase_end(self.pcm,self.sent,self.samples)
        pcm = self.pcm[self.sent:end].tobytes()
        self.sent = end
        self.seconds += perf_counter() - begin
        return pcm
