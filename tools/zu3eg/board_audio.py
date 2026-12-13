"""UI transport for speech inference owned by the board's PL and Arm runtime."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import struct
import threading
import time
import wave
import numpy as np

from .build_audio import DEFAULT_SOURCE, DEFAULT_VOICE_OUT
from .build_audio import ROOT
from .ethernet import Ethernet
from .jtag import DDR_BASE, Jtag
from .voice_session import ReplyCancelled, VOICE_REPLY_STEPS

REQUEST_ADDRESS = 0x7d000000
DEFAULT_BOARD_OUT = ROOT / 'build/zu3eg/lfm_board'


def ensure_board_runtime(directory=DEFAULT_BOARD_OUT,address='172.16.142.169',progress=print,
                         allow_recovery=None):
    """Load prepared data and the Arm service. This step performs no inference."""
    directory = Path(directory)
    if allow_recovery is None:
        allow_recovery=os.name!='nt'
    config = json.loads((directory / 'deployment.json').read_text())
    if (directory / 'image.bin').stat().st_size != config['image_bytes']:
        raise RuntimeError('The prepared board image size differs from its deployment manifest')
    link = None
    state = ()
    try:
        link = Ethernet(address, connect_timeout=2, read_idle_timeout=2, read_retries=0)
        capabilities = link.capabilities()
        if capabilities & 2:
            response = link.request(24, 0, 0)
            if len(response) == 12:
                state = struct.unpack('<3I', response)
    except (OSError, ConnectionError):
        capabilities = 0
    finally:
        if link:
            link.close()
    if not state or state[0] != config['image_bytes'] or state[2] != config['firmware_id']:
        if not allow_recovery:
            reason='The FPGA Ethernet audio service is unavailable' if not state else 'The FPGA firmware differs from the copied deployment'
            raise ConnectionError(reason+'. Boot the board with the matching FPGA design and Arm firmware. '
                'This Ethernet client does not use Vivado/JTAG recovery.')
        from .boot_ethernet import boot
        workspace = directory / 'firmware'
        elf = workspace / 'monitor/Debug/monitor.elf'
        elf.parent.mkdir(parents=True, exist_ok=True)
        if not elf.exists():
            elf.symlink_to((directory / 'monitor.elf').resolve())
        debugger = Jtag(directory / 'boot')
        try:
            boot(debugger, workspace, reset_apu=True)
        finally:
            debugger.close()
    link = Ethernet(address, read_idle_timeout=10)
    try:
        # Assets remain in DDR across UI connections. Arm reports readiness after
        # a successful registration and clears it at every firmware startup.
        state = struct.unpack('<3I', link.request(24, 0, 0))
        if state[0] == config['image_bytes'] and state[1]:
            return config
        with (directory / 'image.bin').open('rb') as stream:
            offset = 0
            while True:
                block = stream.read(8 << 20)
                if not block:
                    break
                link.write(DDR_BASE + offset, memoryview(block))
                offset += len(block)
                if offset % (128 << 20) == 0:
                    progress(f'Loading board model · {offset / (1 << 20):.0f} MiB')
        result = link.request(20, config['image_bytes'], 0)
        if len(result) != 12:
            raise RuntimeError('Arm did not register the model image')
        return config
    finally:
        link.close()


def recording_payload(path):
    if path is None:
        return b'', 16000, 0, 1 | (2 << 8)
    from scipy.io import wavfile
    rate, samples = wavfile.read(path)
    channels = 1 if samples.ndim == 1 else samples.shape[1] if samples.ndim == 2 else 0
    if not 1 <= channels <= 8:
        raise ValueError('Input WAV must have between one and eight channels')
    floating = np.issubdtype(samples.dtype, np.floating)
    if floating:
        samples = samples.astype('<f4')
    else:
        samples = samples.astype(samples.dtype.newbyteorder('<'), copy=False)
    width = samples.dtype.itemsize
    if width not in (1, 2, 4):
        raise ValueError('Unsupported input PCM format')
    if len(samples) * channels * width + 8224 > 32 << 20:
        raise ValueError('Input WAV exceeds the board input buffer')
    return samples.tobytes(), rate, len(samples), channels | (width << 8) | (int(floating) << 16)


class BoardVoiceSession:
    """Recordings and text enter the board; text and PCM leave it."""
    def __init__(self, directory=DEFAULT_VOICE_OUT, source=DEFAULT_SOURCE, address='172.16.142.169',
                 output_directory=None,on_event=None,*,allow_recovery=None):
        self.address = address
        self.output_directory = Path(output_directory or Path(directory) / 'voice_chats' /
                                     datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        self.on_event = on_event or (lambda event: None)
        self.cancel = threading.Event()
        self.link = None
        self.sequence = 0
        self.model = None
        self.allow_recovery=allow_recovery

    def connect(self):
        self.on_event(dict(kind='status', message='Loading inference onto the board…'))
        settings=dict(address=self.address,
            progress=lambda text:self.on_event(dict(kind='status',message=text)))
        if self.allow_recovery is not None:
            settings['allow_recovery']=self.allow_recovery
        config=ensure_board_runtime(**settings)
        self.link = Ethernet(self.address, read_idle_timeout=10)
        self.clear()
        from .pc_waveform import prepare
        prepare()
        return config['profile']

    def reply(self, audio=None, prompt='', max_new=VOICE_REPLY_STEPS, stream_audio=False,
              two_word_voice=False, time_words=False, waveform_reconstruction='pc',
              synthesis_batch_frames=0,synthesis_first_frames=0):
        if self.link is None:
            raise RuntimeError('Connect to the FPGA first')
        if two_word_voice:
            raise ValueError('The onboard runtime uses the model’s native LFM voice.')
        if waveform_reconstruction not in ('pc','arm'):
            raise ValueError('Waveform reconstruction must run on pc or arm')
        if not 0<=synthesis_batch_frames<=255 or not 0<=synthesis_first_frames<=255:
            raise ValueError('Synthesis batches must contain 0..255 codec frames')
        samples, rate, count, audio_format = recording_payload(audio)
        if waveform_reconstruction == 'pc':
            audio_format |= 1 << 24
        text = prompt.encode('utf-8') + b'\0'
        streaming=int(bool(stream_audio))|(synthesis_batch_frames<<8)|(synthesis_first_frames<<16)
        payload = struct.pack('<8I', 0x4c464d31, rate, count, len(text), max_new, streaming, 42, audio_format)
        payload += text + samples
        for offset in range(0,len(payload),8 << 20):
            self.link.write(REQUEST_ADDRESS+offset,memoryview(payload)[offset:offset+(8 << 20)])
        self.link.request(22, REQUEST_ADDRESS, len(payload))
        self.sequence += 1
        self.output_directory.mkdir(parents=True, exist_ok=True)
        output = self.output_directory / f'turn_{self.sequence:03d}_{datetime.now():%Y%m%d_%H%M%S_%f}.wav'
        pcm, reply, codes, transcript = bytearray(), '', None, None
        phrase = bytearray()
        renderer = None
        feature_bytes = 0
        cancelling = False
        while True:
            if self.cancel.is_set() and not cancelling:
                self.link.request(23, 0, 0)
                cancelling = True
            response = self.link.request(21, 0, 0)
            if len(response) < 8:
                raise RuntimeError('Invalid Arm speech event')
            kind, size = struct.unpack_from('<2I', response)
            data = response[8:]
            if len(data) != size:
                raise RuntimeError('Truncated Arm speech event')
            if kind == 0:
                time.sleep(.02)
            elif kind == 1:
                self.on_event(dict(kind='status', message=data.decode('utf-8')))
            elif kind == 2:
                reply = data.decode('utf-8', errors='replace')
                self.on_event(dict(kind='text', text=reply))
            elif kind == 3:
                pcm.extend(data)
                if stream_audio:
                    phrase.extend(data)
            elif kind == 4:
                if phrase:
                    self.on_event(dict(kind='speech', pcm=bytes(phrase), text=reply))
                    phrase.clear()
                report = json.loads(data)
                break
            elif kind == 5:
                if cancelling:
                    raise ReplyCancelled('Reply cancelled')
                raise RuntimeError(data.decode('utf-8'))
            elif kind == 6:
                self.on_event(dict(kind='context', **json.loads(data)))
            elif kind == 7:
                transcript = data.decode('utf-8', errors='replace')
                self.on_event(dict(kind='transcript', text=transcript))
            elif kind == 8:
                if len(data) % 16:
                    raise RuntimeError('Invalid board codec output')
                codes = np.frombuffer(data, '<u2').astype(np.int64).reshape(-1, 8)
            elif kind == 9:
                if phrase:
                    self.on_event(dict(kind='speech', pcm=bytes(phrase), text=reply))
                    phrase.clear()
            elif kind == 10:
                try:
                    from .pc_waveform import WaveformReconstructor, FEATURES
                    if len(data) < 8:
                        raise ValueError('Missing STFT packet header')
                    first_row, flags = struct.unpack_from('<2I',data)
                    rows = flags & 0x7fffffff
                    if not rows or len(data) != 8+rows*FEATURES*4:
                        raise ValueError('Invalid STFT packet size')
                    if renderer is None:
                        renderer = WaveformReconstructor()
                    features = np.frombuffer(data,'<f4',offset=8).reshape(rows,FEATURES)
                    renderer.append(first_row,features)
                    feature_bytes += len(data)-8
                    if stream_audio and flags & 0x80000000:
                        samples_ready = renderer.take_phrase()
                        if samples_ready:
                            self.on_event(dict(kind='speech',pcm=samples_ready,text=reply))
                except Exception as error:
                    self.close()
                    raise ConnectionError('PC audio reconstruction failed. Reconnect to the board.') from error
            elif kind == 11:
                try:
                    from .pc_waveform import WaveformReconstructor
                    if len(data) != 4:
                        raise ValueError('Invalid final STFT marker')
                    if renderer is None:
                        renderer = WaveformReconstructor()
                    renderer.finish(struct.unpack('<I',data)[0])
                    if stream_audio:
                        samples_ready = renderer.take_phrase(final=True)
                        if samples_ready:
                            self.on_event(dict(kind='speech',pcm=samples_ready,text=reply))
                except Exception as error:
                    self.close()
                    raise ConnectionError('PC audio finalization failed. Reconnect to the board.') from error
            else:
                raise RuntimeError(f'Unknown Arm event {kind}')
        if renderer is not None:
            if not renderer.finished or renderer.samples != report['audio_frames']*1920:
                raise RuntimeError('The waveform does not contain every generated audio frame')
            pcm = renderer.pcm[:renderer.samples].tobytes()
            report['waveform_reconstruction'] = 'PC'
            report['feature_transfer_bytes'] = feature_bytes
            report['pc_neural_inference'] = False
            report['pc_inference'] = True
            timing = report.setdefault('timings',{})
            timing['board_speech_synthesis_seconds'] = timing.get('speech_synthesis_seconds',0)
            timing['pc_waveform_reconstruction_seconds'] = renderer.seconds
            timing['speech_synthesis_seconds'] = timing['board_speech_synthesis_seconds']+renderer.seconds
        with wave.open(str(output), 'wb') as stream:
            stream.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
            stream.writeframes(pcm)
        report.update(text=reply, output_audio=str(output), output_audio_seconds=len(pcm)/48000,
                      input_audio=str(audio) if audio else None,
                      input_text=prompt, native_decoder=True, native_depth=True,
                      reply_steps_limit=max_new)
        if codes is not None:
            np.save(output.with_suffix('.codes.npy'), codes)
        if transcript is not None:
            report['input_transcript'] = transcript
        output.with_suffix('.json').write_text(json.dumps(report, indent=2)+'\n')
        return report

    def clear(self):
        if self.link:
            self.link.request(25, 0, 0)

    def close(self):
        if self.link:
            self.link.close()
            self.link = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audio', type=Path)
    parser.add_argument('--prompt', default='')
    parser.add_argument('--max-new', type=int, default=768)
    parser.add_argument('--out', type=Path, default=DEFAULT_BOARD_OUT/'validation')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--address', default='172.16.142.169')
    args = parser.parse_args()
    session = BoardVoiceSession(address=args.address, output_directory=args.out,
        on_event=lambda event: print(event if event['kind']!='speech' else {'kind':'speech'}, flush=True))
    try:
        session.connect()
        result = session.reply(audio=args.audio,prompt=args.prompt,max_new=args.max_new)
        if args.output:
            import shutil
            args.output.parent.mkdir(parents=True, exist_ok=True)
            original = Path(result['output_audio'])
            shutil.copy2(original, args.output)
            if original.with_suffix('.codes.npy').is_file():
                shutil.copy2(original.with_suffix('.codes.npy'), args.output.with_suffix('.codes.npy'))
            result['output_audio'] = str(args.output)
            args.output.with_suffix('.json').write_text(json.dumps(result,indent=2)+'\n')
        print(json.dumps(result),flush=True)
    finally:
        session.close()


if __name__ == '__main__':
    main()
