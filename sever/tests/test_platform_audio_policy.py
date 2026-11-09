import subprocess
import tempfile
import shutil
from pathlib import Path
import pytest
from sever.services.publish_service import _count_audio_streams, _copy_or_remux_video_for_platform


def test_copy_or_remux_video_for_platform_single_audio(tmp_path: Path) -> None:
    src = tmp_path / "single.mp4"
    src.write_bytes(b"dummy")
    dst = tmp_path / "out.mp4"

    _copy_or_remux_video_for_platform(src, dst, platform="youtube")
    assert dst.exists()
    assert dst.read_bytes() == b"dummy"


def test_copy_or_remux_video_for_platform_multi_audio(tmp_path: Path) -> None:
    # Build a real 2-audio MP4 using ffmpeg
    src = tmp_path / "multi.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:d=1",
        "-f", "lavfi", "-i", "sine=f=440:d=1",
        "-f", "lavfi", "-i", "sine=f=880:d=1",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-c:a", "aac",
        str(src),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except (subprocess.SubprocessError, FileNotFoundError):
        pytest.skip("ffmpeg not available in test environment")

    assert _count_audio_streams(src) == 2

    # YouTube should extract audio 1 (clean TTS)
    yt_dst = tmp_path / "yt.mp4"
    _copy_or_remux_video_for_platform(src, yt_dst, platform="youtube")
    assert yt_dst.exists()
    assert _count_audio_streams(yt_dst) == 1

    # Facebook / TikTok should extract audio 0 (mixed with -20dB original)
    fb_dst = tmp_path / "fb.mp4"
    _copy_or_remux_video_for_platform(src, fb_dst, platform="facebook")
    assert fb_dst.exists()
    assert _count_audio_streams(fb_dst) == 1

    tiktok_dst = tmp_path / "tiktok.mp4"
    _copy_or_remux_video_for_platform(src, tiktok_dst, platform="tiktok")
    assert tiktok_dst.exists()
    assert _count_audio_streams(tiktok_dst) == 1


@pytest.mark.asyncio
async def test_apply_speed_preserves_dual_audio_streams(tmp_path: Path) -> None:
    from sever.core.ffmpeg import FFmpegRunner
    src = tmp_path / "multi_speed.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:d=1",
        "-f", "lavfi", "-i", "sine=f=440:d=1",
        "-f", "lavfi", "-i", "sine=f=880:d=1",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-c:a", "aac",
        str(src),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except (subprocess.SubprocessError, FileNotFoundError):
        pytest.skip("ffmpeg not available in test environment")

    assert _count_audio_streams(src) == 2

    runner = FFmpegRunner()
    sped = tmp_path / "sped.mp4"
    ok = await runner.apply_speed(str(src), 1.05, str(sped))
    assert ok is True
    assert sped.exists()
    assert _count_audio_streams(sped) == 2
