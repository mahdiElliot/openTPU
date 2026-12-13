"""Desktop voice chat connected to the optimized physical MYIR FPGA runtime."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import threading
import traceback
import wave

import numpy as np
# Load the Python 3.10 Self backport before PySide's signature support adds its
# own typing.Self. Otherwise torch/transformers annotations fail during import.
import typing_extensions
from PySide6.QtCore import QObject, QThread, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtMultimedia import (QAudio, QAudioFormat, QAudioOutput, QAudioSource,
                                  QMediaDevices, QMediaPlayer)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget)

from .audio_synthesis import SAMPLE_RATE
from .build_audio import DEFAULT_SOURCE, DEFAULT_VOICE_OUT
from .voice_audio import pcm_mono, save_raw_recording, wav_duration
from .voice_playback import ReplyPlayback
from .voice_session import ReplyCancelled, VOICE_REPLY_STEPS
from .board_audio import BoardVoiceSession as VoiceSession


STYLE = '''
QWidget { background:#10161e; color:#e7edf5; font-size:14px; }
QLabel, QCheckBox { background:transparent; }
QMainWindow { background:#10161e; }
QFrame#composer { background:#17212d; border:1px solid #2b3a4c; border-radius:14px; }
QFrame#bubble { background:#1c2937; border:1px solid #2b3a4c; border-radius:12px; }
QLabel#muted { color:#99acc2; background:transparent; }
QLabel#error { color:#ffb8b8; background:#42272d; padding:10px; border-radius:8px; }
QPushButton { background:#26384c; border:1px solid #3c526d; border-radius:8px; padding:9px 14px; }
QPushButton:hover { background:#354d67; }
QPushButton:disabled { color:#65778c; background:#1c2937; border-color:#29394a; }
QPushButton#record { background:#a94750; border-color:#d17178; font-weight:600; min-width:140px; }
QPushButton#send { background:#31736b; border-color:#60a599; font-weight:600; }
QLineEdit, QComboBox, QSpinBox { background:#101923; border:1px solid #3b4c61; border-radius:7px; padding:8px; }
QLineEdit:focus { border-color:#70c5b5; }
QScrollArea { border:0; }
QProgressBar { border:0; background:#27394d; border-radius:3px; height:6px; }
QProgressBar::chunk { background:#69bfae; border-radius:3px; }
QCheckBox { spacing:8px; }
'''


class ModelThread(QThread):
    def run(self):
        # A Python entry frame keeps its thread state alive throughout Qt's
        # event loop. A plain QThread creates/deletes one around each slot;
        # native audio callbacks can then reacquire a retired state on Send.
        self.exec()


class ModelWorker(QObject):
    event = Signal(object)
    ready = Signal(object)
    result = Signal(object)
    failed = Signal(str, bool)
    cancelled = Signal(str)
    disconnected = Signal()
    closed = Signal()

    def __init__(self, options, cancel):
        super().__init__()
        self.options, self.cancel = options, cancel
        self.session = None

    @Slot(str)
    def connect_board(self, address):
        try:
            self.release()
            settings=dict(on_event=self.event.emit)
            if getattr(self.options,'client_only',False):
                settings['allow_recovery']=False
            self.session = VoiceSession(self.options.directory, self.options.source, address,
                self.options.output_directory,**settings)
            self.session.cancel = self.cancel
            profile = self.session.connect()
            self.ready.emit(profile)
        except ReplyCancelled as error:
            self.release()
            self.cancelled.emit(str(error))
        except Exception as error:
            traceback.print_exc()
            self.release()
            self.failed.emit(str(error), True)

    @Slot(object)
    def reply(self, request):
        try:
            if self.session is None:
                raise RuntimeError('Connect to the FPGA first')
            self.result.emit(self.session.reply(**request))
        except ReplyCancelled as error:
            self.cancelled.emit(str(error))
        except Exception as error:
            traceback.print_exc()
            fatal = isinstance(error, (OSError, ConnectionError))
            cause = error.__cause__
            while cause is not None:
                fatal = fatal or isinstance(cause, OSError)
                cause = cause.__cause__
            if self.session and self.session.model:
                model = self.session.model
                fatal = fatal or model.error is not None or getattr(model.backend, 'device_error', None) is not None
            if fatal:
                self.release()
            self.failed.emit(str(error), fatal)

    @Slot()
    def clear(self):
        if self.session:
            self.session.clear()

    def release(self):
        if self.session:
            self.session.close()
            self.session = None

    @Slot()
    def disconnect_board(self):
        self.release()
        self.disconnected.emit()

    @Slot()
    def shutdown(self):
        try:
            self.release()
        finally:
            self.closed.emit()


class Message(QFrame):
    def __init__(self, role, text, play):
        super().__init__()
        self.setObjectName('bubble')
        self.play_callback = play
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        title = QLabel('YOU' if role == 'user' else 'LFM · FPGA')
        title.setObjectName('muted')
        layout.addWidget(title)
        self.text = QLabel(text)
        self.text.setTextFormat(Qt.PlainText)
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.text.setStyleSheet('background:transparent; font-size:16px;')
        layout.addWidget(self.text)
        self.audio = QPushButton('▶ Play recording' if role == 'user' else '▶ Play voice')
        self.audio.hide()
        self.audio.clicked.connect(lambda: self.play_callback(self.path))
        layout.addWidget(self.audio, alignment=Qt.AlignLeft)

    def set_audio(self, path):
        self.path = str(path)
        self.audio.show()


class VoiceWindow(QMainWindow):
    connect_requested = Signal(str)
    reply_requested = Signal(object)
    clear_requested = Signal()
    disconnect_requested = Signal()
    shutdown_requested = Signal()

    def __init__(self, options):
        super().__init__()
        self.options = options
        self.cancel = threading.Event()
        self.connected = self.busy = self.recording = self.closing = self.worker_stopped = False
        self.pending_audio = None
        self.pending_duration = 0
        self.user_message = self.assistant = None
        self.streaming_reply = self.buffered_reply = self.autoplay_file = False
        self.capture = self.capture_stream = None
        self.raw = bytearray()
        self.maximum_recording = 5.
        self.exit_code = 0
        self.smoke_turn = 0
        self.setWindowTitle('openTPU Voice · LFM2.5-Audio')
        self.resize(1040, 850)
        self.setMinimumSize(820, 680)
        self.setStyleSheet(STYLE)
        self.output = QAudioOutput(self)
        self.output.setVolume(.7)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.output)
        self.player.errorOccurred.connect(lambda *_: self.error('Audio playback failed. Try another speaker output.'))
        self.playback = ReplyPlayback(self)
        self.playback.drained.connect(self._playback_finished)
        self.playback.failed.connect(self._playback_failed)
        self._build()
        self._devices()
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._record_tick)
        self.thread = ModelThread(self)
        self.worker = ModelWorker(options, self.cancel)
        self.worker.moveToThread(self.thread)
        self.connect_requested.connect(self.worker.connect_board)
        self.reply_requested.connect(self.worker.reply)
        self.clear_requested.connect(self.worker.clear)
        self.disconnect_requested.connect(self.worker.disconnect_board)
        self.shutdown_requested.connect(self.worker.shutdown)
        self.worker.ready.connect(self._ready)
        self.worker.event.connect(self._event)
        self.worker.result.connect(self._complete)
        self.worker.failed.connect(self._failed)
        self.worker.cancelled.connect(self._cancelled)
        self.worker.disconnected.connect(self._disconnected)
        self.worker.closed.connect(self.thread.quit)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self._closed)
        self.thread.start()
        self._controls()
        if options.connect:
            QTimer.singleShot(0, self.connect_board)

    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(24, 18, 24, 20)
        layout.setSpacing(14)
        connection = QHBoxLayout()
        connection.addWidget(QLabel('FPGA'))
        self.address = QLineEdit(self.options.address)
        self.address.setMaximumWidth(175)
        connection.addWidget(self.address)
        self.connect_button = QPushButton('Connect')
        self.connect_button.clicked.connect(self.connect_board)
        connection.addWidget(self.connect_button)
        connection.addStretch()
        self.new_chat = QPushButton('New chat')
        self.new_chat.clicked.connect(self.clear_chat)
        connection.addWidget(self.new_chat)
        layout.addLayout(connection)
        self.error_label = QLabel()
        self.error_label.setObjectName('error')
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.messages = QWidget()
        self.messages_layout = QVBoxLayout(self.messages)
        self.messages_layout.setContentsMargins(0, 0, 8, 0)
        self.messages_layout.setSpacing(12)
        self.empty = QLabel('Talk to your FPGA\n\nRecord a question or choose a WAV to start.')
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setObjectName('muted')
        self.empty.setStyleSheet('font-size:20px;')
        self.messages_layout.addWidget(self.empty)
        self.messages_layout.addStretch()
        self.scroll.setWidget(self.messages)
        layout.addWidget(self.scroll, stretch=1)
        self.status = QLabel('Connect to load the voice model.')
        self.status.setObjectName('muted')
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)
        composer = QFrame()
        composer.setObjectName('composer')
        controls = QVBoxLayout(composer)
        self.attachment = QLabel('Voice messages: up to 5 seconds. Recent turns are remembered.')
        self.attachment.setObjectName('muted')
        controls.addWidget(self.attachment)
        self.text_input = QLineEdit()
        self.text_input.setPlaceholderText('Type a message, or add instructions to your recording…')
        self.text_input.returnPressed.connect(self.send)
        self.text_input.textChanged.connect(self._controls)
        controls.addWidget(self.text_input)
        row = QHBoxLayout()
        self.record_button = QPushButton('● Record')
        self.record_button.setObjectName('record')
        self.record_button.clicked.connect(self.toggle_record)
        row.addWidget(self.record_button)
        self.choose_button = QPushButton('Choose WAV')
        self.choose_button.clicked.connect(self.choose_wav)
        row.addWidget(self.choose_button)
        self.remove_button = QPushButton('Clear audio')
        self.remove_button.clicked.connect(self.remove_audio)
        row.addWidget(self.remove_button)
        self.meter = QProgressBar()
        self.meter.setRange(0, 100)
        self.meter.setTextVisible(False)
        self.meter.setMaximumWidth(90)
        self.meter.setFixedHeight(8)
        self.meter.setToolTip('Microphone level')
        row.addWidget(self.meter)
        row.addStretch()
        self.stop_button = QPushButton('Stop reply')
        self.stop_button.clicked.connect(self.stop_reply)
        row.addWidget(self.stop_button)
        self.send_button = QPushButton('Send')
        self.send_button.setObjectName('send')
        self.send_button.clicked.connect(self.send)
        row.addWidget(self.send_button)
        controls.addLayout(row)
        devices = QHBoxLayout()
        devices.addWidget(QLabel('Microphone'))
        self.microphone = QComboBox()
        self.microphone.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        devices.addWidget(self.microphone, stretch=1)
        devices.addWidget(QLabel('Speaker'))
        self.speaker = QComboBox()
        self.speaker.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.speaker.currentIndexChanged.connect(self._speaker_changed)
        devices.addWidget(self.speaker, stretch=1)
        controls.addLayout(devices)
        settings = QHBoxLayout()
        settings.addWidget(QLabel('Reply voice'))
        self.reply_voice = QComboBox()
        self.reply_voice.addItem('LFM voice, early phrases', 'phrases')
        self.reply_voice.addItem('LFM voice, continuous', 'lfm')
        self.reply_voice.setToolTip('Continuous plays the complete reply. Early phrases play as they are ready.')
        settings.addWidget(self.reply_voice)
        self.autoplay = QCheckBox('Play automatically')
        self.autoplay.setChecked(not self.options.no_autoplay)
        settings.addWidget(self.autoplay)
        self.stop_audio = QPushButton('Stop playback')
        self.stop_audio.clicked.connect(self.stop_playback)
        settings.addWidget(self.stop_audio)
        settings.addStretch()
        settings.addWidget(QLabel('Reply limit'))
        self.reply_limit = QSpinBox()
        self.reply_limit.setRange(32, VOICE_REPLY_STEPS)
        self.reply_limit.setFixedWidth(100)
        self.reply_limit.setFixedHeight(38)
        self.reply_limit.setValue(VOICE_REPLY_STEPS)
        settings.addWidget(self.reply_limit)
        controls.addLayout(settings)
        layout.addWidget(composer)
        self.context = QLabel('Audio saved locally · board inference + PC waveform reconstruction')
        self.context.setObjectName('muted')
        layout.addWidget(self.context)

    def _devices(self):
        self.inputs = [d for d in QMediaDevices.audioInputs() if d.preferredFormat().isValid()]
        self.outputs = [d for d in QMediaDevices.audioOutputs() if d.preferredFormat().isValid()]
        for device in self.inputs:
            self.microphone.addItem(device.description())
        for device in self.outputs:
            self.speaker.addItem(device.description())
        for combo, devices, default in ((self.microphone, self.inputs, QMediaDevices.defaultAudioInput()),
                                        (self.speaker, self.outputs, QMediaDevices.defaultAudioOutput())):
            for index, device in enumerate(devices):
                if device.id() == default.id():
                    combo.setCurrentIndex(index)
        self._speaker_changed(self.speaker.currentIndex())

    def _speaker_changed(self, index):
        if hasattr(self, 'outputs') and 0 <= index < len(self.outputs):
            if self.streaming_reply:
                self.stop_playback()
            self.output.setDevice(self.outputs[index])

    def _controls(self):
        idle = self.connected and not self.busy and not self.closing
        self.record_button.setEnabled(idle and bool(getattr(self, 'inputs', [])))
        self.choose_button.setEnabled(idle and not self.recording)
        self.send_button.setEnabled(idle and not self.recording and bool(self.pending_audio or self.text_input.text().strip()))
        self.remove_button.setEnabled(idle and self.pending_audio is not None and not self.recording)
        self.new_chat.setEnabled(idle and not self.recording)
        self.stop_button.setEnabled(self.busy and self.connected and not self.closing)
        self.connect_button.setEnabled(not self.busy and not self.recording and not self.closing)
        self.connect_button.setText('Disconnect' if self.connected else 'Connect')
        self.address.setEnabled(not self.connected and not self.busy)
        self.text_input.setEnabled(not self.busy and not self.closing)
        self.reply_limit.setEnabled(idle and not self.recording)
        self.microphone.setEnabled(idle and not self.recording)
        self.reply_voice.setEnabled(not self.busy and not self.recording and not self.closing)

    def error(self, message):
        self.error_label.setText(message)
        self.error_label.show()

    def connect_board(self):
        self.error_label.hide()
        self.stop_playback()
        self.busy = True
        self.cancel.clear()
        if self.connected:
            self.disconnect_requested.emit()
        else:
            self.status.setText('Connecting and loading the model…')
            self.progress.setRange(0, 0)
            self.progress.show()
            self.connect_requested.emit(self.address.text().strip())
        self._controls()

    @Slot(object)
    def _ready(self, profile):
        self.connected, self.busy = True, False
        self.maximum_recording = min(5., (profile['mel_frames'] - 1) / 100)
        self.status.setText('Ready. Record a question, choose a WAV, or type a message.')
        self.progress.hide()
        self._controls()
        print('VOICE_UI_READY', flush=True)
        if self.options.screenshot and not self.options.smoke_test:
            QTimer.singleShot(400, self.screenshot)
        if self.options.smoke_test:
            self.attach(self.options.smoke_test)
            if self.pending_audio is None:
                self._failed(self.error_label.text(), False)
                return
            self.text_input.setText(self.options.smoke_prompt)
            QTimer.singleShot(300, self.send)

    def attach(self, path):
        try:
            duration = wav_duration(path)
            if duration > self.maximum_recording + .1:
                raise ValueError(f'This WAV is {duration:.1f} seconds. Choose a clip of up to {self.maximum_recording:.1f} seconds.')
            self.pending_audio, self.pending_duration = Path(path), duration
            self.attachment.setText(f'{Path(path).name} · {duration:.1f} seconds')
            self.error_label.hide()
        except Exception as error:
            self.error(str(error))
        self._controls()

    def choose_wav(self):
        name, _ = QFileDialog.getOpenFileName(self, 'Choose a voice message', '', 'WAV audio (*.wav)')
        if name:
            self.attach(Path(name))

    def remove_audio(self):
        self.pending_audio = None
        self.attachment.setText('Voice messages: up to 5 seconds. Recent turns are remembered.')
        self._controls()

    def toggle_record(self):
        if self.recording:
            self.finish_recording()
            return
        self.stop_playback()
        self.remove_audio()
        self.error_label.hide()
        device = self.inputs[self.microphone.currentIndex()]
        format = QAudioFormat()
        format.setSampleRate(16000)
        format.setChannelCount(1)
        format.setSampleFormat(QAudioFormat.Int16)
        if not device.isFormatSupported(format):
            format = device.preferredFormat()
        names = {QAudioFormat.UInt8: 'uint8', QAudioFormat.Int16: 'int16',
                 QAudioFormat.Int32: 'int32', QAudioFormat.Float: 'float32'}
        if format.sampleFormat() not in names:
            self.error('This microphone format is unsupported. Choose another input.')
            return
        self.capture_format, self.capture_name = format, names[format.sampleFormat()]
        self.capture = QAudioSource(device, format, self)
        self.raw = bytearray()
        self.capture_stream = self.capture.start()
        if self.capture_stream is None or self.capture.error() != QAudio.NoError:
            self.error('The microphone could not start. Choose another input and try again.')
            self.capture.stop()
            self.capture.deleteLater()
            self.capture = None
            return
        self.recording = True
        self.capture_stream.readyRead.connect(self._read_microphone)
        self.capture.stateChanged.connect(self._microphone_state)
        self.record_button.setText('■ Stop & send')
        self.status.setText('Recording… press Stop & send when finished.')
        self.timer.start()
        self._controls()

    def _read_microphone(self):
        if self.recording and self.capture_stream:
            self.raw.extend(bytes(self.capture_stream.readAll()))

    def _microphone_state(self, state):
        if self.recording and state == QAudio.StoppedState and self.capture.error() != QAudio.NoError:
            self.finish_recording(send=False)
            self.error('The microphone stopped unexpectedly. Check the selected input.')

    def _record_tick(self):
        if not self.recording:
            return
        self._read_microphone()
        f = self.capture_format
        duration = len(self.raw) / (f.sampleRate() * f.bytesPerFrame())
        self.status.setText(f'Recording {duration:.1f} / {self.maximum_recording:.1f} seconds…')
        tail = bytes(self.raw[-f.sampleRate() * f.bytesPerFrame() // 20:])
        try:
            values = pcm_mono(tail, self.capture_name, f.channelCount())
            level = float(np.sqrt(np.mean(values ** 2))) if len(values) else 0
            self.meter.setValue(min(100, int(level * 500)))
        except ValueError:
            self.meter.setValue(0)
        if duration >= self.maximum_recording:
            self.finish_recording()

    def finish_recording(self, send=True):
        if not self.recording:
            return
        self._read_microphone()
        self.recording = False
        self.timer.stop()
        self.capture.stop()
        self.capture.deleteLater()
        self.capture = self.capture_stream = None
        self.record_button.setText('● Record')
        self.meter.setValue(0)
        if send:
            try:
                stamp = datetime.now().strftime('%H%M%S_%f')
                path = self.options.output_directory / 'recordings' / f'microphone_{stamp}.wav'
                f = self.capture_format
                save_raw_recording(path, self.raw, self.capture_name, f.channelCount(),
                               f.sampleRate(), self.maximum_recording)
                self.attach(path)
                self.send()
            except Exception as error:
                self.status.setText('Ready to record again.')
                self.error(str(error))
        self._controls()

    def add_message(self, role, text):
        self.empty.hide()
        bubble = Message(role, text, self.play)
        self.messages_layout.insertWidget(self.messages_layout.count() - 1, bubble)
        QTimer.singleShot(0, lambda: self.scroll.verticalScrollBar().setValue(self.scroll.verticalScrollBar().maximum()))
        return bubble

    def send(self):
        if not self.connected or self.busy or self.recording or self.closing:
            return
        prompt = self.text_input.text().strip()
        if not prompt and self.pending_audio is None:
            return
        self.stop_playback()
        self.error_label.hide()
        self.cancel.clear()
        message = prompt
        if self.pending_audio:
            message = f'Voice message · {self.pending_duration:.1f}s' + ('\n' + prompt if prompt else '')
        self.user_message = self.add_message('user', message)
        if self.pending_audio:
            self.user_message.set_audio(self.pending_audio)
        self.assistant = self.add_message('assistant', 'Listening…')
        voice = self.reply_voice.currentData()
        if self.autoplay.isChecked():
            index = self.speaker.currentIndex()
            device = self.outputs[index] if 0 <= index < len(self.outputs) else None
            self.streaming_reply = self.playback.begin(device, phrases=voice == 'phrases',
                                                       prebuffer_seconds=8)
            self.buffered_reply = voice == 'lfm' and self.streaming_reply
            self.autoplay_file = not self.streaming_reply
        request = dict(audio=str(self.pending_audio) if self.pending_audio else None,
                       prompt=prompt, max_new=self.reply_limit.value())
        if voice == 'two_words':
            request['two_word_voice'] = True
        elif self.buffered_reply:
            request['time_words'] = True
        elif voice == 'phrases' and self.streaming_reply:
            request['stream_audio'] = True
        self.text_input.clear()
        self.remove_audio()
        self.busy = True
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText('Processing your message…')
        self._controls()
        self.reply_requested.emit(request)

    @Slot(object)
    def _event(self, event):
        kind = event['kind']
        if kind == 'status':
            self.status.setText(event['message'])
            self.progress.setRange(0, 0)
        elif kind == 'transcript' and self.user_message:
            label = self.user_message.text
            label.setText(f'{label.text()}\nHeard: {event["text"]}')
        elif kind == 'text' and event['text']:
            self._show_reply_text(event['text'])
        elif kind == 'speech' and self.streaming_reply and not self.buffered_reply:
            self.playback.enqueue(event['pcm'], event['text'])
        elif kind == 'prefill':
            self.progress.setRange(0, event['total'])
            self.progress.setValue(event['done'])
            self.status.setText(f'Reading conversation · {event["done"]}/{event["total"]} tokens')
        elif kind == 'context':
            note = ' · older turns removed' if event['dropped_pairs'] else ''
            self.context.setText(f'Context: {event["prompt_tokens"]}/{event["capacity"]} tokens{note} · audio saved locally')
        elif kind == 'audio_frame':
            self.status.setText(f'Generating speech · {event["frames"] * .08:.1f} seconds prepared')

    @Slot(object)
    def _complete(self, report):
        self.busy = False
        self.progress.hide()
        if self.assistant:
            self._show_reply_text(report['text'])
            self.assistant.set_audio(report['output_audio'])
        rate = report.get('language_decode', {}).get('wall_tokens_per_second')
        suffix = f' · decoder {rate:.1f} tok/s' if rate else ''
        if not report.get('turn_complete', False):
            suffix += {
                'audio_capacity': ' · speech limit reached',
                'context_capacity': ' · context limit reached',
            }.get(report.get('stop_reason'), ' · reply limit reached')
        self.status.setText(f'Ready · response {report["wall_seconds"]:.1f}s · voice {report["output_audio_seconds"]:.1f}s{suffix}')
        dropped = ' · older turns trimmed' if report.get('history_dropped_pairs') else ''
        self.context.setText(f'Context: {report.get("context_used", 0)}/{report.get("context_capacity", 512)} tokens{dropped} · audio saved locally')
        self._controls()
        if self.autoplay_file and self.autoplay.isChecked() and not self.closing:
            self.play(report['output_audio'])
        print('VOICE_UI_REPLY', json.dumps(dict(text=report['text'], output_audio=report['output_audio'],
                                               report=str(Path(report['output_audio']).with_suffix('.json')))), flush=True)
        if self.options.screenshot:
            QTimer.singleShot(300, self.screenshot)
        self.smoke_turn += 1
        if self.buffered_reply:
            self._play_continuous(report)
        elif self.streaming_reply:
            self.playback.finish()
        else:
            self._advance_smoke()

    def _play_continuous(self, report):
        try:
            with wave.open(report['output_audio'], 'rb') as reply:
                if (reply.getframerate(), reply.getnchannels(), reply.getsampwidth()) != (SAMPLE_RATE, 1, 2):
                    raise ValueError('Expected mono 24 kHz PCM')
                pcm = reply.readframes(reply.getnframes())
            self.playback.play_buffered(pcm, report['text'], report.get('word_marks', []))
        except (OSError, ValueError, wave.Error):
            self.playback.fail()

    def _advance_smoke(self):
        if self.options.smoke_test and self.options.smoke_followup and self.smoke_turn == 1:
            self.text_input.setText(self.options.smoke_followup)
            QTimer.singleShot(500, self.send)
        elif self.options.quit_after_reply:
            QTimer.singleShot(700, self.close)

    @Slot(str, bool)
    def _failed(self, message, fatal):
        print('VOICE_UI_ERROR', message, flush=True)
        self.stop_playback()
        self.busy = False
        if fatal:
            self.connected = False
        self.progress.hide()
        self.status.setText('Check the connection and try again.' if fatal else 'Ready for another message.')
        self.error(message)
        if self.assistant:
            self.assistant.text.setText('Reply failed. This turn was not added to conversation memory.')
        self._controls()
        if self.options.smoke_test:
            self.options.output_directory.mkdir(parents=True, exist_ok=True)
            (self.options.output_directory / 'ui_error.json').write_text(json.dumps(dict(error=message, fatal=fatal), indent=2))
            self.exit_code = 1
            if self.options.screenshot:
                QTimer.singleShot(100, self.screenshot)
            QTimer.singleShot(500, self.close)

    @Slot(str)
    def _cancelled(self, message):
        self.stop_playback()
        self.busy = False
        self.progress.hide()
        self.status.setText(message + ' · ready for another message')
        if self.assistant:
            self.assistant.text.setText('Stopped. This turn was not added to conversation memory.')
        self._controls()

    def stop_reply(self):
        self.stop_playback()
        self.cancel.set()
        self.stop_button.setEnabled(False)
        self.status.setText('Stopping after the current FPGA operation…')

    def clear_chat(self):
        if self.busy or self.recording:
            return
        self.stop_playback()
        self.clear_requested.emit()
        while self.messages_layout.count() > 2:
            item = self.messages_layout.takeAt(1)
            if item.widget():
                item.widget().deleteLater()
        self.user_message = self.assistant = None
        self.empty.show()
        self.context.setText('New conversation · audio saved locally')

    @Slot()
    def _disconnected(self):
        self.connected = self.busy = False
        self.status.setText('Connect to load the voice model.')
        self.progress.hide()
        self.clear_chat()
        self._controls()

    def _show_reply_text(self, text):
        if self.assistant is None or self.assistant.text.text() == text:
            return
        scrollbar = self.scroll.verticalScrollBar()
        following = scrollbar.value() == scrollbar.maximum()
        self.assistant.text.setText(text)
        if following:
            QTimer.singleShot(0, self, lambda: scrollbar.setValue(scrollbar.maximum()))

    @Slot()
    def _playback_finished(self):
        self.streaming_reply = self.buffered_reply = False
        self._advance_smoke()

    @Slot()
    def _playback_failed(self):
        self.streaming_reply = self.buffered_reply = False
        self.error('Live playback failed. You can play the saved reply when it is ready.')
        if not self.busy:
            self._advance_smoke()

    def stop_playback(self):
        self.player.stop()
        self.playback.stop()
        self.autoplay_file = False
        self.streaming_reply = self.buffered_reply = False

    def play(self, path):
        self.stop_playback()
        self.player.setSource(QUrl.fromLocalFile(str(Path(path).resolve())))
        self.player.play()

    def screenshot(self):
        path = Path(self.options.screenshot)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.grab().save(str(path))

    def closeEvent(self, event: QCloseEvent):
        if self.worker_stopped:
            event.accept()
            return
        event.ignore()
        if self.closing:
            return
        self.closing = True
        self.cancel.set()
        self.finish_recording(send=False)
        self.stop_playback()
        self.status.setText('Closing after the current FPGA operation…')
        self._controls()
        self.shutdown_requested.emit()

    @Slot()
    def _closed(self):
        self.worker_stopped = True
        self.close()


def launch(options):
    # FFT modules and their process-wide cleanup hooks belong to the
    # main Python thread, before Qt creates the inference/audio threads.
    from .pc_waveform import prepare
    prepare()
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    options.output_directory = options.output_directory or options.directory / 'voice_chats' / stamp
    app = QApplication(sys.argv[:1])
    app.setFont(QFont('DejaVu Sans', 10))
    window = VoiceWindow(options)
    window.show()
    result = app.exec()
    # finished can reach the GUI before the native thread's TLS cleanup ends.
    # wait releases the GIL, allowing that cleanup to complete before shutdown.
    window.thread.wait()
    return window.exit_code or result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address',default='172.16.142.169')
    parser.add_argument('--directory', type=Path, default=DEFAULT_VOICE_OUT)
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--output-directory', type=Path)
    parser.add_argument('--prepare-board', action='store_true', help='prepare the local FPGA before opening the UI')
    parser.add_argument('--client-only',action='store_true',default=sys.platform=='win32',
                        help='use the running Ethernet service without Vivado/JTAG recovery')
    parser.add_argument('--no-connect', action='store_false', dest='connect', default=True)
    parser.add_argument('--no-autoplay', action='store_true')
    parser.add_argument('--screenshot', type=Path)
    parser.add_argument('--smoke-test', type=Path, help='send a real WAV automatically after connecting')
    parser.add_argument('--smoke-prompt', default='', help='optional text to send with the test WAV')
    parser.add_argument('--smoke-followup', help='send a second text turn to exercise conversation memory')
    parser.add_argument('--quit-after-reply', action='store_true')
    options = parser.parse_args()
    with ExitStack() as stack:
        if options.prepare_board and options.client_only:
            parser.error('--prepare-board and --client-only cannot be used together')
        if options.prepare_board and options.connect and options.address=='172.16.142.169':
            if sys.platform!='linux':
                parser.error('--prepare-board is supported by the Linux development workstation')
            from .voice_setup import local_board_session
            try:
                stack.enter_context(local_board_session())
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                detail = (getattr(error, 'stderr', '') or str(error)).strip()
                parser.exit(1, f'openTPU setup: {detail}\n')
        raise SystemExit(launch(options))


if __name__ == '__main__':
    main()
