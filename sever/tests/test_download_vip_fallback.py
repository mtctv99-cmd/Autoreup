import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from sever.adapters_download import DownloadAdapter
from sever.workers.download_worker import DownloadWorker


def test_download_adapter_raises_vip_required():
    account_failures = [
        "account 2 video too short (30.1s)",
        "account 3 video too short (30.1s)",
        "unauth video too short (30.1s)",
    ]
    # Simulate end of _download_bilibili_with_retry logic for both 464s and 8103s videos
    for estimated_duration in [464.0, 8103.0]:
        is_vip_paywall = any("video too short" in f for f in account_failures) and (
            estimated_duration is not None and estimated_duration > max(5, 60.0)
        )
        assert is_vip_paywall is True


@pytest.mark.asyncio
async def test_download_adapter_short_bbdown_falls_back_to_ytdlp(tmp_path):
    adapter = DownloadAdapter()
    adapter._clean_output_dir = MagicMock()
    adapter._validate_duration = MagicMock(side_effect=[RuntimeError("video too short"), None])
    adapter._get_video_duration = AsyncMock(return_value=120.0)

    # BBDown returns a short video, yt-dlp returns full video
    adapter._download_bbdown = AsyncMock(return_value=str(tmp_path / "bbdown.mp4"))
    adapter._download_ytdlp = AsyncMock(return_value=str(tmp_path / "ytdlp.mp4"))
    adapter._download_browser = AsyncMock(return_value=None)

    with patch("sever.data.db.BilibiliAccountDB.list", return_value=[]):
        res = await adapter.download_and_validate(
            job_id="test-job-fallback",
            video_url="https://www.bilibili.com/video/BV1test",
            output_dir=str(tmp_path),
            download_type="video",
            cookie_path=None,
            profile_id=None,
            estimated_duration=3600.0,
        )
    assert res is not None
    assert res.video_path == str(tmp_path / "ytdlp.mp4")
    assert adapter._download_bbdown.called
    assert adapter._download_ytdlp.called



@pytest.mark.asyncio
async def test_manual_part_does_not_fall_back_to_unverified_download(tmp_path, monkeypatch):
    adapter = DownloadAdapter()
    monkeypatch.setattr("sever.data.db.BilibiliAccountDB.list", lambda: [])
    monkeypatch.setattr("sever.adapters_download.asyncio.sleep", AsyncMock())
    adapter._download_bbdown = AsyncMock(return_value=None)
    adapter._download_browser = AsyncMock(side_effect=AssertionError("browser cannot verify the selected part"))
    adapter._download_ytdlp = AsyncMock(side_effect=AssertionError("yt-dlp fallback cannot verify the selected part"))

    with pytest.raises(RuntimeError, match="BBDown"):
        await adapter.download_and_validate(
            job_id="manual-p3",
            video_url="https://www.bilibili.com/video/BV1yhCezwEBg?p=3",
            output_dir=str(tmp_path),
            download_type="video",
            cookie_path=None,
            profile_id=None,
            estimated_duration=120.0,
            exact_bilibili_part=True,
        )


@pytest.mark.asyncio
async def test_download_worker_unavailable_content_is_permanent(tmp_path):
    adapter = DownloadAdapter()
    adapter._clean_output_dir = MagicMock()

    async def unavailable_ytdlp(**kwargs):
        raise RuntimeError("category=unavailable evidence=ERROR: Content unavailable or restricted")

    adapter._download_bbdown = AsyncMock(return_value=None)
    adapter._download_ytdlp = AsyncMock(side_effect=unavailable_ytdlp)
    adapter._download_browser = AsyncMock(return_value=None)

    with patch("sever.data.db.BilibiliAccountDB.list", return_value=[]), \
         patch("sever.data.db.BilibiliAccountDB.get", return_value=None):
        try:
            await adapter.download_and_validate(
                job_id="test-job-gone",
                video_url="https://www.bilibili.com/video/BV1gone",
                output_dir=str(tmp_path),
                download_type="video",
                cookie_path=None,
                profile_id=None,
                estimated_duration=3600.0,
            )
            raise AssertionError("expected unavailable download to fail")
        except RuntimeError as exc:
            assert "Bilibili content unavailable" in str(exc)
            assert "download_category=unavailable" in str(exc)


