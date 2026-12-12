"""Read completed pairs of words using the host's local Flite voice."""
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

import numpy as np

from .audio_synthesis import SAMPLE_RATE


class WordPairs:
    """Keep the last unfinished word across updates from the tokenizer."""
    def __init__(self):
        self.end = 0

    def update(self, text, *, final=False):
        start = self.end
        words = 0
        for match in re.finditer(r'\S+', text[start:]):
            if not final and start + match.end() == len(text):
                break
            if not any(character.isalnum() for character in match.group()):
                continue
            words += 1
            if words == 2:
                end = start + match.end()
                chunk = text[self.end:end].strip()
                self.end = end
                words = 0
                yield chunk, text[:end]
        if final and words:
            chunk = text[self.end:].strip()
            self.end = len(text)
            yield chunk, text


def render_words(text):
    """Return mono 24 kHz PCM with a short pause between spoken pairs."""
    text = text.translate(str.maketrans({'‘': "'", '’': "'", '“': '"', '”': '"', '\x00': ' '}))
    with TemporaryDirectory(prefix='opentpu_words_') as directory:
        (Path(directory) / 'words.txt').write_text(text, encoding='utf-8')
        try:
            result = subprocess.run(
                ['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi',
                 '-i', 'flite=textfile=words.txt:voice=rms', '-ac', '1', '-ar', str(SAMPLE_RATE),
                 '-f', 's16le', 'pipe:1'],
                cwd=directory, capture_output=True, timeout=5, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError(
                'The local voice needs FFmpeg with Flite. Select LFM voice to hear the reply.'
            ) from None
    pcm = np.frombuffer(result.stdout, dtype='<i2')
    audible = np.flatnonzero(np.abs(pcm.astype(np.int32)) >= 48)
    if not len(audible):
        return b''
    # Flite pads standalone utterances. Keep the edges of each word while
    # removing its long leading and trailing silence before joining pairs.
    first = max(0, int(audible[0]) - SAMPLE_RATE // 50)
    end = int(audible[-1]) + 1
    trailing = SAMPLE_RATE // (10 if text.rstrip().endswith(('.', '!', '?')) else 20)
    return pcm[first:end].tobytes() + bytes(2 * trailing)
