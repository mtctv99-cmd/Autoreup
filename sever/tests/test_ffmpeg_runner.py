from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from sever.core.ffmpeg import FFmpegError, FFmpegRunner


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
        assert list_file.read_text() == f"file '{str(input_path.resolve()).replace("'", "'\\''")}'\n"
        output_path.write_bytes(b"merged")
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert calls[0][calls[0].index("-i") + 1] == str(list_files[0])
    assert not list_files[0].exists()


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
