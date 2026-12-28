"""Download stage skips static-image slideshow videos."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sever.config.static import resolve_ffmpeg_path
from sever.workers.download_worker import (
    DownloadInput,
    DownloadOutput,
    DownloadWorker,
    StaticSlideshowError,
)


def _make(tmp_path, name, video_filter, seconds=12):
    path = tmp_path / name
    subprocess.run(
        [resolve_ffmpeg_path(), "-y", "-v", "error",
         "-f", "lavfi", "-i", video_filter,
         "-c:v", "libx264", "-preset", "ultrafast", "-an",
         str(path)],
        check=True, capture_output=True,
    )
    return str(path)


def _worker(tmp_path, video_path):
    worker = DownloadWorker.__new__(DownloadWorker)
    worker.stage = "download"
    worker._blackboard = AsyncMock()
    worker._blackboard.redis_client.llen = AsyncMock(return_value=0)
    worker._blackboard.set_job_fields = AsyncMock()
    worker._downloader = AsyncMock()
    worker._downloader.download_and_validate = AsyncMock(
        return_value=SimpleNamespace(video_path=video_path, duration=12.0)
    )
    worker._apply_default_speed = AsyncMock(return_value=(video_path, 12.0))
    return worker


def _input(tmp_path):
    return DownloadInput(
        job_id="static-job",
        video_url="https://example/video",
        output_dir=str(tmp_path),
        download_type="video",
        cookie_path=None,
        profile_id=None,
        platform="bilibili",
        profile_name="",
        estimated_duration=12.0,
    )


@pytest.mark.asyncio
async def test_static_slideshow_aborts_download_stage(tmp_path):
    path = _make(tmp_path, "static.mp4", "color=c=navy:s=320x180:r=25:d=12")
    worker = _worker(tmp_path, path)
    with patch("sever.config.static.get_backpressure_chunk_threshold", return_value=999),             patch("sever.config.static.get_static_vision_enabled", return_value=False):
        with pytest.raises(StaticSlideshowError, match="static_image_video"):
            await worker.execute_stage(_input(tmp_path))
    worker._blackboard.set_job_fields.assert_awaited()
    fields = worker._blackboard.set_job_fields.await_args.args[1]
    assert fields["content_static_slideshow"] == "true"
    worker._apply_default_speed.assert_not_awaited()


@pytest.mark.asyncio
async def test_motion_video_continues_pipeline(tmp_path):
    path = _make(tmp_path, "motion.mp4", "testsrc2=s=320x180:r=25:d=12")
    worker = _worker(tmp_path, path)
    with patch("sever.config.static.get_backpressure_chunk_threshold", return_value=999),             patch("sever.config.static.get_static_vision_enabled", return_value=False):
        result = await worker.execute_stage(_input(tmp_path))
    assert isinstance(result, DownloadOutput)
    assert result.video_path == path
    worker._apply_default_speed.assert_awaited_once()
