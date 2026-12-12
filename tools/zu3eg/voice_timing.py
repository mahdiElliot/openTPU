"""Time reply captions against the native WAV without changing the audio."""
from bisect import bisect_right
import os
from pathlib import Path
import re

import numpy as np

from .audio_synthesis import SAMPLE_RATE

WINDOW_MS = 10
WINDOW_SAMPLES = SAMPLE_RATE * WINDOW_MS // 1000


def speech_windows(samples):
    padded = np.pad(samples, (0, -len(samples) % WINDOW_SAMPLES))
    rms = np.sqrt(np.mean(padded.reshape(-1, WINDOW_SAMPLES) ** 2, axis=1))
    active = np.flatnonzero(rms >= max(.002, float(rms.max()) * .05))
    return active if len(active) else np.arange(len(rms))


def spoken_spans(text):
    return [match for match in re.finditer(r'\S+', text)
            if any(character.isalnum() for character in match.group())]


def estimated_marks(spans, active):
    sizes = [sum(character.isalnum() for character in span.group()) for span in spans]
    count = sum(sizes)
    done, marks = 0, []
    for span, size in zip(spans, sizes):
        index = done * len(active) // count
        marks.append((int(active[index]) * WINDOW_MS, span.end()))
        done += size
    return marks


def aligned_marks(text, spans, words, active, offset_seconds):
    """Map the aligner's token spans to complete words in the original text."""
    if ''.join(word.word for word in words) != text.strip():
        raise ValueError('Alignment tokenization differs from the reply')
    end = len(text) - len(text.lstrip())
    token_ends = []
    for word in words:
        end += len(word.word)
        token_ends.append(end)
    active_ms = active * WINDOW_MS
    marks = []
    for span in spans:
        word = words[bisect_right(token_ends, span.start())]
        start = int(round((word.start + offset_seconds) * 1000))
        # A cross-attention boundary can land in the silence between words.
        # Reveal it at the next audible window in that case.
        index = int(np.searchsorted(active_ms, start))
        start = int(active_ms[min(index, len(active_ms) - 1)])
        marks.append((start, span.end()))
    return marks


class WordAligner:
    """Use an existing local Whisper checkpoint for timing, with an offline fallback."""
    def __init__(self):
        cache = Path(os.environ.get('XDG_CACHE_HOME') or (Path.home() / '.cache'))
        self.checkpoint = cache / 'whisper' / 'base.pt'
        self.load_available = self.checkpoint.is_file()
        self.model = None

    def load(self):
        import whisper
        from whisper.tokenizer import get_tokenizer

        self.model = whisper.load_model(str(self.checkpoint), device='cpu')
        heads = getattr(whisper, '_ALIGNMENT_HEADS', {}).get('base')
        if heads:
            self.model.set_alignment_heads(heads)
        self.tokenizer = get_tokenizer(self.model.is_multilingual,
            num_languages=self.model.num_languages, language='en', task='transcribe')

    def align(self, pcm, text):
        spans = spoken_spans(text)
        if not spans or not len(pcm):
            return [], 'none'
        samples = pcm.astype(np.float32) / 32768
        active = speech_windows(samples)
        if self.load_available:
            try:
                if self.model is None:
                    self.load()
                return self.align_native(samples, text, spans, active)
            except Exception as error:
                # Timing is optional. A failed aligner must not discard a
                # valid reply or interrupt its playback.
                print(f'VOICE_WORD_TIMING_FALLBACK {type(error).__name__}', flush=True)
                self.load_available = False
                self.model = None
        return estimated_marks(spans, active), 'estimated'

    def align_native(self, samples, text, spans, active):
        from scipy.signal import resample_poly
        import whisper
        from whisper.timing import find_alignment

        first = max(0, int(active[0] - 4) * WINDOW_SAMPLES)
        last = min(len(samples), int(active[-1] + 11) * WINDOW_SAMPLES)
        speech = resample_poly(samples[first:last], 2, 3)
        frames = len(speech) // whisper.audio.HOP_LENGTH
        padding = 3200
        if frames < 16 or len(speech) + padding > whisper.audio.N_SAMPLES:
            return estimated_marks(spans, active), 'estimated'
        mel = whisper.log_mel_spectrogram(speech, padding=padding)
        tokens = self.tokenizer.encode(text.strip())
        # This model belongs to the reply worker. Restrict its encoder's
        # sinusoidal positions to the short clip while aligning this reply.
        encoder = self.model.encoder
        positions = encoder.positional_embedding
        encoder.positional_embedding = positions[:(mel.shape[-1] + 1) // 2]
        try:
            words = find_alignment(self.model, self.tokenizer, tokens, mel, frames)
        finally:
            encoder.positional_embedding = positions
        return aligned_marks(text, spans, words, active, first / SAMPLE_RATE), 'whisper'
