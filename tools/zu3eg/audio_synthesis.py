"""Reconstruct speech from causal codec prefixes without replaying old samples."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from time import monotonic

import numpy as np

SAMPLE_RATE = 24000
STFT_PER_CODE = 6
FFT_SIZE, HOP = 1280, 320
ISTFT_TAIL = (FFT_SIZE - HOP) // 2
FIRST_CHUNK_CODES, CHUNK_CODES = 20, 8
LEVEL_WINDOW = SAMPLE_RATE // 50
MIN_PAUSE_WINDOWS = 17
MIN_PHRASE_WINDOWS = 32


def stft_windows(features, window):
    bins = FFT_SIZE // 2 + 1
    spectrum = np.exp(features[:, :bins]) * np.exp(1j * features[:, bins:])
    return np.fft.irfft(spectrum.T, FFT_SIZE, axis=0) * window[:, None]


def reconstruct(features):
    """The model's same-padded inverse STFT at 24 kHz."""
    window = np.hanning(FFT_SIZE + 1)[:-1]
    frames = stft_windows(features, window)
    size = (len(features) - 1) * HOP + FFT_SIZE
    wave, envelope = np.zeros(size), np.zeros(size)
    for index in range(len(features)):
        span = slice(index * HOP, index * HOP + FFT_SIZE)
        wave[span] += frames[:, index]
        envelope[span] += window ** 2
    trim = slice(ISTFT_TAIL, -ISTFT_TAIL)
    return (wave[trim] / np.maximum(envelope[trim], 1e-12)).astype(np.float32)


class WaveformHistory:
    """Overlap-add only the new windows, in the same order as full synthesis."""
    def __init__(self, capacity):
        size = (capacity * STFT_PER_CODE - 1) * HOP + FFT_SIZE
        self.signal = np.zeros(size)
        self.envelope = np.zeros(size)
        self.window = np.hanning(FFT_SIZE + 1)[:-1]
        self.power = self.window ** 2
        self.rows = 0

    def append(self, features):
        windows = stft_windows(features, self.window)
        for j in range(len(features)):
            start = (self.rows + j) * HOP
            span = slice(start, start + FFT_SIZE)
            self.signal[span] += windows[:, j]
            self.envelope[span] += self.power
        self.rows += len(features)
        span = slice(ISTFT_TAIL, self.rows * HOP + ISTFT_TAIL)
        return (self.signal[span] / np.maximum(self.envelope[span], 1e-12)).astype(np.float32)


def voice_pcm(wave):
    """Convert the native voice with a constant gain across the reply."""
    return (np.clip(wave * 2, -.98, .98) * 32767).astype('<i2')


def phrase_boundary(wave, start, end):
    """Choose the middle of a sustained quiet interval after audible speech."""
    count = (end - start) // LEVEL_WINDOW
    if count < MIN_PAUSE_WINDOWS:
        return start
    blocks = wave[start:start + count * LEVEL_WINDOW].reshape(count, LEVEL_WINDOW)
    rms = np.sqrt(np.mean(blocks ** 2, axis=1))
    peaks = np.max(np.abs(blocks), axis=1)
    quiet = (rms <= min(.003, float(rms.max()) * .04)) & (peaks <= .012)
    active = np.flatnonzero(~quiet)
    if not len(active):
        return start
    voiced = np.r_[0, np.cumsum(~quiet)]
    changes = np.flatnonzero(np.diff(np.r_[False, quiet, False])).reshape(-1, 2)
    for left, right in reversed(changes):
        if (right - left >= MIN_PAUSE_WINDOWS and left - active[0] >= MIN_PHRASE_WINDOWS
                and voiced[left] >= 12):
            return start + ((left + right) // 2) * LEVEL_WINDOW
    return start


def trim_phrase_padding(pcm):
    """Keep speech samples intact while shortening long quiet edges."""
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.int32)
    if not len(samples) or not np.any(samples):
        return b''
    padded = np.pad(np.abs(samples), (0, -len(samples) % LEVEL_WINDOW))
    peaks = padded.reshape(-1, LEVEL_WINDOW).max(axis=1)
    audible = np.flatnonzero(peaks > min(128, float(peaks.max()) * .02))
    first = int(audible[0]) * LEVEL_WINDOW
    last = min(len(samples), (int(audible[-1]) + 1) * LEVEL_WINDOW)
    start = first - 3 * LEVEL_WINDOW if first >= 9 * LEVEL_WINDOW else 0
    end = last + 5 * LEVEL_WINDOW if len(samples) - last >= 9 * LEVEL_WINDOW else len(samples)
    return pcm[2 * start:2 * end]