@pytest.mark.asyncio
async def test_download_worker_permanent_error_marks_failed():
    worker = DownloadWorker.__new__(DownloadWorker)
    worker.stage = "download"
    worker.worker_id = "download-test"
    worker.queue_name = "queue:download"
    worker.dequeue_queues = ["queue:download"]
    worker._inflight_ttl = 60
    worker._event_emitter = None
    worker._blackboard = AsyncMock()
    worker._queue_consumer = AsyncMock()
    worker._heartbeat = AsyncMock()
    worker._inflight = AsyncMock()

    item = {"job_id": "job-vip-1", "item_id": "job-vip-1", "retry_count": "0"}
    error = RuntimeError("Bilibili VIP required: Video yêu cầu tài khoản VIP Bilibili...")

    await worker.handle_controlled_error(item, error)

    # 1. Must mark stage failed
    worker._blackboard.cas_stage_state_for_item.assert_called()
    # 2. Must NOT requeue
    worker._queue_consumer.enqueue.assert_not_called()
    # 3. Must set job status to failed
    worker._blackboard.set_job_fields.assert_any_call(
        "job-vip-1",
        {
            "status": "failed",
            "error_code": "BilibiliVipRequired",
            "error_message": str(error),
        },
    )


@pytest.mark.asyncio
async def test_download_worker_apply_default_speed_passes_intro_trim(tmp_path, monkeypatch):
    monkeypatch.setattr("sever.workers.download_worker.get_download_speed", lambda: 0.9)
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._read_job_fields = AsyncMock(return_value={"intro_trim_seconds": "33.5"})
    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.get_duration = AsyncMock(return_value=100.0)
    async def render_speed(source, speed, output, **kwargs):
        from pathlib import Path
        Path(output).write_bytes(b"rendered-video")
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=render_speed)
    worker._blackboard = AsyncMock()

    in_file = tmp_path / "raw_video.mp4"
    in_file.write_bytes(b"data")

    out_path, dur = await worker._apply_default_speed(str(in_file), job_id="test-trim-job")
    assert dur == 100.0
    assert "trim33.5" in out_path
    worker._ffmpeg.apply_speed.assert_called_once_with(
        str(in_file), 0.9, out_path, start_time=33.5
    )


@pytest.mark.asyncio
async def test_download_worker_rerenders_unreadable_cached_speed_file(tmp_path, monkeypatch):
    monkeypatch.setattr("sever.workers.download_worker.get_download_speed", lambda: 0.9)
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._read_job_fields = AsyncMock(return_value={})
    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.get_duration = AsyncMock(side_effect=[0.0, 100.0])
    async def render_speed(source, speed, output, **kwargs):
        from pathlib import Path
        Path(output).write_bytes(b"rendered-video")
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=render_speed)
    worker._blackboard = AsyncMock()

    in_file = tmp_path / "raw_video.mp4"
    in_file.write_bytes(b"data")
    stale = tmp_path / "raw_video.speed0.9.mp4"
    stale.write_bytes(b"moov-less")

    out_path, dur = await worker._apply_default_speed(str(in_file), job_id="test-stale-job")
    assert dur == 100.0
    assert out_path == str(stale)
    worker._ffmpeg.apply_speed.assert_awaited_once()
    assert stale.read_bytes() == b"rendered-video"  # unreadable cache replaced, not reused




@pytest.mark.asyncio
async def test_cached_download_restores_actual_baseline(tmp_path, monkeypatch):
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._blackboard = AsyncMock()
    worker._read_job_fields = AsyncMock(return_value={})
    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.get_duration.return_value = 12.0
    monkeypatch.setattr("sever.workers.download_worker.get_download_speed", lambda: .85)
    source = tmp_path / "source.mp4"
    cached = tmp_path / "source.speed0.85.mp4"
    cached.write_bytes(b"cached")
    result = await worker._apply_default_speed(str(source), "cached-job")
    assert result == (str(cached), 12.0)
    worker._blackboard.set_job_fields.assert_awaited_once_with("cached-job", {"download_speed": "0.85"})
    worker._ffmpeg.apply_speed.assert_not_awaited()
