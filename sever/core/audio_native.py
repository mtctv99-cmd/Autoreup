"""Native audio helpers backed by PyAV (libav bindings) + numpy.

Replaces pydub's subprocess-per-call audio handling (duration probes,
silence detection, WAV slicing) with in-process decode/encode.
"""

from __future__ import annotations

import wave
from typing import Tuple

import av
import numpy as np


def av_audio_duration(path: str) -> float:
    """Return media duration in seconds via PyAV; raises on unreadable files."""
    with av.open(path) as container:
        duration = container.duration
        if not duration:
            return 0.0
        return float(duration / av.time_base)


def decode_audio(path: str) -> Tuple[np.ndarray, int]:
    """Decode all audio to a float32 ``(frames, channels)`` array + sample rate.

    Raises RuntimeError when the file has no decodable audio stream.
    """
    with av.open(path) as container:
        stream = container.streams.audio[0]
        sample_rate = stream.rate or 0
        if sample_rate <= 0:
            raise RuntimeError(f"no sample rate for {path}")
        channels = stream.channels or 1
        frames: list[np.ndarray] = []
        for frame in container.decode(stream):
            data = frame.to_ndarray()
            if data.ndim == 1:
                data = data.reshape(1, -1)
            # Normalize every frame to (channels, samples): planar layouts
            # arrive as (channels, samples); packed layouts may arrive as
            # (samples, channels).
            if data.shape[0] != channels:
                data = data.T
            frames.append(data)
        if not frames:
            raise RuntimeError(f"no audio frames in {path}")
        samples = np.concatenate(frames, axis=1).T
        if samples.dtype.kind == "i":
            samples = (samples / max(1, np.iinfo(samples.dtype).max)).astype(np.float32)
        elif samples.dtype == np.float64:
            samples = samples.astype(np.float32)
        return samples, sample_rate


def write_wav(path: str, samples: np.ndarray, sample_rate: int) -> None:
    """Write float32 ``(frames, channels)`` audio as 16-bit PCM WAV."""
    data = samples if samples.ndim > 1 else samples.reshape(-1, 1)
    pcm = np.clip(data * 32767.0, -32768.0, 32767.0).astype(np.int16)
    with wave.open(path, "wb") as wav_file:
        wav_file.setnchannels(data.shape[1])
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm.tobytes())


def write_silent_mp3(path: str, duration: float = 0.5, rate: int = 44100) -> None:
    """Write ``duration`` seconds of mono silence as MP3 (libmp3lame), in-process.

    Replaces ``ffmpeg -f lavfi -i anullsrc ... -c:a libmp3lame`` subprocess
    spawns. Raises on encode failure.
    """
    with av.open(path, "w") as container:
        stream = container.add_stream("mp3", rate=rate)
        stream.layout = "mono"
        stream.bit_rate = 64000
        pts = 0
        total = int(duration * rate)
        for start in range(0, total, 1024):
            n = min(1024, total - start)
            frame = av.AudioFrame.from_ndarray(
                np.zeros((1, n), dtype=np.int16), format="s16", layout="mono"
            )
            frame.sample_rate = rate
            frame.pts = pts
            pts += n
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