@dataclass
class DetokenizerPrefix:
    """Outputs of the causal projection calls for one growing codec sequence."""
    codes: np.ndarray | None = None
    projections: dict = field(default_factory=dict)
    index: int = 0

    def begin(self, codes):
        if self.codes is not None:
            count = self.codes.shape[2]
            if codes.shape[2] <= count or not np.array_equal(codes[:, :, :count], self.codes):
                raise ValueError('Streaming synthesis requires an extending codec prefix')
        self.codes = codes.copy()
        self.index = 0

    def project(self, key, output, inputs, multiply, bias):
        # Pair the node order with its weight identity in case nodes share weights.
        index = self.index
        self.index += 1
        cache = self.projections.get(index)
        if cache is None:
            values, used = np.empty_like(output), 0
        else:
            old_key, values, used = cache
            if old_key != key or values.shape != output.shape or used > len(inputs):
                raise RuntimeError('Detokenizer projection changed during playback')
        result = multiply(inputs[used:])
        if bias is not None:
            result += bias
        values[used:len(inputs)] = result
        output[:len(inputs)] = values[:len(inputs)]
        self.projections[index] = (key, values, len(inputs))


class SpeechStream:
    """Buffer causal speech until a complete phrase can play."""
    def __init__(self, model, incremental=None, capacity=None):
        self.model = model
        self.incremental = incremental
        self.istft = WaveformHistory(capacity) if incremental is not None else None
        self.prefix = DetokenizerPrefix() if incremental is None else None
        self.decoded_codes = 0
        self.emitted = 0
        self.wave = None
        self.segments = []

    def ready(self, count):
        threshold = FIRST_CHUNK_CODES if not self.decoded_codes else CHUNK_CODES
        return count - self.decoded_codes >= threshold

    def take(self, frames, *, final=False):
        if len(frames) > self.decoded_codes:
            if self.incremental is not None:
                self.wave = self.istft.append(self.incremental.decode(frames[self.decoded_codes:]))
            else:
                codes = np.stack(frames).T[None]
                self.wave = reconstruct(self.model.detokenize(codes, self.prefix))
            if not np.isfinite(self.wave).all():
                raise RuntimeError('Invalid synthesized waveform')
            self.decoded_codes = len(frames)
        if self.wave is None:
            return b''
        # The next STFT window overlaps the last 20 ms of this prefix.
        end = len(self.wave) if final else phrase_boundary(
            self.wave, self.emitted, len(self.wave) - ISTFT_TAIL)
        samples = self.wave[self.emitted:end]
        self.emitted = end
        # Use a fixed gain so each piece has the same level and the WAV can
        # reproduce exactly what was sent to the speaker.
        pcm = voice_pcm(samples).tobytes()
        if pcm:
            self.segments.append(pcm)
        return pcm

    def pcm(self):
        return np.frombuffer(b''.join(self.segments), dtype='<i2')


class SpeechPipeline:
    """Keep at most one synthesis task in flight while generation continues."""
    def __init__(self, stream):
        self.stream = stream
        self.pool = ThreadPoolExecutor(1, thread_name_prefix='lfm-speech')
        self.pending = None
        self.submitted = 0
        self.wall_seconds = 0.

    def _synthesize(self, frames, text, final):
        started = monotonic()
        pcm = self.stream.take(frames, final=final)
        return pcm, text, monotonic() - started

    def _submit(self, frames, text, final=False):
        self.submitted = len(frames)
        self.pending = self.pool.submit(self._synthesize, tuple(frames), text, final)

    def _collect(self):
        pcm, text, elapsed = self.pending.result()
        self.pending = None
        self.wall_seconds += elapsed
        return pcm, text

    def advance(self, frames, text):
        result = None
        if self.pending is not None and self.pending.done():
            result = self._collect()
        next_count = self.submitted + (CHUNK_CODES if self.submitted else 4)
        if self.pending is None and len(frames) >= next_count:
            self._submit(frames[:next_count], text)
        return result

    def finish(self, frames, text):
        if self.pending is not None:
            yield self._collect()
        while len(frames) - self.submitted > CHUNK_CODES:
            self._submit(frames[:self.submitted + CHUNK_CODES], text)
            yield self._collect()
        self._submit(frames, text, final=True)
        yield self._collect()

    def close(self):
        self.stream.incremental.stop_requested.set()
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.stream.incremental.close()
