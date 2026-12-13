"""Desktop controls and worker cleanup, without accessing audio hardware."""
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.fixture(scope='module')
def ui():
    # Qt's Python 3.10 typing shim must not precede the genuine Self backport.
    pytest.importorskip('typing_extensions')
    pytest.importorskip('PySide6')
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from tools.zu3eg import voice_ui
    app = voice_ui.QApplication.instance() or voice_ui.QApplication([])
    yield voice_ui, app


@pytest.fixture
def window(ui, monkeypatch, tmp_path):
    module, app = ui

    class AudioOutput(module.QObject):
        def setVolume(self, volume):
            pass

        def setDevice(self, device):
            pass

    class Player(module.QObject):
        errorOccurred = module.Signal(object)

        def setAudioOutput(self, output):
            pass

        def stop(self):
            pass

    def no_devices(self):
        self.inputs = self.outputs = []

    monkeypatch.setattr(module, 'QAudioOutput', AudioOutput)
    monkeypatch.setattr(module, 'QMediaPlayer', Player)
    monkeypatch.setattr(module.VoiceWindow, '_devices', no_devices)
    options = SimpleNamespace(address='192.168.200.2', directory=tmp_path,
        source=tmp_path, output_directory=tmp_path, connect=False, no_autoplay=True,
        screenshot=None, smoke_test=None, smoke_followup=None, quit_after_reply=False)
    widget = module.VoiceWindow(options)
    widget.show()
    yield widget
    widget.close()
    deadline = time.monotonic() + 5
    while not widget.worker_stopped and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.001)
    assert widget.worker_stopped and not widget.thread.isRunning()


def test_send_and_stop_do_not_block_gui_or_start_microphone(window):
    requests = []
    window.reply_requested.disconnect(window.worker.reply)
    window.reply_requested.connect(requests.append)
    assert window.reply_voice.currentData() == 'phrases'
    assert not window.send_button.isEnabled() and window.capture is None
    window._ready({'mel_frames': 512})
    window.text_input.setText('Remember the slogan')
    window.send()
    assert requests == [dict(audio=None, prompt='Remember the slogan', max_new=768)]
    assert window.busy and window.stop_button.isEnabled()
    assert not window.send_button.isEnabled() and window.capture is None
    window._event({'kind': 'text', 'text': 'Rem'})
    assert window.assistant.text.text() == 'Rem'
    window.stop_reply()
    assert window.cancel.is_set() and not window.stop_button.isEnabled()
    window._cancelled('Reply cancelled')
    window.text_input.setText('Try again')
    window.send()
    assert not window.cancel.is_set() and len(requests) == 2


def test_complete_reply_and_fatal_disconnect_update_controls(window, tmp_path):
    window._ready({'mel_frames': 512})
    top_row = window.centralWidget().layout().itemAt(0).layout()
    assert top_row is not None and top_row.indexOf(window.connect_button) >= 0
    assert window.connect_button.text() == 'Disconnect'
    window.add_message('user', 'Hello')
    window.assistant = window.add_message('assistant', 'Listening…')
    window._complete(dict(text='Hello back', output_audio=str(tmp_path / 'reply.wav'),
        wall_seconds=21., output_audio_seconds=3., turn_complete=True,
        context_used=123, context_capacity=512,
        language_decode={'wall_tokens_per_second': 11.5}))
    assert window.assistant.text.text() == 'Hello back'
    assert not window.assistant.audio.isHidden()
    assert '11.5 tok/s' in window.status.text() and '123/512' in window.context.text()
    window.clear_chat()
    assert window.messages_layout.count() == 2 and window.assistant is None
    window._failed('Board disconnected', True)
    assert not window.connected and not window.record_button.isEnabled()
    assert window.connect_button.isEnabled() and window.error_label.text() == 'Board disconnected'


def test_voice_transcript_is_shown_on_user_message(window, tmp_path):
    import wave

    path = tmp_path / 'speech.wav'
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(bytes(32000))
    requests = []
    window.reply_requested.disconnect(window.worker.reply)
    window.reply_requested.connect(requests.append)
    window._ready({'mel_frames': 512})
    window.attach(path)
    window.send()
    window._event({'kind': 'transcript', 'text': 'Can you hear me?'})
    assert requests[0]['audio'] == str(path)
    assert 'Heard: Can you hear me?' in window.user_message.text.text()
    assert window.user_message.path == str(path)
    assert window.assistant.text.text() == 'Listening…'


