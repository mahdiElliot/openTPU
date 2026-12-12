"""LFM2.5-Audio Q4 speech-to-speech with all learned projections on openTPU."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time

import numpy as np

from .audio_runtime import AudioModel
from .audio_synthesis import SAMPLE_RATE, SpeechPipeline, SpeechStream, reconstruct, voice_pcm
from .build_audio import DEFAULT_OUT, DEFAULT_SOURCE
from .voice_session import SYSTEM, ChatTurn, ReplyCancelled, fit_conversation, prompt_chunks, render_prompt
from .voice_words import WordPairs, render_words

AUDIO_START, TEXT_END, TURN_END, AUDIO_PLACEHOLDER = 128, 130, 7, 133
SHORT_SPEECH_SECONDS = 3.0


def mel_features(path):
    """Deterministic evaluation frontend: NeMo/Liquid audio's Slaney mel recipe."""
    import torch
    import torchaudio.functional as AF
    from scipy.io import wavfile
    rate, waveform = wavfile.read(path)
    if np.issubdtype(waveform.dtype, np.integer):
        dtype = waveform.dtype
        waveform = waveform.astype(np.float32)
        if dtype == np.uint8:
            waveform = (waveform - 128) / 128
        else:
            waveform /= float(2 ** (8 * dtype.itemsize - 1))
    else:
        waveform = waveform.astype(np.float32)
    if waveform.ndim == 2:
        waveform = waveform.mean(axis=1)
    if waveform.ndim != 1 or len(waveform) < 320 or not np.isfinite(waveform).all():
        raise ValueError('Input must contain finite mono/stereo PCM audio')
    signal = torch.from_numpy(waveform)
    if rate != 16000:
        signal = AF.resample(signal, rate, 16000)
    emphasized = torch.cat([signal[:1], signal[1:] - .97 * signal[:-1]])
    spectrum = torch.stft(emphasized, n_fft=512, hop_length=160, win_length=400,
        window=torch.hann_window(400, periodic=False), center=True, pad_mode='constant', return_complex=True)
    filters = AF.melscale_fbanks(257, 0, 8000, 128, 16000, norm='slaney', mel_scale='slaney')
    mel = torch.log(filters.T @ spectrum.abs().square() + 2 ** -24)
    valid = len(signal) // 160
    mean = mel[:, :valid].mean(dim=1, keepdim=True)
    std = mel[:, :valid].std(dim=1, keepdim=True) + 1e-5
    mel = (mel - mean) / std
    mel[:, valid:] = 0
    return mel.T[None].numpy().astype(np.float32), len(signal) / 16000


def initial_cache(decoder):
    cache = {}
    for port in decoder.get_inputs():
        if port.name.startswith(('past.', 'past_key_values.')):
            shape = [v if isinstance(v, int) else (1 if v.startswith('batch') else 0) for v in port.shape]
            cache[port.name] = np.zeros(shape, np.float32)
    return cache


class Decoder:
    def __init__(self, model):
        self.model = model
        if getattr(model, 'native_decoder', None) is not None:
            model.native_decoder.reset()
        self.session = model.component('decoder')
        self.cache = initial_cache(self.session)
        self.position = 0

    def step(self, embedded, need_logits=True):
        return self.rows(np.asarray(embedded, np.float32).reshape(1, 2048), need_logits)

    def rows(self, embedded, need_logits=True):
        self.model.decoder_logits = need_logits
        embedded = np.asarray(embedded, np.float32).reshape(1, -1, 2048)
        count = embedded.shape[1]
        feed = dict(self.cache, inputs_embeds=embedded,
                    attention_mask=np.ones((1, self.position + count), np.int64))
        values = self.session.run(None, feed)
        result = dict(zip((v.name for v in self.session.get_outputs()), values))
        for name, value in result.items():
            if name.startswith('present.'):
                suffix = name[len('present.'):]
                self.cache[('past.' if name.endswith('.conv') else 'past_key_values.') + suffix] = value
        self.position += count
        return result['logits'][0, -1], result['hidden_states'][0, -1]


