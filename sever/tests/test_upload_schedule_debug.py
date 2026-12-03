"""Phân tích, debug và test độc lập luồng Upload Lên Lịch (Scheduled Upload)
Không tương tác với production (dùng tmp_path, _FakeRedis, Mock Uploader).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock

import pytest

from sever.services.publish_service import PublishService
from sever.services.upload_schedule import (
    default_upload_schedule,
    next_free_slot_after,
    next_slot_after,
    normalize_upload_schedule,
)
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue.worker import UploadQueueWorker


@pytest.fixture(autouse=True)
def isolate_upload_dependencies(monkeypatch):
    """Scheduling tests use local credentials and quota doubles only."""
    monkeypatch.setattr("sever.upload_queue.worker._youtube_token_ready", lambda _: True)
    monkeypatch.setattr("sever.upload_queue.quota_budget.can_upload", AsyncMock(return_value=(True, "ok")))
    monkeypatch.setattr("sever.upload_queue.quota_budget.reserve", AsyncMock(return_value=True))
    monkeypatch.setattr("sever.upload_queue.quota_budget.release", AsyncMock())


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
    now = datetime(2026, 9, 14, 11, 0, tzinfo=tz)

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


def test_next_free_slot_after_skips_taken_slots() -> None:
    """Retry defer phải né slot đã có người, kể cả khác định dạng ISO cùng thời điểm."""
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "timezone": "Asia/Ho_Chi_Minh",
    }
    after = datetime(2026, 9, 14, 8, 0, tzinfo=tz)  # thứ Hai
    slot_10 = datetime(2026, 9, 14, 10, 0, tzinfo=tz)
    slot_18 = datetime(2026, 9, 14, 18, 0, tzinfo=tz)

    assert next_free_slot_after(schedule, after, [slot_10.isoformat()]) == slot_18.isoformat()
    # Cùng thời điểm nhưng viết dạng UTC — vẫn phải né
    taken_utc = [datetime(2026, 9, 14, 3, 0, tzinfo=timezone.utc).isoformat()]
    assert next_free_slot_after(schedule, after, taken_utc) == slot_18.isoformat()
    # Không né gì — slot đầu tiên như next_slot_after
    assert next_free_slot_after(schedule, after, None) == slot_10.isoformat()
    # Cả ngày đầy — trả None khi giới hạn search_days=1
    both = [slot_10.isoformat(), slot_18.isoformat()]
    assert next_free_slot_after(schedule, after, both, search_days=1) is None


def test_scheduled_slots_counts_failed_entries(isolated_queue: Path) -> None:
    """Chia slot mới phải tính cả failed/ (trừ entry park tay)."""
    service = PublishService(upload_queue_base=str(isolated_queue))
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now = datetime(2026, 9, 14, 8, 0, tzinfo=tz)
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 10,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    slot_10 = datetime(2026, 9, 14, 10, 0, tzinfo=tz).isoformat()
    slot_18 = datetime(2026, 9, 14, 18, 0, tzinfo=tz).isoformat()

    pend = isolated_queue / "chan_x" / "pending" / "job-1"
    pend.mkdir(parents=True)
    (pend / "manifest.json").write_text(json.dumps({"scheduled_time": slot_10}))
    (pend / "video.mp4").write_bytes(b"x")
    fail = isolated_queue / "chan_x" / "failed" / "job-0"
    fail.mkdir(parents=True)
    (fail / "manifest.json").write_text(json.dumps({"scheduled_time": slot_18}))
    (fail / "video.mp4").write_bytes(b"x")

    # Cả 2 slot hôm nay đều có người (pending + failed) -> nhảy sang hôm sau
    assert service._next_scheduled_time("chan_x", schedule, now) == \
        datetime(2026, 9, 15, 10, 0, tzinfo=tz).isoformat()

    # Entry failed park tay thì slot của nó được coi là trống
    (fail / "manifest.json").write_text(json.dumps({"scheduled_time": slot_18, "retry_exhausted": "true"}))
    assert service._next_scheduled_time("chan_x", schedule, now) == slot_18


def test_recover_failed_entry_defers_to_free_slot(isolated_queue: Path, fake_redis: _FakeRedis) -> None:
    """Recover entry fail phải né slot pending cùng kênh đang giữ."""
    from sever.services.upload_schedule import next_slot_after as _nsa

    worker = UploadQueueWorker(redis=fake_redis, upload_queue_base=isolated_queue)
    now_utc = datetime.now(tz=timezone.utc)
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 10,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    first_free = _nsa(schedule, now_utc)
    assert first_free is not None

    sib = isolated_queue / "chan_r" / "pending" / "sib_final"
    sib.mkdir(parents=True)
    (sib / "manifest.json").write_text(json.dumps({"scheduled_time": first_free}))
    (sib / "video.mp4").write_bytes(b"x")

    failed_dir = isolated_queue / "chan_r" / "failed" / "job-9_final"
    failed_dir.mkdir(parents=True)
    (failed_dir / "video.mp4").write_bytes(b"x")
    manifest = {
        "job_id": "job-9",
        "channel_id": "chan_r",
        "platform": "youtube",
        "status": "failed",
        "scheduled_time": "2020-01-01T10:00:00+07:00",
        "upload_window": schedule,
        "upload_retry_count": "0",
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest))

    assert worker._recover_failed_entry(failed_dir, manifest) is True
    recovered = json.loads(
        (isolated_queue / "chan_r" / "pending" / "job-9_final" / "manifest.json").read_text()
    )
    assert recovered["scheduled_time"] != first_free
    assert datetime.fromisoformat(recovered["scheduled_time"]) > now_utc


@pytest.mark.asyncio
async def test_same_cycle_failed_siblings_get_distinct_slots(
    isolated_queue: Path, fake_redis: _FakeRedis
) -> None:
    """2 entry fail cùng kênh recover cùng cycle phải nhận 2 slot khác nhau."""
    async def fake_upload(manifest: dict) -> dict:
        return {"ok": False, "error": "boom"}

    worker = UploadQueueWorker(
        redis=fake_redis, upload_queue_base=isolated_queue, uploader=fake_upload
    )
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 10,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    for job in ("job-a", "job-b"):
        d = isolated_queue / "chan_s" / "failed" / f"{job}_final"
        d.mkdir(parents=True)
        (d / "video.mp4").write_bytes(b"x")
        (d / "manifest.json").write_text(json.dumps({
            "job_id": job,
            "channel_id": "chan_s",
            "platform": "youtube",
            "status": "failed",
            "scheduled_time": "2020-01-01T10:00:00+07:00",
            "upload_window": schedule,
            "upload_retry_count": "0",
        }))

    await worker.process_once()

    slots = set()
    for status in ("pending", "failed", "uploading"):
        for mf in (isolated_queue / "chan_s" / status).glob("*/manifest.json"):
            m = json.loads(mf.read_text())
            if m.get("scheduled_time"):
                slots.add(m["scheduled_time"])
    assert len(slots) == 2, f"sibling retries must hold distinct slots, got {slots}"


def test_realign_series_slots_sorts_by_instant_not_string(isolated_queue: Path) -> None:
    """Realign phải sort slot theo thời điểm, không theo chuỗi ISO.

    '17:00+00:00' < '23:00+07:00' dạng chuỗi nhưng thực tế muộn hơn
    (17:00Z > 16:00Z) — sort chuỗi xếp sai thứ tự tập.
    """
    service = PublishService(upload_queue_base=str(isolated_queue))
    pend = isolated_queue / "chan_m" / "pending" / "ep-1"
    pend.mkdir(parents=True)
    (pend / "manifest.json").write_text(json.dumps({
        "series_key": "s1", "episode_number": 1,
        "scheduled_time": "2026-09-15T18:00:00+00:00",  # = 18:00Z
    }))
    (pend / "video.mp4").write_bytes(b"x")

    result = service._realign_series_slots(
        "chan_m", "s1", "2026-09-15T23:00:00+07:00", 2  # = 16:00Z, sớm hơn ep1
    )
    # ep2 (16:00Z) phải nhận slot sớm, ep1 (18:00Z) bị đẩy sang slot muộn
    assert result == "2026-09-15T18:00:00+00:00"
    ep1 = json.loads((pend / "manifest.json").read_text())
    assert ep1["scheduled_time"] == "2026-09-15T23:00:00+07:00"


def test_scheduled_slots_prunes_past_slots(isolated_queue: Path) -> None:
    """Slot quá khứ không được chiếm chỗ — video mới vẫn lấy slot hôm nay."""
    service = PublishService(upload_queue_base=str(isolated_queue))
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now = datetime(2026, 9, 14, 8, 0, tzinfo=tz)
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 10,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    old = isolated_queue / "chan_p" / "failed" / "job-old"
    old.mkdir(parents=True)
    (old / "manifest.json").write_text(json.dumps({"scheduled_time": "2020-01-01T10:00:00+07:00"}))
    (old / "video.mp4").write_bytes(b"x")

    assert service._next_scheduled_time("chan_p", schedule, now) == \
        datetime(2026, 9, 14, 10, 0, tzinfo=tz).isoformat()


def test_recover_avoids_future_done_slot(isolated_queue: Path, fake_redis: _FakeRedis) -> None:
    """Retry phải né slot tương lai mà done/ đang giữ trên platform."""
    from sever.services.upload_schedule import next_slot_after as _nsa

    worker = UploadQueueWorker(redis=fake_redis, upload_queue_base=isolated_queue)
    now_utc = datetime.now(tz=timezone.utc)
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 10,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    held = _nsa(schedule, now_utc)
    assert held is not None
    done = isolated_queue / "chan_d" / "done" / "job-done_final"
    done.mkdir(parents=True)
    (done / "manifest.json").write_text(json.dumps({"scheduled_time": held}))
    (done / "video.mp4").write_bytes(b"x")

    failed_dir = isolated_queue / "chan_d" / "failed" / "job-9_final"
    failed_dir.mkdir(parents=True)
    (failed_dir / "video.mp4").write_bytes(b"x")
    manifest = {
        "job_id": "job-9", "channel_id": "chan_d", "platform": "youtube",
        "status": "failed", "scheduled_time": "2020-01-01T10:00:00+07:00",
        "upload_window": schedule, "upload_retry_count": "0",
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest))

    assert worker._recover_failed_entry(failed_dir, manifest) is True
    recovered = json.loads(
        (isolated_queue / "chan_d" / "pending" / "job-9_final" / "manifest.json").read_text()
    )
    assert recovered["scheduled_time"] != held
    assert datetime.fromisoformat(recovered["scheduled_time"]) > datetime.fromisoformat(held)


@pytest.mark.asyncio
async def test_series_block_warns_after_threshold(
    isolated_queue: Path, fake_redis: _FakeRedis, caplog: pytest.LogCaptureFixture
) -> None:
    """Tập bị chặn quá ngưỡng phải log warning 1 lần để operator thấy."""

    async def fake_upload(manifest: dict) -> dict:
        raise AssertionError("blocked entry must not upload")

    worker = UploadQueueWorker(
        redis=fake_redis, upload_queue_base=isolated_queue, uploader=fake_upload
    )
    ep1 = isolated_queue / "chan_b" / "failed" / "ep-1_final"
    ep1.mkdir(parents=True)
    # Auth-paused: Phase 1 leaves it in failed/ (waits for operator login),
    # so ep2 stays blocked by it — the exact production stall scenario.
    (ep1 / "manifest.json").write_text(json.dumps({
        "job_id": "ep-1", "channel_id": "chan_b", "series_key": "s1",
        "episode_number": 1, "status": "failed", "platform": "youtube",
        "last_error": "YouTube Studio is not available or account is not logged in",
    }))
    ep2 = isolated_queue / "chan_b" / "pending" / "ep-2_final"
    ep2.mkdir(parents=True)
    (ep2 / "manifest.json").write_text(json.dumps({
        "job_id": "ep-2", "channel_id": "chan_b", "series_key": "s1",
        "episode_number": 2, "status": "pending", "platform": "youtube",
    }))
    # Giả vờ đã kẹt 7h
    worker._series_block_first_seen[("chan_b", "s1", "2")] = \
        datetime.now(tz=timezone.utc) - timedelta(hours=7)

    import logging as _logging
    with caplog.at_level(_logging.WARNING, logger="sever.upload_queue.worker"):
        await worker.process_once()
    assert any("blocked by earlier episode for 6h" in r.message for r in caplog.records)

    # Chạy lại — không spam warning lần 2
    caplog.clear()
    with caplog.at_level(_logging.WARNING, logger="sever.upload_queue.worker"):
        await worker.process_once()
    assert not any("blocked by earlier episode for 6h" in r.message for r in caplog.records)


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


def test_recover_failed_entry_shifts_same_channel_pending(
    isolated_queue: Path, fake_redis: _FakeRedis
) -> None:
    """Retry fail phải lùi cả queue cùng kênh ra sau, giữ đủ slot khác nhau.

    Entry failed recover nhận slot trống đầu tiên; các pending cùng kênh có
    lịch cũ hơn hoặc bằng phải dãn ra sau theo chuỗi, không đè slot nhau.
    """
    worker = UploadQueueWorker(redis=fake_redis, upload_queue_base=isolated_queue)
    now_utc = datetime.now(tz=timezone.utc)
    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 10,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    first_free = next_free_slot_after(schedule, now_utc, None)
    assert first_free is not None
    first_dt = datetime.fromisoformat(first_free)

    sib = isolated_queue / "chan_shift" / "pending" / "sib_final"
    sib.mkdir(parents=True)
    (sib / "video.mp4").write_bytes(b"x")
    (sib / "manifest.json").write_text(json.dumps({
        "job_id": "sib",
        "channel_id": "chan_shift",
        "status": "pending",
        "scheduled_time": first_free,
        "upload_window": schedule,
    }))

    failed_dir = isolated_queue / "chan_shift" / "failed" / "job-9_final"
    failed_dir.mkdir(parents=True)
    (failed_dir / "video.mp4").write_bytes(b"x")
    manifest = {
        "job_id": "job-9",
        "channel_id": "chan_shift",
        "platform": "youtube",
        "status": "failed",
        "scheduled_time": "2020-01-01T10:00:00+07:00",
        "upload_window": schedule,
        "upload_retry_count": "0",
        "last_error": "worker popup stuck",
    }
    (failed_dir / "manifest.json").write_text(json.dumps(manifest))

    assert worker._recover_failed_entry(failed_dir, manifest) is True
    recovered = json.loads(
        (isolated_queue / "chan_shift" / "pending" / "job-9_final" / "manifest.json").read_text()
    )
    moved_sib = json.loads((sib / "manifest.json").read_text())
    assert datetime.fromisoformat(recovered["scheduled_time"]) > now_utc
    assert datetime.fromisoformat(moved_sib["scheduled_time"]) > first_dt
    assert moved_sib["scheduled_time"] != recovered["scheduled_time"]