@pytest.mark.parametrize(('mode', 'flag'), [('phrases', 'stream_audio')])
def test_streaming_reply_text_follows_tokens_while_playing(ui, window, monkeypatch, mode, flag):
    module, _ = ui
    from tools.zu3eg import voice_playback

    class Sink(module.QObject):
        played = 0

        def __init__(self, device, audio_format, parent):
            super().__init__(parent)
            self.pcm = bytearray()

        def setVolume(self, volume):
            pass

        def setBufferSize(self, size):
            pass

        def start(self, source=None):
            if source is not None:
                self.pcm.extend(bytes(source.data()))
            return self

        def bytesFree(self):
            return 4800

        def write(self, data):
            self.pcm.extend(data)
            return len(data)

        def error(self):
            return module.QAudio.NoError

        def processedUSecs(self):
            return self.played

        def reset(self):
            self.pcm.clear()

    monkeypatch.setattr(voice_playback, 'QAudioSink', Sink)
    window.outputs = [SimpleNamespace(isFormatSupported=lambda _: True)]
    window.speaker.addItem('Test speaker')
    requests = []
    window.reply_requested.disconnect(window.worker.reply)
    window.reply_requested.connect(requests.append)
    window._ready({'mel_frames': 512})
    window.reply_voice.setCurrentIndex(window.reply_voice.findData(mode))
    window.autoplay.setChecked(True)
    window.text_input.setText('Hello')
    window.send()
    assert requests[0][flag] and window.playback.sink is None
    window._event({'kind': 'text', 'text': 'Hel'})
    assert window.assistant.text.text() == 'Hel'
    window._event({'kind': 'text', 'text': 'Hello there friend'})
    assert window.assistant.text.text() == 'Hello there friend'
    pcm = b'\x00\x10' * 1200
    window._event({'kind': 'speech', 'pcm': pcm, 'text': 'Hello there'})
    if mode == 'phrases':
        assert window.playback.sink is None
        window.playback.finish()
    assert len(window.playback.sink.pcm) == 2400
    window.playback.sink.played = 10000
    window.playback.pump()
    assert window.assistant.text.text() == 'Hello there friend'
    window.stop_playback()
    window._event({'kind': 'text', 'text': 'Hello there friend!'})
    assert window.assistant.text.text() == 'Hello there friend!'
    window._event({'kind': 'speech', 'pcm': pcm, 'text': 'Hello there friend'})
    assert window.playback.sink is None


@pytest.fixture
def buffered_sink(ui, monkeypatch):
    from tools.zu3eg import voice_playback

    module, _ = ui

    class BufferedSink(module.QObject):
        played = 0
        started = False
        drained = False

        def __init__(self, device, audio_format, parent):
            super().__init__(parent)

        def setVolume(self, volume):
            pass

        def setBufferSize(self, size):
            pass

        def start(self, audio):
            self.source = audio
            self.started = True

        def processedUSecs(self):
            return self.played

        def state(self):
            return module.QAudio.IdleState if self.source.atEnd() else module.QAudio.ActiveState

        def error(self):
            return module.QAudio.NoError

        def stop(self):
            self.drained = True

        def reset(self):
            pass

    monkeypatch.setattr(voice_playback, 'QAudioSink', BufferedSink)
    return BufferedSink


def test_continuous_voice_shows_tokens_before_the_audio_is_ready(ui, window, tmp_path, buffered_sink):
    import wave

    _, app = ui
    window.outputs = [SimpleNamespace(isFormatSupported=lambda _: True)]
    window.speaker.addItem('Test speaker')
    requests = []
    window.reply_requested.disconnect(window.worker.reply)
    window.reply_requested.connect(requests.append)
    window._ready({'mel_frames': 512})
    window.reply_voice.setCurrentIndex(window.reply_voice.findData('lfm'))
    window.autoplay.setChecked(True)
    window.text_input.setText('Hello')
    window.send()
    assert requests[0]['time_words'] and 'stream_audio' not in requests[0]
    for text in ('Hello', 'Hello world'):
        producer = threading.Thread(target=window.worker.event.emit,
                                    args=({'kind': 'text', 'text': text},))
        producer.start()
        producer.join()
        app.processEvents()
        assert window.assistant.text.text() == text
        assert window.busy and window.playback.sink is None

    path = tmp_path / 'reply.wav'
    pcm = bytes(48000)
    with wave.open(str(path), 'wb') as reply:
        reply.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        reply.writeframes(pcm)
    window._complete(dict(text='Hello world.', output_audio=str(path), wall_seconds=18.,
        output_audio_seconds=1., turn_complete=True, word_marks=[(200, 5), (650, 12)]))
    sink = window.playback.sink
    assert sink.started and bytes(sink.source.data()) == pcm
    assert window.assistant.text.text() == 'Hello world.'
    sink.played = 250000
    window.playback.pump()
    assert window.assistant.text.text() == 'Hello world.'
    sink.source.readAll()
    sink.played = 1000000
    window.playback.pump()
    assert sink.drained and window.playback.sink is None


