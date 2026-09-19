"""Phân tích, debug và test độc lập luồng Upload Lên Lịch (Scheduled Upload)
Không tương tác với production (dùng tmp_path, _FakeRedis, Mock Uploader).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sever.services.publish_service import PublishService
from sever.services.upload_schedule import (
    default_upload_schedule,
    next_slot_after,
    normalize_upload_schedule,
)
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue.worker import UploadQueueWorker


@pytest.fixture
def fake_redis() -> _FakeRedis:
    return _FakeRedis()


@pytest.fixture
def isolated_queue(tmp_path: Path) -> Path:
    queue_dir = tmp_path / "isolated_upload_queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    dummy_video = queue_dir / "dummy.mp4"
    dummy_video.write_bytes(b"dummy_video_bytes")
    return queue_dir


def test_schedule_slot_calculation_and_exhaustion(isolated_queue: Path) -> None:
    """Test tính toán slot lịch: tự động tìm slot trống, tránh trùng và nhảy ngày khi đầy quota."""
    service = PublishService(upload_queue_base=str(isolated_queue))
    tz = ZoneInfo("Asia/Ho_Chi_Minh")

    # Giả lập thời điểm hiện tại: 08:00 sáng thứ Hai (2026-09-14)
    now = datetime(2026, 9, 14, 8, 0, tzinfo=tz)
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    # Job 1: chưa có job nào -> nhận slot 10:00 cùng ngày
    slot_1 = service._next_scheduled_time("chan_test", schedule, now)
    assert slot_1 == datetime(2026, 9, 14, 10, 0, tzinfo=tz).isoformat()

    # Giả lập ghi manifest Job 1 vào pending
    service.write_manifest(
        job_id="job-1",
        video_path=str(isolated_queue / "dummy.mp4"),
        channel_id="chan_test",
        platform="youtube",
        title="Job 1",
        upload_window=schedule,
        scheduled_time=slot_1,
        now=now,
    )

    # Job 2: slot 10:00 đã có job 1 -> tự động nhảy sang slot 18:00 cùng ngày
    slot_2 = service._next_scheduled_time("chan_test", schedule, now)
    assert slot_2 == datetime(2026, 9, 14, 18, 0, tzinfo=tz).isoformat()

    service.write_manifest(
        job_id="job-2",
        video_path=str(isolated_queue / "dummy.mp4"),
        channel_id="chan_test",
        platform="youtube",
        title="Job 2",
        upload_window=schedule,
        scheduled_time=slot_2,
        now=now,
    )

    # Job 3: max_per_day = 2, ngày 2026-09-14 đã đầy -> tự động nhảy sang 10:00 ngày hôm sau (2026-09-15)
    slot_3 = service._next_scheduled_time("chan_test", schedule, now)
    assert slot_3 == datetime(2026, 9, 15, 10, 0, tzinfo=tz).isoformat()


def test_series_episode_strictly_increasing_slots(isolated_queue: Path) -> None:
    """Test series: tập sau bắt buộc phải có scheduled_time >= tập trước."""
    service = PublishService(upload_queue_base=str(isolated_queue))
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now = datetime(2026, 9, 14, 8, 0, tzinfo=tz)

    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    # Giả lập tập 1 đã lên lịch lúc 18:00 ngày 2026-09-14
    slot_ep1 = datetime(2026, 9, 14, 18, 0, tzinfo=tz).isoformat()
    service.write_manifest(
        job_id="ep-1",
        video_path=str(isolated_queue / "dummy.mp4"),
        channel_id="chan_series",
        platform="youtube",
        title="Ep 1",
        series_key="series_abc",
        episode_number=1,
        upload_window=schedule,
        scheduled_time=slot_ep1,
        now=now,
    )

    # Khi tạo tập 2: dù thời điểm tạo là 08:00 sáng, tập 2 không được rơi vào slot 10:00 sáng cùng ngày
    slot_ep2 = service._next_scheduled_time(
        "chan_series", schedule, now, series_key="series_abc", episode_number=2
    )
    # Phải rơi vào ngày hôm sau 10:00 (2026-09-15)
    assert slot_ep2 == datetime(2026, 9, 15, 10, 0, tzinfo=tz).isoformat()


@pytest.mark.asyncio
async def test_worker_is_due_logic(isolated_queue: Path, fake_redis: _FakeRedis) -> None:
    """Test kiểm tra _is_due của worker theo tiến độ slot giờ thực tế trong ngày."""
    worker = UploadQueueWorker(redis=fake_redis, upload_queue_base=isolated_queue)
    tz = ZoneInfo("Asia/Ho_Chi_Minh")

    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    manifest = {
        "channel_id": "chan_due",
        "scheduled_time": "2026-09-14T10:00:00+07:00",
        "upload_window": schedule,
        "upload_immediately": False,
    }

    # Case 1: 09:30 VN -> chưa tới 10:00 -> False
    now_0930 = datetime(2026, 9, 14, 9, 30, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=now_0930) is False

    # Case 2: 10:05 VN -> đã qua slot 10:00, hôm nay chưa upload cái nào -> True
    now_1005 = datetime(2026, 9, 14, 10, 5, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest, now_utc=now_1005) is True

    # Giả lập đã upload 1 video vào done/ lúc 10:10
    done_dir = isolated_queue / "chan_due" / "done" / "video_1"
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / "manifest.json").write_text(json.dumps({
        "channel_id": "chan_due",
        "uploaded_at": "2026-09-14T03:10:00+00:00",  # 10:10 VN
    }))

    # Case 3: 11:00 VN -> mới chỉ qua 1 slot (10:00), nhưng đã có 1 upload -> False (chờ slot 18:00)
    now_1100 = datetime(2026, 9, 14, 11, 0, tzinfo=tz).astimezone(timezone.utc)
    manifest_2 = dict(manifest, scheduled_time="2026-09-14T18:00:00+07:00")
    assert worker._is_due(manifest_2, now_utc=now_1100) is False

    # Case 4: 18:05 VN -> đã qua 2 slot (10:00 và 18:00), mới có 1 upload -> True
    now_1805 = datetime(2026, 9, 14, 18, 5, tzinfo=tz).astimezone(timezone.utc)
    assert worker._is_due(manifest_2, now_utc=now_1805) is True


@pytest.mark.asyncio
async def test_series_ordering_blocks_later_episodes(isolated_queue: Path, fake_redis: _FakeRedis) -> None:
    """Test chặn tập sau khi tập trước chưa hoàn tất upload."""
    worker = UploadQueueWorker(redis=fake_redis, upload_queue_base=isolated_queue)

    pending_ep1 = isolated_queue / "chan_1" / "pending" / "ep1"
    pending_ep1.mkdir(parents=True, exist_ok=True)
    manifest_ep1 = {
        "job_id": "job_ep1",
        "channel_id": "chan_1",
        "series_key": "series_xyz",
        "episode_number": 1,
        "status": "pending",
    }
    (pending_ep1 / "manifest.json").write_text(json.dumps(manifest_ep1))

    pending_ep2 = isolated_queue / "chan_1" / "pending" / "ep2"
    pending_ep2.mkdir(parents=True, exist_ok=True)
    manifest_ep2 = {
        "job_id": "job_ep2",
        "channel_id": "chan_1",
        "series_key": "series_xyz",
        "episode_number": 2,
        "status": "pending",
    }
    (pending_ep2 / "manifest.json").write_text(json.dumps(manifest_ep2))

    entry_dirs = [pending_ep1, pending_ep2]

    # Tập 2 bị chặn bởi tập 1 đang ở pending
    assert await worker._has_unready_earlier_manifest(manifest_ep2, entry_dirs) is True

    # Giả lập tập 1 chuyển sang done/
    done_ep1 = isolated_queue / "chan_1" / "done" / "ep1"
    done_ep1.parent.mkdir(parents=True, exist_ok=True)
    pending_ep1.rename(done_ep1)
    entry_dirs = [done_ep1, pending_ep2]

    # Tập 2 giờ đã được unblock!
    assert await worker._has_unready_earlier_manifest(manifest_ep2, entry_dirs) is False


def test_failed_scheduled_job_defers_to_next_slot(isolated_queue: Path, fake_redis: _FakeRedis) -> None:
    """Test phục hồi job lỗi: dời sang next_slot thay vì spam retry."""
    worker = UploadQueueWorker(redis=fake_redis, upload_queue_base=isolated_queue)
    tz = ZoneInfo("Asia/Ho_Chi_Minh")

    failed_dir = isolated_queue / "chan_retry" / "failed" / "job_err"
    failed_dir.mkdir(parents=True, exist_ok=True)
    video_file = failed_dir / "video.mp4"
    video_file.write_bytes(b"dummy_video")

    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    manifest = {
        "job_id": "job_err",
        "channel_id": "chan_retry",
        "status": "failed",
        "video_path": str(video_file),
        "scheduled_time": "2026-09-14T10:00:00+07:00",
        "upload_window": schedule,
        "upload_retry_count": "1",
        "upload_immediately": False,
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest))

    # Chạy recover
    res = worker._recover_failed_entry(failed_dir, manifest)
    assert res is True

    # Kiểm tra manifest sau khi chuyển về pending/
    pending_dir = isolated_queue / "chan_retry" / "pending" / "job_err"
    assert pending_dir.exists()
    recovered_manifest = json.loads((pending_dir / "manifest.json").read_text())

    assert recovered_manifest["status"] == "pending"
    assert recovered_manifest["upload_retry_count"] == "2"
    assert "scheduled_time" in recovered_manifest
    # scheduled_time phải được cập nhật sang một slot tương lai
    new_dt = datetime.fromisoformat(recovered_manifest["scheduled_time"])
    assert new_dt > datetime.now(tz=timezone.utc)


@pytest.mark.asyncio
async def test_process_once_lifecycle_with_mock_uploader(isolated_queue: Path, fake_redis: _FakeRedis) -> None:
    """End-to-end process_once: job chưa tới giờ không chạy, đúng giờ chạy mock uploader và chuyển done/."""
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    uploaded_manifests: list[dict] = []

    async def fake_uploader(manifest: dict) -> dict:
        uploaded_manifests.append(manifest)
        return {"ok": True, "status": "published", "video_id": "test1234"}

    worker = UploadQueueWorker(
        redis=fake_redis,
        upload_queue_base=isolated_queue,
        uploader=fake_uploader,
    )
    # Bypass browser profile reservation Redis check for unit test
    worker._reserve_browser_profile = lambda *a, **kw: True
    worker._close_browser_profile = lambda *a, **kw: None

    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    # Tạo job 1: hẹn giờ 10:00 VN
    pending_dir = isolated_queue / "chan_live" / "pending" / "job_1"
    pending_dir.mkdir(parents=True, exist_ok=True)
    video_file = pending_dir / "video.mp4"
    video_file.write_bytes(b"dummy_video_content")

    manifest = {
        "job_id": "job_1",
        "channel_id": "chan_live",
        "platform": "youtube",
        "title": "Video 1",
        "status": "pending",
        "video_path": str(video_file),
        "scheduled_time": "2026-09-14T10:00:00+07:00",
        "upload_window": schedule,
        "upload_immediately": False,
        "keep_job_output_artifacts": True,
    }
    (pending_dir / "manifest.json").write_text(json.dumps(manifest))

    # Đợt 1: Lúc 09:00 VN -> process_once() phải trả về 0, không gọi uploader
    # Giả lập thời gian bằng monkeypatch hoặc truyền now_utc
    worker._is_due = lambda m, now_utc=None: False
    processed = await worker.process_once()
    assert processed == 0
    assert len(uploaded_manifests) == 0
    assert pending_dir.exists()

    # Đợt 2: Lúc 10:05 VN -> tới giờ -> process_once() chạy, gọi fake_uploader, chuyển sang done/
    worker._is_due = lambda m, now_utc=None: True
    processed = await worker.process_once()
    assert processed == 1
    assert len(uploaded_manifests) == 1
    assert uploaded_manifests[0]["job_id"] == "job_1"

    # Thư mục pending/ không còn, thư mục done/ xuất hiện
    assert not pending_dir.exists()
    done_dir = isolated_queue / "chan_live" / "done" / "job_1"
    assert done_dir.exists()
    done_manifest = json.loads((done_dir / "manifest.json").read_text())
    assert done_manifest["status"] == "done"
    assert done_manifest["upload_result"]["video_id"] == "test1234"

