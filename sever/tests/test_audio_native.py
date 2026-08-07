from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sever.core.audio_native import av_audio_duration, decode_audio, write_silent_mp3, write_wav
from sever.services.audio_chunk_service import AudioChunkService
from sever.services.qc_service import QCService

_SAMPLE_RATE = 16000


def _make_wav(path: Path, *, duration: float = 2.0, tone_s: float = 1.0, amplitude: float = 0.5) -> None:
    n = int(duration * _SAMPLE_RATE)
    t = np.arange(n) / _SAMPLE_RATE
    samples = np.zeros(n, dtype=np.float32)
    tone_end = min(n, int(tone_s * _SAMPLE_RATE))
    samples[:tone_end] = amplitude * np.sin(2 * np.pi * 440.0 * t[:tone_end])
    write_wav(str(path), samples, _SAMPLE_RATE)


def test_audio_native_roundtrip(tmp_path: Path) -> None:
    wav = tmp_path / "tone.wav"
    _make_wav(wav, duration=1.0, tone_s=1.0)

    samples, sample_rate = decode_audio(str(wav))
    assert sample_rate == _SAMPLE_RATE
    assert samples.shape == (_SAMPLE_RATE, 1)
    assert 0.0 < abs(float(np.max(samples))) <= 1.0
    assert av_audio_duration(str(wav)) == pytest.approx(1.0, abs=0.02)


def test_write_silent_mp3_roundtrip(tmp_path: Path) -> None:
    mp3 = tmp_path / "silent.mp3"
    write_silent_mp3(str(mp3))

    assert mp3.exists() and mp3.stat().st_size > 1000
    assert av_audio_duration(str(mp3)) == pytest.approx(0.5, abs=0.1)
    samples, sample_rate = decode_audio(str(mp3))
    assert sample_rate == 44100
    assert float(np.max(np.abs(samples))) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.asyncio
async def test_qc_validate_audio_accepts_valid_wav(tmp_path: Path) -> None:
    wav = tmp_path / "tone.wav"
    _make_wav(wav)

    valid, reason = await QCService().validate_audio(str(wav))
    assert valid is True
    assert reason == "ok"


@pytest.mark.asyncio
async def test_qc_validate_audio_reports_corrupt_file(tmp_path: Path) -> None:
    broken = tmp_path / "broken.wav"
    broken.write_bytes(b"x" * 2000)

    valid, reason = await QCService().validate_audio(str(broken))
    assert valid is False
    assert reason == "corrupt_file"


@pytest.mark.asyncio
async def test_qc_validate_audio_rejects_too_short(tmp_path: Path) -> None:
    wav = tmp_path / "short.wav"
    _make_wav(wav, duration=0.05, tone_s=0.05)

    valid, reason = await QCService().validate_audio(str(wav))
    assert valid is False
    assert reason == "duration_too_short"


@pytest.mark.asyncio
async def test_qc_detect_silence_finds_edge_silence(tmp_path: Path) -> None:
    wav = tmp_path / "edges.wav"
    _make_wav(wav, duration=2.0, tone_s=1.0)

    start, end = await QCService().detect_silence(str(wav), threshold=-30)
    # WAV is 1s tone followed by 1s silence.
    assert start == pytest.approx(0.0, abs=0.2)
    assert end == pytest.approx(1.0, abs=0.2)


def test_audio_chunk_detects_silence_between_tone_segments(tmp_path: Path) -> None:
    wav = tmp_path / "gap.wav"
    # 1s tone, 1s silence, 1s tone.
    n = 3 * _SAMPLE_RATE
    t = np.arange(n) / _SAMPLE_RATE
    samples = np.zeros(n, dtype=np.float32)
    samples[: _SAMPLE_RATE] = 0.5 * np.sin(2 * np.pi * 440.0 * t[: _SAMPLE_RATE])
    samples[2 * _SAMPLE_RATE :] = 0.5 * np.sin(2 * np.pi * 440.0 * t[2 * _SAMPLE_RATE :])
    write_wav(str(wav), samples, _SAMPLE_RATE)

    audio, sample_rate = decode_audio(str(wav))
    points = AudioChunkService()._detect_silence_points(audio, sample_rate)
    assert len(points) == 1
    assert points[0]["time"] == pytest.approx(1.5, abs=0.2)


def test_audio_chunk_splits_wav_at_split_points(tmp_path: Path) -> None:
    wav = tmp_path / "src.wav"
    _make_wav(wav, duration=2.0, tone_s=2.0)

    audio, sample_rate = decode_audio(str(wav))
    output_dir = tmp_path / "chunks"
    output_dir.mkdir()

    paths = AudioChunkService()._split_audio_chunks(audio, sample_rate, [0.0, 1.0, 2.0], str(output_dir))
    assert [Path(p).name for p in paths] == ["audio_chunk_0.wav", "audio_chunk_1.wav"]
    assert av_audio_duration(paths[0]) == pytest.approx(1.0, abs=0.05)
    assert av_audio_duration(paths[1]) == pytest.approx(1.0, abs=0.05)
