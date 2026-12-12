"""Batched FFT and streaming overlap-add for LFM's 24 kHz waveform."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter

import numpy as np
from scipy.fft import irfft

from .audio_synthesis import FFT_SIZE, HOP, ISTFT_TAIL, STFT_PER_CODE

BINS = FFT_SIZE // 2 + 1
FEATURES = 2 * BINS


@lru_cache(maxsize=1)
def _library():
    source = Path(__file__).with_name('waveform_pcm.c')
    identity = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    directory = source.parents[2] / 'build/zu3eg/pc_waveform'
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / f'waveform_{identity}.so'
    if not output.is_file():
        descriptor,name = tempfile.mkstemp(prefix='waveform_',suffix='.so',dir=directory)
        os.close(descriptor)
        temporary = Path(name)
        try:
            subprocess.run(['cc', '-std=c11', '-O3', '-march=native', '-ffp-contract=off',
                            '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
                            str(source), '-lm', '-o', str(temporary)], check=True)
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
    lib = ctypes.CDLL(str(output))
    lib.otpu_wave_add.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_size_t] * 2
    lib.otpu_wave_add.restype = None
    lib.otpu_wave_pcm.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_size_t]
    lib.otpu_wave_pcm.restype = None
    lib.otpu_wave_phrase.argtypes = [ctypes.c_void_p,ctypes.c_size_t,ctypes.c_size_t]
    lib.otpu_wave_phrase.restype = ctypes.c_size_t
    return lib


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
    """Prepare the native library and reusable window tables before a request."""
    _library()
    _windows(500 * STFT_PER_CODE)


class WaveformReconstructor:
    """Consume each STFT row once and finalize the exact same-padded tail."""
    def __init__(self, codec_capacity=500, *, workers=2, batch_rows=128):
        begin = perf_counter()
        if codec_capacity < 1 or workers < 1 or batch_rows < 1:
            raise ValueError('Positive reconstruction limits required')
        self.capacity = codec_capacity * STFT_PER_CODE
        self.library = _library()
        self.window, self.power, self.envelope, self.inverse = _windows(self.capacity)
        self.signal = np.zeros(self.capacity * HOP + FFT_SIZE, np.float64)
        self.pcm = np.empty(self.capacity * HOP, '<i2')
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
            self.library.otpu_wave_add(self.signal.ctypes.data, frames.ctypes.data,
                                      self.window.ctypes.data, self.rows, count)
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
        self.library.otpu_wave_pcm(self.signal[offset:].ctypes.data,
            self.inverse[offset:].ctypes.data, self.pcm[start:].ctypes.data, end - start)
        self.samples = end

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
            self.library.otpu_wave_pcm(self.signal[offset:].ctypes.data,
                inverse.ctypes.data, self.pcm[start:].ctypes.data, end - start)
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
            end = self.library.otpu_wave_phrase(self.pcm.ctypes.data, self.sent, self.samples)
        pcm = self.pcm[self.sent:end].tobytes()
        self.sent = end
        self.seconds += perf_counter() - begin
        return pcm