def test_early_phrase_playback_waits_for_the_next_complete_buffer(ui, window, buffered_sink):
    _, app = ui
    playback = window.playback
    assert playback.begin(SimpleNamespace(isFormatSupported=lambda _: True), phrases=True)
    ended = []
    playback.drained.connect(lambda: ended.append(True))

    def drain(sink):
        sink.source.readAll()
        sink.played = 50000
        playback.pump()
        app.processEvents()
        assert sink.drained

    first = b'\x00\x10' * 1200
    second = b'\x00\x20' * 1200
    playback.enqueue(first, 'Hello.')
    assert bytes(playback.sink.source.data()) == first
    drain(playback.sink)
    assert playback.sink is None and not ended
    playback.enqueue(second, 'Hello. How are you?')
    playback.enqueue(first, 'Hello. How are you? Ready?')
    assert bytes(playback.sink.source.data()) == second
    playback.finish()
    drain(playback.sink)
    assert bytes(playback.sink.source.data()) == first and not ended
    drain(playback.sink)
    assert playback.sink is None and ended == [True]


def test_early_phrase_startup_buffer_joins_ready_clips(window, buffered_sink):
    playback = window.playback
    assert playback.begin(SimpleNamespace(isFormatSupported=lambda _: True),
                          phrases=True, prebuffer_seconds=.1)
    first = b'\x00\x10' * 1200
    second = b'\x00\x20' * 1200
    playback.enqueue(first, 'Hello.')
    assert playback.sink is None
    playback.enqueue(second, 'Hello. How are you?')
    assert bytes(playback.sink.source.data()) == first + second
    assert list(playback.text_marks) == [(0, 'Hello.'), (len(first), 'Hello. How are you?')]


def test_worker_releases_failed_connection_before_retry(ui, monkeypatch, tmp_path):
    module, _ = ui
    sessions, failures, ready = [], [], []

    class Session:
        def __init__(self, *args, **kwargs):
            sessions.append(self)
            self.closed = False

        def connect(self):
            if len(sessions) == 1:
                raise ConnectionError('Board unavailable')
            return {'mel_frames': 512}

        def close(self):
            self.closed = True

    monkeypatch.setattr(module, 'VoiceSession', Session)
    options = SimpleNamespace(directory=tmp_path, source=tmp_path, output_directory=tmp_path)
    worker = module.ModelWorker(options, threading.Event())
    worker.failed.connect(lambda message, fatal: failures.append((message, fatal)))
    worker.ready.connect(ready.append)
    worker.connect_board('192.168.200.2')
    assert failures == [('Board unavailable', True)] and sessions[0].closed
    assert worker.session is None
    worker.connect_board('192.168.200.2')
    assert ready == [{'mel_frames': 512}] and not sessions[1].closed
    worker.shutdown()
    assert sessions[1].closed and worker.session is None


