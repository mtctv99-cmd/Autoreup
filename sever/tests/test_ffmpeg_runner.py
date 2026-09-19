from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from sever.core.ffmpeg import FFmpegError, FFmpegRunner
from sever.core.hwaccel import HWAccelConfig


def _runner_with(hwaccel: HWAccelConfig) -> FFmpegRunner:
    runner = FFmpegRunner.__new__(FFmpegRunner)
    runner.hwaccel = hwaccel
    runner.encoder = hwaccel.encoder
    runner.use_gpu = hwaccel.use_gpu
    runner.ffmpeg_path = "ffmpeg"
    runner.ffprobe_path = "ffprobe"
    return runner


def test_ffmpeg_runner_defaults_to_repo_local_tools_when_present() -> None:
    runner = FFmpegRunner()

    assert runner.ffmpeg_path == str(Path("data/tools/ffmpeg").resolve())
    assert runner.ffprobe_path == str(Path("data/tools/ffprobe").resolve())


@pytest.mark.asyncio
async def test_ffmpeg_runner_concat_uses_safe_list_file_and_escapes_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    input_path = tmp_path / "title's folder" / "seg_0.mp4"
    output_path = tmp_path / "title's folder" / "final.mp4"
    input_path.parent.mkdir()
    input_path.write_bytes(b"segment")

    calls: list[list[str]] = []
    list_files: list[Path] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        list_file = Path(cmd[cmd.index("-i") + 1])
        list_files.append(list_file)
        assert "title's folder" not in str(list_file)
        escaped_path = str(input_path.resolve()).replace("'", "'\\''")
        assert list_file.read_text() == f"file '{escaped_path}'\n"
        output_path.write_bytes(b"merged")
        return b"", b""

    async def fake_duration(path: str) -> float:
        return 1.0

    monkeypatch.setattr(runner, "_run_command", fake_run_command)
    monkeypatch.setattr(runner, "get_duration", fake_duration)
    monkeypatch.setattr(runner, "_faststart", AsyncMock())

    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert calls[0][calls[0].index("-i") + 1] == str(list_files[0])
    assert calls[0][calls[0].index("-c:v") + 1] == "copy"
    assert calls[0][calls[0].index("-c:a") + 1] == "copy"
    assert not list_files[0].exists()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ffmpeg_runner_get_duration_falls_back_to_ffmpeg_when_ffprobe_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="missing-ffprobe")

    calls: list[tuple[str, ...]] = []

    async def fake_create_subprocess_exec(*cmd, stdout, stderr):
        calls.append(cmd)
        if cmd[0] == "missing-ffprobe":
            raise FileNotFoundError("missing-ffprobe")
        return Mock(communicate=AsyncMock(return_value=(b"", b"Duration: 00:00:01.25, start: 0.000000")), returncode=1)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create_subprocess_exec)

    assert await runner.get_duration("/tmp/input.mp4") == 1.25
    assert calls == [
        ("missing-ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", "/tmp/input.mp4"),
        ("ffmpeg", "-i", "/tmp/input.mp4"),
    ]

@pytest.mark.asyncio
async def test_ffmpeg_runner_concat_falls_back_to_reencode_when_stream_copy_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    input_path = tmp_path / "seg_0.mp4"
    output_path = tmp_path / "final.mp4"
    input_path.write_bytes(b"segment")

    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        if "-f" in cmd and "concat" in cmd:
            raise FFmpegError("concat copy failed")
        output_path.write_bytes(b"merged")
        return b"", b""

    async def fake_dimensions(path: str) -> tuple[int, int]:
        return 1920, 1080

    monkeypatch.setattr(runner, "_run_command", fake_run_command)
    monkeypatch.setattr(runner, "get_dimensions", fake_dimensions)
    monkeypatch.setattr(runner, "_faststart", AsyncMock())

    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert "-filter_complex" in calls[-1]  # re-encode fallback ran
    assert len(calls) == 2

