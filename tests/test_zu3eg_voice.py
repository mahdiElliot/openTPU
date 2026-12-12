"""Voice conversation boundaries, device PCM conversion and cancellation."""
import threading
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from tools.zu3eg.voice_audio import pcm_mono, save_recording, wav_duration
from tools.zu3eg.voice_session import (ChatTurn, ReplyCancelled, fit_conversation,
                                     prompt_chunks, render_prompt)
from tools.zu3eg.voice_timing import WordAligner, aligned_marks, spoken_spans
from tools.zu3eg.voice_words import WordPairs


class Tokenizer:
    def encode(self, text, add_special_tokens=False):
        assert not add_special_tokens
        return [ord(c) + 1000 for c in text]


def test_history_preserves_roles_and_speech_feature_order():
    first = np.full((3, 2048), 1, np.float32)
    second = np.full((2, 2048), 2, np.float32)
    turns = [ChatTurn('user', 'first', first), ChatTurn('assistant', 'reply'),
             ChatTurn('user', 'follow up', second)]
    ids, features = render_prompt(Tokenizer(), turns)
    assert ids.count(133) == 5
    np.testing.assert_array_equal(features, np.concatenate([first, second]))
    joined = ''.join(chr(t - 1000) if t != 133 else '@' for t in ids)
    assert '<|im_start|>user\n@@@first' in joined
    assert '<|im_start|>assistant\nreply' in joined
    assert joined.endswith('<|im_start|>assistant\n')


def test_rolling_context_drops_complete_old_pairs_only():
    history = [ChatTurn('user', 'old question' * 20), ChatTurn('assistant', 'old answer' * 20),
               ChatTurn('user', 'recent'), ChatTurn('assistant', 'recent reply')]
    current = ChatTurn('user', 'next')
    budget = len(render_prompt(Tokenizer(), history[2:] + [current])[0])
    ids, _, retained, dropped = fit_conversation(Tokenizer(), history, current, budget)
    assert len(ids) <= budget and retained == history[2:] and dropped == 1
    assert len(history) == 4
    with pytest.raises(ValueError, match='context capacity'):
        fit_conversation(Tokenizer(), [], current, 2)


def test_embedding_chunks_respect_token_and_audio_capacities():
    features = np.arange(130 * 2048, dtype=np.float32).reshape(130, 2048)
    ids = [42, *([133] * 70), 43, *([133] * 60), 44]
    chunks = list(prompt_chunks(ids, features, 128, 64))
    assert sum((c[0] for c in chunks), []) == ids
    assert all(len(c) <= 128 and c.count(133) <= 64 for c, _ in chunks)
    np.testing.assert_array_equal(np.concatenate([f for _, f in chunks]), features)


def test_voice_reads_two_complete_words_and_flushes_an_odd_last_word():
    pairs = WordPairs()
    assert list(pairs.update('Hello wood')) == []
    assert list(pairs.update('Hello woodworking,')) == []
    assert list(pairs.update('Hello woodworking, how')) == [
        ('Hello woodworking,', 'Hello woodworking,')
    ]
    assert list(pairs.update('Hello woodworking, how are you?')) == [
        ('how are', 'Hello woodworking, how are')
    ]
    assert list(pairs.update('Hello woodworking, how are you?', final=True)) == [
        ('you?', 'Hello woodworking, how are you?')
    ]
    assert list(pairs.update('Hello woodworking, how are you?', final=True)) == []


def test_voice_pairs_preserve_punctuation_without_counting_it_as_a_word():
    pairs = WordPairs()
    assert list(pairs.update('Hello – my friend!', final=True)) == [
        ('Hello – my', 'Hello – my'),
        ('friend!', 'Hello – my friend!')
    ]


def test_word_captions_follow_speech_and_keep_original_punctuation():
    text = 'Hello, world!'
    alignment = [SimpleNamespace(word='Hello', start=.30),
                 SimpleNamespace(word=',', start=.74),
                 SimpleNamespace(word=' world', start=.90),
                 SimpleNamespace(word='!', start=1.56)]
    active = np.r_[np.arange(40, 90), np.arange(120, 170)]
    assert aligned_marks(text, spoken_spans(text), alignment, active, 0) == [
        (400, 6), (1200, len(text))
    ]


def test_word_timing_without_a_local_checkpoint_uses_audible_windows(monkeypatch, tmp_path):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path))
    pcm = np.zeros(24000, np.int16)
    pcm[6000:12000] = 4000
    pcm[18000:24000] = 4000
    marks, method = WordAligner().align(pcm, 'Hello world')
    assert method == 'estimated'
    assert marks == [(250, 5), (750, 11)]


def test_long_reply_uses_estimated_word_times():
    pytest.importorskip('whisper')
    aligner = WordAligner()
    aligner.load_available = True
    aligner.model = object()
    pcm = np.full(40 * 24000, 4000, np.int16)
    marks, method = aligner.align(pcm, 'Hello world')
    assert method == 'estimated' and aligner.load_available
    assert marks == [(0, 5), (20000, 11)]


@pytest.mark.parametrize('kind,values,expected', [
    ('uint8', np.array([0, 128, 255], np.uint8), [-1, 0, 127 / 128]),
    ('int16', np.array([-32768, 0, 16384], np.int16), [-1, 0, .5]),
    ('int32', np.array([-2147483648, 0, 1073741824], np.int32), [-1, 0, .5]),
    ('float32', np.array([-2, 0, .5], np.float32), [-1, 0, .5]),
])
def test_pcm_device_formats(kind, values, expected):
    np.testing.assert_allclose(pcm_mono(values.tobytes(), kind, 1), expected)


