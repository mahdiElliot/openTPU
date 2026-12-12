"""Persistent FPGA voice conversations and bounded multimodal prompt assembly."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import threading

import numpy as np

from .build_audio import DEFAULT_SOURCE, DEFAULT_VOICE_OUT, VOICE_CODEC_FRAMES

AUDIO_TOKEN = 133
SYSTEM = 'Respond with interleaved text and audio.'
VOICE_REPLY_STEPS = 768
VOICE_PROMPT_TOKENS = 320


class ReplyCancelled(Exception):
    """Stop at an operation boundary, preserving the FPGA transport state."""


@dataclass
class ChatTurn:
    role: str
    text: str = ''
    features: np.ndarray | None = None


def render_prompt(tokenizer, turns, *, system=SYSTEM):
    prefix = '<|startoftext|>'
    if system:
        prefix += f'<|im_start|>system\n{system}<|im_end|>\n'
    ids = tokenizer.encode(prefix, add_special_tokens=False)
    features = []
    for turn in turns:
        if turn.role not in ('user', 'assistant'):
            raise ValueError('Unknown conversation role')
        ids += tokenizer.encode(f'<|im_start|>{turn.role}\n', add_special_tokens=False)
        if turn.features is not None:
            value = np.asarray(turn.features, np.float32)
            if turn.role != 'user' or value.ndim != 2 or value.shape[1] != 2048:
                raise ValueError('Invalid speech feature shape or role')
            features.append(value)
            ids += [AUDIO_TOKEN] * len(value)
        ids += tokenizer.encode(turn.text + '<|im_end|>\n', add_special_tokens=False)
    ids += tokenizer.encode('<|im_start|>assistant\n', add_special_tokens=False)
    audio = np.concatenate(features) if features else np.zeros((0, 2048), np.float32)
    if ids.count(AUDIO_TOKEN) != len(audio):
        raise ValueError('Text contains a reserved audio placeholder')
    return ids, audio


def fit_conversation(tokenizer, history, current, budget, *, system=SYSTEM):
    retained, dropped = list(history), 0
    while True:
        ids, features = render_prompt(tokenizer, retained + [current], system=system)
        if len(ids) <= budget:
            return ids, features, retained, dropped
        if len(retained) < 2:
            raise ValueError('This question exceeds the context capacity. Shorten it or reduce the reply limit.')
        retained = retained[2:]
        dropped += 1


def prompt_chunks(ids, features, max_tokens, max_features):
    """Respect both static embedding capacities while preserving feature order."""
    if min(max_tokens, max_features) < 1:
        raise ValueError('Positive embedding capacities required')
    start = feature = 0
    while start < len(ids):
        end, count = start, 0
        while end < min(start + max_tokens, len(ids)):
            audio = ids[end] == AUDIO_TOKEN
            if audio and count == max_features:
                break
            count += int(audio)
            end += 1
        yield ids[start:end], features[feature:feature + count]
        feature += count
        start = end
    if feature != len(features):
        raise ValueError('Speech features and placeholders differ')


class VoiceSession:
    """One serialized owner of the FPGA, reused until the UI disconnects."""
    def __init__(self, directory=DEFAULT_VOICE_OUT, source=DEFAULT_SOURCE, address='192.168.200.2',
                 output_directory=None, on_event=None):
        self.directory, self.source = Path(directory), Path(source)
        self.address = address
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.output_directory = Path(output_directory or self.directory / 'voice_chats' / stamp)
        self.on_event = on_event or (lambda event: None)
        self.cancel = threading.Event()
        self.model = self.tokenizer = None
        self.word_aligner = None
        self.history = []
        self.sequence = 0

    def options(self, audio=None, prompt='', max_new=VOICE_REPLY_STEPS):
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        capacity = self.model.model.interface['profile']['cache_capacity'] if self.model is not None else 512
        reserve = min(VOICE_REPLY_STEPS, max(0, capacity - VOICE_PROMPT_TOKENS))
        return argparse.Namespace(source=self.source, directory=self.directory, address=self.address,
            audio=Path(audio) if audio else None, prompt=prompt,
            output=self.output_directory / f'turn_{self.sequence:03d}_{stamp}.wav',
            max_new=max_new, max_audio_frames=VOICE_CODEC_FRAMES, reply_reserve=reserve,
            seed=42, audio_temperature=1.,
            audio_top_k=4, cpu_reference=False, baseline=False, native_decoder=True,
            native_depth=True, native_rows=4)

    def connect(self):
        from transformers import AutoTokenizer
        from .audio import create_model
        import torch
        torch.set_num_threads(2)
        self.on_event(dict(kind='status', message='Loading LFM on the FPGA…'))
        self.tokenizer = AutoTokenizer.from_pretrained(
            self.source / 'build/lfm25_audio_1_5b_q4/weights', local_files_only=True)
        self.model = create_model(self.options())
        if self.cancel.is_set():
            self.close()
            raise ReplyCancelled('Connection cancelled')
        return self.model.model.interface['profile']

    def reply(self, audio=None, prompt='', max_new=VOICE_REPLY_STEPS, stream_audio=False, two_word_voice=False,
              time_words=False):
        from .audio import run
        if self.model is None:
            raise RuntimeError('Connect to the FPGA first')
        if not audio and not prompt.strip():
            raise ValueError('Record speech, select a WAV, or enter a message')
        if time_words and self.word_aligner is None:
            from .voice_timing import WordAligner
            self.word_aligner = WordAligner()
        self.sequence += 1
        return run(self.options(audio, prompt, max_new), model=self.model, tokenizer=self.tokenizer,
                   history=self.history, on_event=self.on_event, cancel_event=self.cancel,
                   recognize_short_speech=True, stream_audio=stream_audio, two_word_voice=two_word_voice,
                   align_words=self.word_aligner.align if time_words else None)

    def clear(self):
        self.history.clear()

    def close(self):
        if self.model is not None:
            self.model.close()
            self.model = None
