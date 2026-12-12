"""PCM conversion for Qt microphone capture; saved inputs are 16-kHz mono WAV."""
from pathlib import Path
import wave

import numpy as np


def pcm_mono(data, sample_format, channels):
    types = {'uint8': np.uint8, 'int16': np.int16, 'int32': np.int32, 'float32': np.float32}
    if sample_format not in types or channels < 1:
        raise ValueError('Unsupported microphone format')
    dtype = np.dtype(types[sample_format])
    frames = len(data) // (dtype.itemsize * channels)
    if frames == 0:
        return np.zeros(0, np.float32)
    values = np.frombuffer(data, dtype=dtype, count=frames * channels).astype(np.float32)
    if sample_format == 'uint8':
        values = (values - 128) / 128
    elif sample_format == 'int16':
        values /= 32768
    elif sample_format == 'int32':
        values /= 2147483648
    values = values.reshape(-1, channels).mean(axis=1)
    if not np.isfinite(values).all():
        raise ValueError('Microphone returned nonfinite samples')
    return np.clip(values, -1, 1)


def save_recording(path, data, sample_format, channels, rate, maximum_seconds=5.):
    if rate < 1:
        raise ValueError('Invalid microphone sample rate')
    values = pcm_mono(data, sample_format, channels)[:int(rate * maximum_seconds)]
    if len(values) < rate / 10:
        raise ValueError('The recording was too short. Speak for at least a moment.')
    if rate != 16000:
        from math import gcd
        from scipy.signal import resample_poly
        divisor = gcd(rate, 16000)
        values = resample_poly(values, 16000 // divisor, rate // divisor)
    values = values[:int(16000 * maximum_seconds)]
    if np.ptp(values) < .002:
        raise ValueError('No audible input. Check the selected microphone and its input level.')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(np.rint(np.clip(values, -1, 1) * 32767).astype('<i2').tobytes())
    return len(values) / 16000


def save_raw_recording(path, data, sample_format, channels, rate, maximum_seconds=5.):
    """Save the microphone's PCM format for preprocessing by the board."""
    if rate < 1:
        raise ValueError('Invalid microphone sample rate')
    values = pcm_mono(data, sample_format, channels)
    count = min(len(values), int(rate * maximum_seconds))
    if count < rate / 10:
        raise ValueError('The recording was too short. Speak for at least a moment.')
    if np.ptp(values[:count]) < .002:
        raise ValueError('No audible input. Check the selected microphone and its input level.')
    dtype = {'uint8': 'u1', 'int16': '<i2', 'int32': '<i4', 'float32': '<f4'}[sample_format]
    samples = np.frombuffer(data, dtype=dtype, count=count * channels)
    if channels > 1:
        samples = samples.reshape(count, channels)
    from scipy.io import wavfile
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wavfile.write(path, rate, samples)
    return count / rate


def wav_duration(path):
    try:
        with wave.open(str(path), 'rb') as stream:
            return stream.getnframes() / stream.getframerate()
    except wave.Error:
        from scipy.io import wavfile
        rate, data = wavfile.read(path)
        return len(data) / rate
