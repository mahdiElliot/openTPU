"""Queue PCM on the desktop speaker and publish text as its audio starts."""
from collections import deque
from time import monotonic

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QTimer, Signal
from PySide6.QtMultimedia import QAudio, QAudioFormat, QAudioSink

from .audio_synthesis import SAMPLE_RATE, trim_phrase_padding

BYTES_PER_SAMPLE = 2
BYTES_PER_SECOND = SAMPLE_RATE * BYTES_PER_SAMPLE


class ReplyPlayback(QObject):
    text_started = Signal(str)
    drained = Signal()
    failed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.format = QAudioFormat()
        self.format.setSampleRate(SAMPLE_RATE)
        self.format.setChannelCount(1)
        self.format.setSampleFormat(QAudioFormat.Int16)
        self.timer = QTimer(self)
        self.timer.setInterval(15)
        self.timer.timeout.connect(self.pump)
        self.volume = .7
        self.sink = self.device = self.output = self.buffer = None
        self.chunks, self.text_marks = deque(), deque()
        self.phrases = deque()
        self.total = self.written = 0
        self.expected_end = 0.0
        self.phrase_mode = self.phrases_done = False
        self.prebuffer_bytes = 0
        self.playing_phrases = False
        self.finished = False

    def begin(self, device, *, phrases=False, prebuffer_seconds=0):
        self.stop()
        if device is None or not device.isFormatSupported(self.format):
            return False
        self.device = device
        self.phrase_mode = phrases
        self.prebuffer_bytes = int(prebuffer_seconds * BYTES_PER_SECOND) if phrases else 0
        return True

    def make_sink(self, buffer_bytes):
        self.sink = QAudioSink(self.device, self.format, self)
        self.sink.setVolume(self.volume)
        self.sink.setBufferSize(buffer_bytes)

    def play_buffered(self, pcm, text, marks):
        """Let Qt pull continuously from an already complete PCM buffer."""
        cues = [(min(ms * BYTES_PER_SECOND // 1000, len(pcm) - 2), text[:end])
                for ms, end in marks]
        self.play_pcm(pcm, cues)

    def play_pcm(self, pcm, cues):
        if self.device is None or not pcm:
            self.fail()
            return
        self.buffer = QBuffer(self)
        self.buffer.setData(QByteArray(pcm))
        self.buffer.open(QIODevice.ReadOnly)
        self.total = self.written = len(pcm)
        self.text_marks.extend(cues)
        self.finished = True
        # Early playback can compete with inference for host scheduling.
        # Make room for more audio on the device while both are active.
        buffer_bytes = BYTES_PER_SECOND * 3 // (4 if self.phrase_mode else 10)
        self.make_sink(buffer_bytes)
        self.expected_end = monotonic() + len(pcm) / BYTES_PER_SECOND
        self.sink.start(self.buffer)
        self.timer.start()
        self.pump()

    def enqueue(self, pcm, text):
        if self.device is None or not pcm:
            return
        if self.phrase_mode:
            phrase = trim_phrase_padding(pcm)
            if phrase:
                self.phrases.append((phrase, text))
                self.play_next_phrase()
            return
        if self.sink is None:
            self.make_sink(BYTES_PER_SECOND // 10)
            self.output = self.sink.start()
            if self.output is None:
                self.fail()
                return
            self.timer.start()
        self.text_marks.append((self.total, text))
        self.total += len(pcm)
        self.chunks.append(pcm)
        self.pump()

    def play_next_phrase(self):
        if not self.phrase_mode or self.sink is not None:
            return
        if self.phrases:
            if (not self.playing_phrases and not self.phrases_done
                    and sum(len(pcm) for pcm, _ in self.phrases) < self.prebuffer_bytes):
                return
            pcm_parts, cues = [], []
            offset = 0
            while self.phrases:
                pcm, text = self.phrases.popleft()
                cues.append((offset, text))
                pcm_parts.append(pcm)
                offset += len(pcm)
            self.playing_phrases = True
            self.play_pcm(b''.join(pcm_parts), cues)
        elif self.phrases_done:
            self.stop()
            self.drained.emit()

    def pump(self):
        if self.sink is None:
            return
        if self.sink.error() not in (QAudio.NoError, QAudio.UnderrunError):
            self.fail()
            return
        while self.chunks:
            chunk = self.chunks[0]
            available = self.sink.bytesFree()
            size = min(len(chunk), available - available % BYTES_PER_SAMPLE)
            if size <= 0:
                break
            sent = self.output.write(chunk[:size])
            if sent < 0:
                self.fail()
                return
            if sent == 0:
                break
            self.written += sent
            self.expected_end = max(self.expected_end, monotonic()) + sent / BYTES_PER_SECOND
            if sent < len(chunk):
                self.chunks[0] = chunk[sent:]
            else:
                self.chunks.popleft()
        played = self.sink.processedUSecs() * BYTES_PER_SECOND // 1_000_000
        while self.text_marks and self.text_marks[0][0] < min(played, self.written):
            _, text = self.text_marks.popleft()
            self.text_started.emit(text)
        # The speaker can briefly report Idle while data written in this tick
        # is still reaching the backend. Confirm the last buffer had time to play.
        tail_played = played + BYTES_PER_SAMPLE >= self.total or monotonic() >= self.expected_end
        source_drained = self.buffer is None or self.buffer.atEnd()
        if (self.finished and not self.chunks and source_drained and tail_played
                and self.sink.state() == QAudio.IdleState):
            if self.phrase_mode:
                self.release_sink(drain=True)
                QTimer.singleShot(0, self.play_next_phrase)
            else:
                self.stop(drain=True)
                self.drained.emit()

    def finish(self):
        if self.phrase_mode:
            self.phrases_done = True
            if self.sink is None:
                self.play_next_phrase()
            else:
                self.pump()
            return
        self.finished = True
        if self.sink is None:
            self.stop()
            self.drained.emit()
        else:
            self.pump()

    def fail(self):
        self.stop()
        self.failed.emit()

    def release_sink(self, *, drain=False):
        self.timer.stop()
        if self.sink is not None:
            if drain:
                self.sink.stop()
            else:
                self.sink.reset()
            self.sink.deleteLater()
        if self.buffer is not None:
            self.buffer.close()
            self.buffer.deleteLater()
        self.sink = self.output = self.buffer = None
        self.chunks.clear()
        self.text_marks.clear()
        self.total = self.written = 0
        self.expected_end = 0.0
        self.finished = False

    def stop(self, *, drain=False):
        self.release_sink(drain=drain)
        self.device = None
        self.phrases.clear()
        self.phrase_mode = self.phrases_done = False
        self.playing_phrases = False
        self.prebuffer_bytes = 0