def test_ui_import_keeps_transformers_compatible():
    pytest.importorskip('PySide6')
    pytest.importorskip('transformers')
    result = subprocess.run([sys.executable, '-c',
        'import tools.zu3eg.voice_ui; from transformers import AutoTokenizer; print("IMPORT_OK")'],
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert 'IMPORT_OK' in result.stdout


def test_worker_requests_and_gui_updates_keep_their_thread_affinity(window, ui, monkeypatch):
    _,app=ui
    main_thread=threading.get_ident()
    requests,updates=[],[]
    window.worker.result.disconnect(window._complete)
    monkeypatch.setattr(window.status,'setText',lambda text:updates.append((threading.get_ident(),text)))
    class Session:
        def reply(self,**request):
            requests.append(threading.get_ident())
            window.worker.event.emit({'kind':'status','message':'Worker status'})
            return {}
        def close(self):pass
    window.worker.session=Session()
    window.reply_requested.emit({})
    deadline=time.monotonic()+5
    while not updates and time.monotonic()<deadline:
        app.processEvents()
        time.sleep(.001)
    assert requests and requests[0]!=main_thread
    assert updates==[(main_thread,'Worker status')]


def test_native_audio_jobs_reuse_one_python_thread_state(window, ui):
    import ctypes
    import numpy as np
    fft=pytest.importorskip('scipy.fft')
    _,app=ui
    get_state=ctypes.pythonapi.PyThreadState_Get
    get_state.restype=ctypes.c_void_p
    get_id=ctypes.pythonapi.PyThreadState_GetID
    get_id.argtypes=[ctypes.c_void_p]
    get_id.restype=ctypes.c_uint64
    states=[]
    window.worker.result.disconnect(window._complete)
    class Session:
        def reply(self,**request):
            states.append(get_id(get_state()))
            fft.irfft(np.zeros((6,641),np.complex128),n=1280,workers=2)
            return {}
        def close(self):pass
    window.worker.session=Session()
    for count in (1,2,3):
        window.reply_requested.emit({})
        deadline=time.monotonic()+5
        while len(states)<count and time.monotonic()<deadline:
            app.processEvents()
            time.sleep(.001)
        assert len(states)==count
        # Let the slot return to Qt before dispatching the next native job.
        time.sleep(.03)
        app.processEvents()
    assert len(set(states))==1


def test_launch_with_native_audio_exits_after_two_worker_requests(ui,tmp_path):
    script=r'''
import sys,wave
from pathlib import Path
import numpy as np
from tools.zu3eg import voice_ui as ui
from tools.zu3eg.pc_waveform import WaveformReconstructor
class AudioOutput(ui.QObject):
    def setVolume(self,value):pass
    def setDevice(self,value):pass
class Player(ui.QObject):
    errorOccurred=ui.Signal(object)
    def setAudioOutput(self,value):pass
    def stop(self):pass
def no_devices(self):self.inputs=[];self.outputs=[]
ui.QAudioOutput=AudioOutput
ui.QMediaPlayer=Player
ui.VoiceWindow._devices=no_devices
root=Path(sys.argv[1])
input=root/'input.wav'
with wave.open(str(input),'wb') as stream:
    stream.setparams((1,2,24000,0,'NONE','not compressed'))
    stream.writeframes(bytes(4800))
class Session:
    def __init__(self,*args,on_event):
        self.root=Path(args[3]);self.event=on_event;self.model=None;self.count=0
    def connect(self):return {'mel_frames':512}
    def reply(self,**request):
        self.count+=1
        renderer=WaveformReconstructor()
        features=np.zeros((6,1282),np.float32)
        features[:,:641]=-9
        renderer.append(0,features);renderer.finish(6)
        self.root.mkdir(parents=True,exist_ok=True)
        output=self.root/f'reply_{self.count}.wav'
        with wave.open(str(output),'wb') as stream:
            stream.setparams((1,2,24000,0,'NONE','not compressed'))
            stream.writeframes(renderer.pcm[:renderer.samples].tobytes())
        self.event({'kind':'text','text':'Hello.'})
        return dict(text='Hello.',output_audio=str(output),wall_seconds=.01,
                    output_audio_seconds=.08,turn_complete=True)
    def clear(self):pass
    def close(self):pass
ui.VoiceSession=Session
sys.argv=['voice_ui','--no-autoplay','--smoke-test',str(input),
          '--smoke-followup','Again','--quit-after-reply',
          '--output-directory',str(root/'output')]
ui.main()
'''
    result=subprocess.run([sys.executable,'-X','faulthandler','-c',script,str(tmp_path)],
        capture_output=True,text=True,timeout=25,
        env={**os.environ,'QT_QPA_PLATFORM':'offscreen','OPENBLAS_NUM_THREADS':'1'})
    assert result.returncode==0,result.stdout+'\n'+result.stderr
    assert result.stdout.count('VOICE_UI_REPLY ')==2
