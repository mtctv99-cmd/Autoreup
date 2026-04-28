from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sever.services.render_service import RenderService


class _FFmpeg:
    ffmpeg_path = "ffmpeg"
    ffprobe_path = "ffprobe"
    encoder = "h264_nvenc"
    use_gpu = True

    def __init__(self, *, video_duration: float = 4.0, audio_duration: float = 2.0) -> None:
        self._durations = [video_duration, audio_duration]

    async def get_duration(self, path: str) -> float:
        return self._durations.pop(0)


class _Proc:
    returncode = 0

    async def communicate(self):
        return b"", b""


@pytest.mark.asyncio
async def test_render_service_builds_single_pass_cpu_command(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    ok = await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False, "preset": "veryfast", "crf": 26},
            "sync": {"mode": "fast"},
            "background_audio": {"enabled": False},
        },
    )

    assert ok is True
    cmd = calls[0]
    assert cmd.count("-filter_complex") == 1
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-preset") + 1] == "veryfast"
    assert cmd[cmd.index("-crf") + 1] == "26"
    assert "-r" in cmd and cmd[cmd.index("-r") + 1] == "30"
    assert "-fps_mode" in cmd and cmd[cmd.index("-fps_mode") + 1] == "cfr"
    filter_complex = cmd[cmd.index("-filter_complex") + 1]
    assert "setpts=" in filter_complex
    assert "ass='" in filter_complex
    assert "amix" not in filter_complex


@pytest.mark.asyncio
async def test_render_service_omits_heavy_filters_when_disabled(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="line1\nline2",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "sync": {"mode": "fast"},
            "background_audio": {"enabled": False},
            "logo": {"enabled": False},
            "lip_sync": {"enabled": False},
            "subtitle": {"font_size": 36, "font_color": "#00FF00"},
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "movie=" not in filter_complex
    assert "amix" not in filter_complex
    ass_path = output_path.with_suffix(".ass")
    assert not ass_path.exists()