@pytest.mark.asyncio
async def test_ffmpeg_runner_concat_falls_back_when_duration_verification_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    input_path = tmp_path / "seg_0.mp4"
    output_path = tmp_path / "final.mp4"
    input_path.write_bytes(b"segment")

    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        if "-f" in cmd and "concat" in cmd:
            output_path.write_bytes(b"merged")
        return b"", b""

    async def fake_duration(path: str) -> float:
        # Input durations are known; the merged output looks truncated.
        return 1.0 if path == str(input_path) else 0.5

    async def fake_dimensions(path: str) -> tuple[int, int]:
        return 1920, 1080

    monkeypatch.setattr(runner, "_run_command", fake_run_command)
    monkeypatch.setattr(runner, "get_duration", fake_duration)
    monkeypatch.setattr(runner, "get_dimensions", fake_dimensions)
    monkeypatch.setattr(runner, "_faststart", AsyncMock())

    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert "-filter_complex" in calls[-1]
    filter_complex = calls[-1][calls[-1].index("-filter_complex") + 1]
    assert "scale=1920:1080:force_original_aspect_ratio=decrease" in filter_complex
    assert "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1" in filter_complex


def test_hw_encode_options_cpu_passthrough() -> None:
    runner = _runner_with(HWAccelConfig.cpu())
    assert runner._hw_encode_options("setpts=1.0") == ([], "setpts=1.0", "libx264")


def test_hw_encode_options_nvenc_passthrough() -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    assert runner._hw_encode_options("setpts=1.0") == ([], "setpts=1.0", "h264_nvenc")


def test_hw_encode_options_vaapi_wires_device_and_hwupload() -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    pre, fv, enc = runner._hw_encode_options("setpts=1.0")
    assert enc == "h264_vaapi"
    assert "-init_hw_device" in pre
    assert any("vaapi" in flag for flag in pre)
    assert fv == "setpts=1.0,format=nv12,hwupload"


def test_hw_encode_options_vaapi_without_filter_adds_vf() -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    pre, fv, enc = runner._hw_encode_options()
    assert fv == "format=nv12,hwupload"
    assert enc == "h264_vaapi"


def test_hw_encode_options_vaapi_label_suffix_has_no_leading_comma() -> None:
    # Regression: "[v]" + ",format=nv12,hwupload" used to produce
    # "[v],format=nv12,hwupload", which ffmpeg rejects as "No such filter: ''".
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    pre, fv, enc = runner._hw_encode_options("[v]")
    assert fv == "[v]format=nv12,hwupload"
    assert enc == "h264_vaapi"


@pytest.mark.asyncio
async def test_apply_speed_uses_vaapi_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    await runner.apply_speed("in.mp4", 0.85, "out.mp4")
    cmd = calls[0]
    assert cmd[cmd.index("-c:v") + 1] == "h264_vaapi"
    assert cmd.index("-init_hw_device") < cmd.index("-i")
    assert cmd[cmd.index("-filter:v") + 1].endswith(",format=nv12,hwupload")


@pytest.mark.asyncio
async def test_convert_to_cfr_uses_vaapi_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    await runner.convert_to_cfr("in.mp4", "out.mp4", 30)
    cmd = calls[0]
    assert cmd[cmd.index("-c:v") + 1] == "h264_vaapi"
    assert cmd.index("-init_hw_device") < cmd.index("-i")
    assert cmd[cmd.index("-vf") + 1] == "format=nv12,hwupload"


@pytest.mark.asyncio
async def test_apply_speed_includes_start_time(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.cpu())
    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    await runner.apply_speed("in.mp4", 0.9, "out.mp4", start_time=35.5)
    cmd = calls[0]
    assert "-ss" in cmd
    ss_idx = cmd.index("-ss")
    assert cmd[ss_idx + 1] == "35.500"
    assert ss_idx < cmd.index("-i")