def test_multichannel_microphone_resamples_and_caps_duration(tmp_path):
    rate = 48000
    t = np.arange(rate * 6) / rate
    values = np.repeat((np.sin(t * 440 * 2 * np.pi) * 2 ** 29).astype(np.int32)[:, None], 4, axis=1)
    path = tmp_path / 'mic.wav'
    duration = save_recording(path, values.tobytes(), 'int32', 4, rate)
    assert duration == 5 and wav_duration(path) == 5
    with wave.open(str(path)) as stream:
        assert stream.getparams()[:4] == (1, 2, 16000, 80000)


def test_short_or_invalid_recording_is_not_written(tmp_path):
    with pytest.raises(ValueError, match='too short'):
        save_recording(tmp_path / 'short.wav', bytes(20), 'int16', 1, 16000)
    with pytest.raises(ValueError, match='nonfinite'):
        pcm_mono(np.array([np.nan], np.float32).tobytes(), 'float32', 1)
    assert not list(tmp_path.iterdir())


def test_silent_microphone_capture_is_rejected(tmp_path):
    pcm = np.full(16000, 200, np.int16).tobytes()
    with pytest.raises(ValueError, match='No audible input'):
        save_recording(tmp_path / 'silent.wav', pcm, 'int16', 1, 16000)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(('codec_capacity', 'context_capacity'), [(128, 512), (250, 512), (500, 1280)])
def test_native_voice_respects_the_loaded_audio_profile(codec_capacity, context_capacity, monkeypatch, tmp_path):
    pytest.importorskip('scipy')
    pytest.importorskip('transformers')
    from tools.zu3eg import audio
    from tools.zu3eg.voice_session import VoiceSession

    profile = {'cache_capacity': context_capacity, 'codec_frames': codec_capacity}
    requested_shapes = []

    def component(name):
        if name == 'audio_embedding':
            return SimpleNamespace(run=lambda *_: [np.zeros((1, 8, 2048), np.float32)])

        assert name == 'detokenizer'

        def detokenize(_, values):
            requested_shapes.append(values['audio_codes'].shape)
            return [np.zeros((1, 1, 1282), np.float32)]

        return SimpleNamespace(run=detokenize)

    class TextTokenizer(Tokenizer):
        def decode(self, *args, **kwargs):
            return ''

    class Decoder:
        position = 0

        def step(self, embedded, need_logits):
            self.position += 1
            return logits, np.zeros(2048, np.float32)

    logits = np.zeros(134, np.float32)
    # The longer profile must fit the text steps interleaved with 500 audio frames.
    logits[5 if codec_capacity == 500 else audio.TEXT_END] = 1
    monkeypatch.setattr(audio, 'prefill',
                        lambda *args: (Decoder(), logits, np.zeros(2048, np.float32), 0))
    monkeypatch.setattr(audio, 'embed', lambda *_: np.zeros((1, 2048), np.float32))
    monkeypatch.setattr(audio, 'audio_frame', lambda *_: np.zeros(8, np.int64))
    monkeypatch.setattr(audio, 'reconstruct',
                        lambda _: np.full(codec_capacity * 1920, .1, np.float32))
    model = SimpleNamespace(stage_metrics={}, backend=None, native_decoder=None,
        native_depth=None, model=SimpleNamespace(interface={'profile': profile}), component=component)
    session = VoiceSession(output_directory=tmp_path)
    session.model = model
    options = session.options(prompt='Hello')
    report = audio.run(options, model=model, tokenizer=TextTokenizer())
    assert requested_shapes == [(1, 8, codec_capacity)]
    assert report['stop_reason'] == 'audio_capacity'
    assert report['output_audio_seconds'] == pytest.approx(codec_capacity * .08)
    if codec_capacity == 500:
        assert len(report['timeline']) == 752


def test_recognition_reuses_speech_features_and_stops_at_end(monkeypatch):
    from tools.zu3eg import audio

    class SpeechTokenizer(Tokenizer):
        def decode(self, tokens, skip_special_tokens=False):
            assert skip_special_tokens
            return ''.join(chr(token - 1000) for token in tokens)

    features = np.ones((2, 2048), np.float32)

    def prefill(model, ids, speech, profile, checkpoint):
        prompt = ''.join(chr(t - 1000) if t != 133 else '@' for t in ids)
        assert 'system\nPerform ASR.<|im_end|>' in prompt
        assert 'user\n@@<|im_end|>' in prompt
        np.testing.assert_array_equal(speech, features)
        logits = np.zeros(1200, np.float32)
        logits[ord('H') + 1000] = 1
        end = np.zeros_like(logits)
        end[audio.TURN_END] = 1
        decoder = SimpleNamespace(step=lambda _: (end, None))
        return decoder, logits, None, 0

    monkeypatch.setattr(audio, 'prefill', prefill)
    monkeypatch.setattr(audio, 'embed', lambda model, ids: np.zeros((1, 2048), np.float32))
    assert audio.recognize_speech(None, SpeechTokenizer(), features, {}, 512, lambda: None) == 'H'


def test_cancellation_before_forward_preserves_history_and_reused_model(tmp_path):
    pytest.importorskip('torch')
    pytest.importorskip('scipy')
    from tools.zu3eg.audio import run
    from tools.zu3eg.voice_session import VoiceSession
    closed = []
    model = SimpleNamespace(stage_metrics={}, backend=None, native_decoder=None,
        native_depth=None, close=lambda: closed.append(True))
    history = [ChatTurn('user', 'one'), ChatTurn('assistant', 'two')]
    session = VoiceSession(output_directory=tmp_path)
    options = session.options(prompt='three')
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ReplyCancelled):
        run(options, model=model, tokenizer=Tokenizer(), history=history, cancel_event=cancel)
    assert len(history) == 2 and not closed
    assert options.output.with_suffix('.json').exists()