def embed(model, tokens, features=None):
    return model.component('embedding').run(['inputs_embeds'], {
        'input_ids': np.array([tokens], np.int64),
        'audio_features': np.zeros((0, 2048), np.float32) if features is None else features})[0][0]


def prefill(model, ids, features, profile, checkpoint, on_progress=None):
    embeddings = []
    for chunk, audio in prompt_chunks(ids, features, profile['embedding_tokens'],
                                      (profile['mel_frames'] + 7) // 8):
        checkpoint()
        embeddings.append(embed(model, chunk, audio))
    embeddings = np.concatenate(embeddings)
    decoder = Decoder(model)
    started = time.monotonic()
    native = model.native_decoder
    batch_rows = native.image.rows if native is not None else 1
    index = 0
    while index < len(embeddings):
        checkpoint()
        rows = min(batch_rows, len(embeddings) - index)
        if native is not None:
            rows = native.fit_rows(decoder.position, rows)
        end = index + rows
        if native is not None:
            native.next_rows = min(batch_rows, len(embeddings) - end) if end < len(embeddings) else 1
        logits, hidden = decoder.rows(embeddings[index:end], need_logits=end == len(embeddings))
        if on_progress and (end % 8 == 0 or end == len(embeddings)):
            on_progress(end, len(embeddings))
        index = end
    return decoder, logits, hidden, time.monotonic() - started


def recognize_speech(model, tokenizer, features, profile, capacity, checkpoint):
    """Use LFM's text-only ASR mode with the speech features already encoded."""
    ids, audio = render_prompt(tokenizer, [ChatTurn('user', features=features)], system='Perform ASR.')
    decoder, logits, _, _ = prefill(model, ids, audio, profile, checkpoint)
    limit = min(64, capacity - len(ids))
    tokens = []
    for step in range(limit):
        checkpoint()
        token = int(np.argmax(logits))
        if token in (TURN_END, TEXT_END):
            break
        tokens.append(token)
        if step + 1 < limit:
            logits, _ = decoder.step(embed(model, [token])[0])
    return tokenizer.decode(tokens, skip_special_tokens=True).strip()


def audio_frame(model, hidden, rng, temperature=1.0, top_k=4):
    if getattr(model, 'native_depth', None) is not None:
        return model.native_depth.frame(hidden, rng, temperature, top_k)
    depth = model.component('depthformer')
    slices = np.zeros((1, 8, 1024), np.float32)
    keys = np.zeros((6, 1, 8, 0, 32), np.float32)
    values, previous = keys.copy(), np.zeros((1,), np.int64)
    codes = []
    for index in range(8):
        outputs = depth.run(None, dict(hidden_states=hidden[None], depth_slices_in=slices,
            step_idx=np.array(index, np.int64), prev_token=previous, past_keys=keys,
            past_values=values, seqlens_k=np.array([index], np.int32),
            total_seq_len=np.array(index + 1, np.int32)))
        result = dict(zip((v.name for v in depth.get_outputs()), outputs))
        logits = result['logits'][0].astype(np.float64)
        if temperature <= 0 or top_k == 1:
            token = int(logits.argmax())
        else:
            choices = np.argpartition(logits, -top_k)[-top_k:]
            scores = logits[choices] / temperature
            probs = np.exp(scores - scores.max())
            token = int(rng.choice(choices, p=probs / probs.sum()))
        codes.append(token)
        previous = np.array([token], np.int64)
        slices, keys, values = result['depth_slices'], result['new_keys'], result['new_values']
    return np.array(codes, np.int64)


def run(options, model=None, tokenizer=None, initialization_seconds=0,
        history=None, on_event=None, cancel_event=None, recognize_short_speech=False,
        stream_audio=False, two_word_voice=False, align_words=None):
    def checkpoint():
        if cancel_event is not None and cancel_event.is_set():
            raise ReplyCancelled('Reply cancelled')
    def emit(kind, **values):
        if on_event is not None:
            on_event(dict(kind=kind, **values))
    from scipy.io import wavfile
    from transformers import AutoTokenizer
    import torch
    torch.set_num_threads(2)
    begin = time.monotonic() - initialization_seconds
    owned_model = model is None
    bundle = options.source / 'build/lfm25_audio_1_5b_q4'
    if tokenizer is None:
        tokenizer = AutoTokenizer.from_pretrained(bundle / 'weights', local_files_only=True)
    if model is None:
        model = create_model(options)
    model.stage_metrics.clear()
    metrics_before = {} if owned_model or initialization_seconds else dict(model.backend.metrics) if model.backend else {}
    report = {'execution': 'CPU reference' if options.cpu_reference else 'physical FPGA projections; hybrid remaining ops',
              'model': 'LFM2.5-Audio-1.5B Q4', 'input_audio': str(options.audio) if options.audio else None,
              'input_text': options.prompt, 'complete': False,
              'reply_voice': 'local two-word voice' if two_word_voice else 'LFM voice'}
    report['model_load_seconds'] = time.monotonic() - begin
    report['native_decoder'] = model.native_decoder is not None
    report['native_depth'] = model.native_depth is not None
    report['native_prefill_rows'] = model.native_decoder.image.rows if model.native_decoder is not None else 1
    if model.native_decoder is not None:
        report['native_head_format'] = model.native_decoder.image.head_format
    report['model_reused'] = not owned_model and initialization_seconds == 0
    options.output.parent.mkdir(parents=True, exist_ok=True)
    pipeline = None
    try:
        checkpoint()
        profile = model.model.interface['profile']
        capacity = min(profile['cache_capacity'], model.native_decoder.image.cap) if model.native_decoder is not None else profile['cache_capacity']
        report['context_capacity'] = capacity
        audio_limit = min(options.max_audio_frames, profile['codec_frames'])
        report['audio_capacity_frames'] = audio_limit
        features = np.zeros((0, 2048), np.float32)
        prompt = options.prompt or ''
        if options.audio:
            emit('status', message='Encoding your speech…')
            mel, duration = mel_features(options.audio)
            if mel.shape[1] > profile['mel_frames']:
                raise ValueError(f'Input has {mel.shape[1]} mel frames; build capacity is {profile["mel_frames"]}')
            print('ENCODING_AUDIO', duration, 'seconds', flush=True)
            speech = model.component('speech')
            outputs = speech.run(None, {'mel_spectrogram': mel,
                                        'mel_lengths': np.array([mel.shape[1]], np.int64)})
            encoded = dict(zip((v.name for v in speech.get_outputs()), outputs))
            features = encoded['audio_embeddings'][0, :int(encoded['audio_lengths'][0])]
            report['input_audio_seconds'] = duration
            if recognize_short_speech and duration < SHORT_SPEECH_SECONDS:
                checkpoint()
                emit('status', message='Recognizing your speech…')
                asr_begin = time.monotonic()
                transcript = recognize_speech(model, tokenizer, features, profile, capacity, checkpoint)
                report['speech_recognition_seconds'] = time.monotonic() - asr_begin
                report['input_transcript'] = transcript
                if not any(character.isalnum() for character in transcript):
                    raise ValueError('No speech recognized. Play your recording or try speaking again.')
                emit('transcript', text=transcript)
                prompt = transcript + ('\n' + prompt if prompt else '')
        checkpoint()
        current = ChatTurn('user', prompt, features if len(features) else None)
        reserve = min(options.max_new, getattr(options, 'reply_reserve', options.max_new))
        ids, features, retained, dropped = fit_conversation(tokenizer, history or [], current,
            capacity - reserve, system='' if two_word_voice else SYSTEM)
        reply_steps = min(options.max_new, capacity - len(ids))
        report['reply_steps_limit'] = reply_steps
        report['prompt_tokens'] = len(ids)
        report['history_dropped_pairs'] = dropped
        emit('context', dropped_pairs=dropped, prompt_tokens=len(ids), capacity=capacity)
        emit('status', message='Reading the conversation…')

        def prefill_progress(done, total):
            print(f'PREFILL {done}/{total}', flush=True)
            emit('prefill', done=done, total=total)

        decoder, logits, hidden, prefill_seconds = prefill(
            model, ids, features, profile, checkpoint, prefill_progress)
        report['prefill_wall_seconds'] = time.monotonic() - begin
        report['language_prefill_seconds'] = prefill_seconds
        decoder_before = dict(model.stage_metrics.get('decoder', {}))
        text, frames, timeline = [], [], []
        reply_text = ''
        stream = None
        if stream_audio and not two_word_voice:
            incremental = model.incremental_detokenizer()
            stream = SpeechStream(model, incremental, audio_limit)
            if incremental is not None:
                pipeline = SpeechPipeline(stream)
        word_pairs = WordPairs() if two_word_voice else None
        word_segments = []
        synthesis_seconds = 0.0

        def publish_pcm(pcm, text, **details):
            report.setdefault('first_pcm_seconds', time.monotonic() - begin)
            emit('speech', pcm=pcm, text=text, **details)

        def send_speech(final=False):
            nonlocal synthesis_seconds
            checkpoint()
            synthesis_begin = time.monotonic()
            pcm = stream.take(frames, final=final)
            synthesis_seconds += time.monotonic() - synthesis_begin
            checkpoint()
            if pcm:
                publish_pcm(pcm, reply_text)

        def speak_words(final=False):
            nonlocal synthesis_seconds
            for words, shown_text in word_pairs.update(reply_text, final=final):
                checkpoint()
                synthesis_begin = time.monotonic()
                pcm = render_words(words)
                synthesis_seconds += time.monotonic() - synthesis_begin
                checkpoint()
                if pcm:
                    word_segments.append(pcm)
                    publish_pcm(pcm, shown_text, words=words)

        rng = np.random.default_rng(options.seed)
        stopped = 'context_capacity' if reply_steps < options.max_new else 'max_new'
        modality, remaining, text_done = 'text', 6, False
        decode_begin = time.monotonic()
        emit('status', message='Generating a reply…')
        for step in range(reply_steps):
            checkpoint()
            if pipeline is not None:
                chunk = pipeline.advance(frames, reply_text)
                if chunk is not None and chunk[0]:
                    publish_pcm(*chunk)
            remaining -= 1
            if modality == 'text':
                token = int(np.argmax(logits))
                timeline.append({'kind': 'text', 'token': token})
                if token == TURN_END:
                    stopped = 'end_of_turn'
                    break
                if two_word_voice and token in (TEXT_END, AUDIO_START, AUDIO_PLACEHOLDER):
                    stopped = 'end_of_text'
                    break
                text.append(token)
                if two_word_voice:
                    reply_text = tokenizer.decode(text, skip_special_tokens=True,
                                                  clean_up_tokenization_spaces=False)
                else:
                    reply_text = tokenizer.decode(text, skip_special_tokens=True)
                print('TEXT', repr(reply_text), flush=True)
                emit('text', text=reply_text)
                if two_word_voice:
                    speak_words()
                else:
                    text_done = text_done or token == TEXT_END
                    if remaining == 0 or text_done:
                        modality, remaining = 'audio', 12
                next_embedding = embed(model, [token])[0]
            else:
                codes = audio_frame(model, hidden, rng, options.audio_temperature, options.audio_top_k)
                timeline.append({'kind': 'audio', 'codes': codes.tolist()})
                ending = codes[0] == 2048
                if ending:
                    codes[:] = 2048
                    modality = 'text'
                else:
                    frames.append(np.minimum(codes, 2047))
                    print('AUDIO_FRAME', len(frames), flush=True)
                    emit('audio_frame', frames=len(frames))
                    if len(frames) >= audio_limit:
                        stopped = 'audio_capacity'
                        break
                    if stream is not None and pipeline is None and stream.ready(len(frames)):
                        send_speech()
                if remaining == 0 and not text_done:
                    modality, remaining = 'text', 6
                offset_codes = np.arange(8, dtype=np.int64) * 2049 + codes
                audio_embeddings = model.component('audio_embedding').run(['audio_embeds'],
                                  {'audio_codes': offset_codes[None]})[0]
                next_embedding = audio_embeddings.sum(axis=1)[0]
            if step + 1 < reply_steps:
                logits, hidden = decoder.step(next_embedding, need_logits=modality == 'text')
        report['generation_wall_seconds'] = time.monotonic() - decode_begin - synthesis_seconds
        decoder_after = model.stage_metrics.get('decoder', {})
        steps = decoder_after.get('calls', 0) - decoder_before.get('calls', 0)
        cycles = decoder_after.get('device_cycles', 0) - decoder_before.get('device_cycles', 0)
        decoder_wall = decoder_after.get('wall_seconds', 0) - decoder_before.get('wall_seconds', 0)
        report['language_decode'] = dict(steps=steps, cycles=cycles, wall_seconds=decoder_wall,
            device_tokens_per_second=steps * 200e6 / cycles if cycles else None,
            wall_tokens_per_second=steps / decoder_wall if decoder_wall else None)
        report['mixed_generation_steps_per_second'] = len(timeline) / report['generation_wall_seconds']
        report['text'] = reply_text
        report['timeline'] = timeline
        report['stop_reason'] = stopped
        report['turn_complete'] = stopped in ('end_of_turn', 'end_of_text')
        report['audio_frames'] = len(frames)
        report['audio_frames_per_second'] = len(frames) / report['generation_wall_seconds']
        checkpoint()
        if two_word_voice:
            speak_words(final=True)
            if not word_segments:
                raise RuntimeError('The model produced no words to speak')
            pcm = np.frombuffer(b''.join(word_segments), dtype='<i2')
            peak = np.max(np.abs(pcm.astype(np.int32))) / 32768
            report['stream_chunks'] = len(word_segments)
            report['local_voice_seconds'] = synthesis_seconds
        else:
            if not frames:
                raise RuntimeError('No audio frames were generated')
            codes = np.stack(frames)
            np.save(options.output.with_suffix('.codes.npy'), codes)
            if stream is not None:
                if pipeline is None:
                    send_speech(final=True)
                else:
                    for samples, shown_text in pipeline.finish(frames, reply_text):
                        checkpoint()
                        if samples:
                            publish_pcm(samples, shown_text)
                    synthesis_seconds = pipeline.wall_seconds
                wave, pcm = stream.wave, stream.pcm()
                report['stream_chunks'] = len(stream.segments)
                report['stream_chunk_samples'] = [len(chunk) // 2 for chunk in stream.segments]
                report['stream_synthesis_seconds'] = synthesis_seconds
                report['speech_synthesis_overlapped'] = pipeline is not None
            else:
                print('SYNTHESIZING', len(codes), 'audio frames', flush=True)
                emit('status', message='Preparing the voice reply…')
                features_out = model.component('detokenizer').run(['stft_features'],
                                {'audio_codes': codes.T[None]})[0][0]
                wave = reconstruct(features_out)
            if not np.isfinite(wave).all() or np.max(np.abs(wave)) <= 0:
                raise RuntimeError('Invalid synthesized waveform')
            peak = float(np.max(np.abs(wave)))
            if stream is None:
                if align_words is not None:
                    pcm = voice_pcm(wave)
                else:
                    pcm = (wave / peak * .9 * 32767).astype(np.int16)
        checkpoint()
        if align_words is not None:
            emit('status', message='Timing the words for playback…')
            timing_begin = time.monotonic()
            report['word_marks'], report['word_timing'] = align_words(pcm, reply_text)
            report['word_timing_seconds'] = time.monotonic() - timing_begin
            checkpoint()
        wavfile.write(options.output, SAMPLE_RATE, pcm)
        if model.backend:
            expected_stages = ['decoder'] if two_word_voice else ['decoder', 'depthformer', 'detokenizer']
            if options.audio:
                expected_stages.append('speech')
            for name in expected_stages:
                if model.stage_metrics.get(name, {}).get('device_runs', 0) <= 0:
                    raise RuntimeError(f'No physical matrix execution recorded for {name}')
        report.update(complete=True, output_audio=str(options.output), output_audio_seconds=len(pcm) / SAMPLE_RATE,
                      waveform_peak_before_normalization=float(peak))
        report['context_used'] = decoder.position
        if history is not None:
            history[:] = retained + [current, ChatTurn('assistant', report['text'])]
        print('RESPONSE', report['text'], flush=True)
        print('AUDIO_SAVED', options.output, report['output_audio_seconds'], 'seconds', flush=True)
    except Exception as error:
        report['complete'] = False
        report['error'] = f'{type(error).__name__}: {error}'
        raise
    finally:
        if pipeline is not None:
            pipeline.close()
        report['wall_seconds'] = time.monotonic() - begin
        report['stages'] = model.stage_metrics
        if model.backend:
            report['fpga'] = {k: v if k == 'core_khz' else v - metrics_before.get(k, 0)
                              for k, v in model.backend.metrics.items()}
            report['fpga_resident_bytes'] = model.backend.next
        options.output.with_suffix('.json').write_text(json.dumps(report, indent=2) + '\n')
        if owned_model:
            model.close()
    return report


def create_model(options):
    return AudioModel(options.directory, options.source, address=options.address,
        cpu_reference=options.cpu_reference, optimized=not options.baseline,
        native_decoder=options.native_decoder and not options.cpu_reference and not options.baseline,
        native_depth=options.native_depth and not options.cpu_reference and not options.baseline,
        native_rows=options.native_rows, native_head_format=getattr(options, 'native_head_format', 'int8'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--directory', type=Path, default=DEFAULT_OUT)
    parser.add_argument('--audio', type=Path)
    parser.add_argument('--prompt', default='')
    parser.add_argument('--output', type=Path, default=DEFAULT_OUT / 'answer.wav')
    parser.add_argument('--address', default='192.168.200.2')
    parser.add_argument('--max-new', type=int, default=192)
    parser.add_argument('--max-audio-frames', type=int, default=128)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--audio-temperature', type=float, default=1.0)
    parser.add_argument('--audio-top-k', type=int, default=4)
    parser.add_argument('--cpu-reference', action='store_true', help='explicit CPU validation mode; does not use the board')
    parser.add_argument('--baseline', action='store_true', help='use the original matrix kernel and graph schedule for comparison')
    parser.add_argument('--native-decoder', action='store_true', help='execute the entire language decoder on the FPGA')
    parser.add_argument('--native-depth', action='store_true', help='execute the complete audio depthformer on the FPGA')
    parser.add_argument('--generic-decoder', action='store_false', dest='native_decoder', help='use the C graph and projection callbacks')
    parser.add_argument('--generic-depth', action='store_false', dest='native_depth', help='use the C graph for the depthformer')
    parser.set_defaults(native_decoder=True, native_depth=True)
    parser.add_argument('--native-rows', type=int, choices=(1, 2, 4), default=4)
    parser.add_argument('--native-head-format', choices=('int8', 'int4'), default='int8',
                        help='precision of the native language vocabulary projection')
    parser.add_argument('--repeat', type=int, default=1, help='reuse loaded weights for this many independent requests')
    options = parser.parse_args()
    if not options.audio and not options.prompt:
        parser.error('provide --audio or --prompt')
    if min(options.max_new, options.max_audio_frames, options.audio_top_k) < 1 or options.audio_top_k > 2049:
        parser.error('positive generation limits and audio top-k <= 2049 required')
    if options.repeat < 1:
        parser.error('--repeat must be positive')
    if options.native_head_format == 'int4' and (not options.native_decoder or options.cpu_reference
                                                  or options.baseline):
        parser.error('--native-head-format int4 requires the native FPGA decoder')
    os.environ.setdefault('OMP_NUM_THREADS', '2')
    os.environ.setdefault('MKL_NUM_THREADS', '2')
    if options.repeat == 1:
        run(options)
    else:
        from transformers import AutoTokenizer
        import torch
        torch.set_num_threads(2)
        begin = time.monotonic()
        tokenizer = AutoTokenizer.from_pretrained(options.source / 'build/lfm25_audio_1_5b_q4/weights', local_files_only=True)
        model = create_model(options)
        load_seconds = time.monotonic() - begin
        try:
            for index in range(options.repeat):
                current = argparse.Namespace(**vars(options))
                if index:
                    current.output = options.output.with_name(options.output.stem + f'_repeat{index + 1}' + options.output.suffix)
                print(f'REQUEST {index + 1}/{options.repeat}', flush=True)
                run(current, model=model, tokenizer=tokenizer,
                    initialization_seconds=load_seconds if index == 0 else 0)
        finally:
            model.close()


if __name__ == '__main__':
    main()
