"""A1: login_required expires after 6h. A2: profile-busy retries back off 1-15 min."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sever.core.keys import browser_profile_key
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue.worker import UploadQueueWorker, _parse_datetime


def _worker(tmp_path: Path, redis: _FakeRedis, uploader=None) -> UploadQueueWorker:
    async def _noop(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": True}

    return UploadQueueWorker(
        redis=redis,
        upload_queue_base=tmp_path / "upload_queue",
        uploader=uploader or _noop,
    )


def _make_entry(base: Path, status: str, *, last_error: str = "", extra: dict | None = None) -> Path:
    entry_dir = base / "channel-1" / status / "job-1_final"
    entry_dir.mkdir(parents=True)
    (entry_dir / "video.mp4").write_bytes(b"video")
    manifest = {
        "job_id": "job-1",
        "channel_id": "channel-1",
        "platform": "tiktok",
        "profile_path": "data/browser_profiles/channel-1",
        "video_path": str(entry_dir / "video.mp4"),
        "last_error": last_error,
    }
    manifest.update(extra or {})
    (entry_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return entry_dir


def _read(entry_dir: Path) -> dict:
    return json.loads((entry_dir / "manifest.json").read_text(encoding="utf-8"))


# --- A1: login_required expiry -------------------------------------------------

@pytest.mark.asyncio
async def test_channel_login_ready_false_while_flag_is_fresh(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={
            "login_required": "1",
            "login_required_at": (datetime.now(tz=timezone.utc) - timedelta(hours=5)).isoformat(),
            "cookies_valid": "0",
        },
    )
    assert await _worker(tmp_path, redis)._channel_login_ready("channel-1") is False


@pytest.mark.asyncio
async def test_channel_login_ready_true_once_flag_is_older_than_six_hours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sever.upload_queue.worker.LOGIN_REQUIRED_TTL_SECONDS", 6 * 3600)
    redis = _FakeRedis()
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={
            "login_required": "1",
            "login_required_at": (datetime.now(tz=timezone.utc) - timedelta(hours=6, minutes=1)).isoformat(),
            "cookies_valid": "0",
        },
    )
    assert await _worker(tmp_path, redis)._channel_login_ready("channel-1") is True


@pytest.mark.asyncio
async def test_channel_login_ready_expires_at_exactly_six_hours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sever.upload_queue.worker.LOGIN_REQUIRED_TTL_SECONDS", 6 * 3600)
    redis = _FakeRedis()
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={
            "login_required": "1",
            "login_required_at": (datetime.now(tz=timezone.utc) - timedelta(hours=5, minutes=59)).isoformat(),
            "cookies_valid": "0",
        },
    )
    worker = _worker(tmp_path, redis)
    assert await worker._channel_login_ready("channel-1") is False
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={"login_required_at": (datetime.now(tz=timezone.utc) - timedelta(hours=6)).isoformat()},
    )
    assert await worker._channel_login_ready("channel-1") is True


@pytest.mark.asyncio
async def test_channel_login_ready_legacy_flag_is_grandfathered_not_unlocked(tmp_path: Path) -> None:
    """Flags written before this change carry no timestamp: start the 6h clock
    now (and stamp it) instead of unlocking every channel at once on deploy."""
    redis = _FakeRedis()
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={"login_required": "1", "cookies_valid": "0"},
    )
    assert await _worker(tmp_path, redis)._channel_login_ready("channel-1") is False
    state = await redis.hgetall(browser_profile_key("channel-1"))
    stamped = _parse_datetime(state[b"login_required_at"].decode())
    assert stamped is not None and datetime.now(tz=timezone.utc) - stamped < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_channel_login_ready_unparseable_timestamp_counts_as_legacy(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={"login_required": "1", "login_required_at": "not-a-date", "cookies_valid": "0"},
    )
    worker = _worker(tmp_path, redis)
    assert await worker._channel_login_ready("channel-1") is False
    state = await redis.hgetall(browser_profile_key("channel-1"))
    assert _parse_datetime(state[b"login_required_at"].decode()) is not None


@pytest.mark.asyncio
async def test_legacy_flag_holds_failed_auth_entry_and_is_stamped(tmp_path: Path) -> None:
    """Phase 1 end-to-end: a legacy flag must not unlock the entry on deploy."""
    redis = _FakeRedis()
    worker = _worker(tmp_path, redis)
    failed_dir = _make_entry(tmp_path / "upload_queue", "failed", last_error="account is not logged in")
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={"login_required": "1", "cookies_valid": "0"},
    )
    assert await worker.process_once() == 0
    assert failed_dir.exists()
    state = await redis.hgetall(browser_profile_key("channel-1"))
    assert _parse_datetime(state[b"login_required_at"].decode()) is not None


@pytest.mark.asyncio
async def test_failed_auth_entry_held_while_flag_fresh_recovered_once_expired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sever.upload_queue.worker.LOGIN_REQUIRED_TTL_SECONDS", 6 * 3600)
    redis = _FakeRedis()
    worker = _worker(tmp_path, redis)
    base = tmp_path / "upload_queue"
    failed_dir = _make_entry(base, "failed", last_error="account is not logged in")
    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={
            "login_required": "1",
            "login_required_at": (datetime.now(tz=timezone.utc) - timedelta(hours=1)).isoformat(),
            "cookies_valid": "0",
        },
    )

    assert await worker.process_once() == 0
    assert failed_dir.exists()

    await redis.hset(
        browser_profile_key("channel-1"),
        mapping={"login_required_at": (datetime.now(tz=timezone.utc) - timedelta(hours=7)).isoformat()},
    )
    assert await worker.process_once() == 1
    assert not failed_dir.exists()
    assert (base / "channel-1" / "pending" / "job-1_final" / "manifest.json").exists()

    # Recovery re-stamps the flag (fire-and-forget task), so the next auth
    # failure holds for another 6h instead of retry-storming.
    await asyncio.sleep(0.05)
    state = await redis.hgetall(browser_profile_key("channel-1"))
    restamped = _parse_datetime(state[b"login_required_at"].decode())
    assert restamped is not None
    assert datetime.now(tz=timezone.utc) - restamped < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_auth_failure_writes_login_required_at(tmp_path: Path) -> None:
    async def failing(manifest: dict[str, object]) -> dict[str, object]:
        return {"ok": False, "platform": "tiktok", "error": "account is not logged in"}

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _make_entry(base, "pending")
    await _worker(tmp_path, redis, failing).process_once()

    state = await redis.hgetall(browser_profile_key("channel-1"))
    assert state[b"login_required"] == b"1"
    assert _parse_datetime(state[b"login_required_at"].decode()) is not None


# --- A2: profile-busy backoff --------------------------------------------------

@pytest.mark.asyncio
async def test_profile_busy_at_reservation_sets_one_minute_backoff_and_skips_next_cycle(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.set(f"{browser_profile_key('fb-main')}:reserved_by", "other-job:abc123")
    base = tmp_path / "upload_queue"
    entry_dir = _make_entry(base, "pending", extra={"browser_profile_id": "fb-main"})
    uploads: list[dict] = []

    async def fake_upload(manifest: dict) -> dict:
        uploads.append(manifest)
        return {"ok": True}

    worker = _worker(tmp_path, redis, fake_upload)
    assert await worker.process_once() == 0
    assert uploads == []

    stored = _read(entry_dir)
    assert stored["last_error"] == "profile busy, waiting"
    assert stored["profile_busy_count"] == "1"
    delay = _parse_datetime(stored["next_attempt_at"]) - datetime.now(tz=timezone.utc)
    # 60s +- 10% jitter; never outside the 1-15 min envelope.
    assert timedelta(seconds=50) < delay <= timedelta(seconds=70)

    # Not due yet: no second attempt, entry stays pending.
    assert await worker.process_once() == 0
    assert uploads == []
    assert entry_dir.exists()


@pytest.mark.asyncio
async def test_profile_busy_backoff_doubles_and_caps_at_fifteen_minutes(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.set(f"{browser_profile_key('fb-main')}:reserved_by", "other-job:abc123")
    base = tmp_path / "upload_queue"
    entry_dir = _make_entry(
        base, "pending", extra={"browser_profile_id": "fb-main", "profile_busy_count": "1"}
    )
    worker = _worker(tmp_path, redis)
    await worker.process_once()
    stored = _read(entry_dir)
    delay = _parse_datetime(stored["next_attempt_at"]) - datetime.now(tz=timezone.utc)
    assert timedelta(seconds=105) < delay <= timedelta(seconds=135)
    assert stored["profile_busy_count"] == "2"

    stored["profile_busy_count"] = "20"
    stored.pop("next_attempt_at")
    (entry_dir / "manifest.json").write_text(json.dumps(stored), encoding="utf-8")
    await worker.process_once()
    stored = _read(entry_dir)
    delay = _parse_datetime(stored["next_attempt_at"]) - datetime.now(tz=timezone.utc)
    assert timedelta(minutes=13) < delay <= timedelta(minutes=15)


@pytest.mark.asyncio
async def test_backing_off_entry_does_not_block_later_episode_of_same_channel(tmp_path: Path) -> None:
    """Skip-only: the backoff gate must not freeze the whole channel, but the
    series order invariant still holds via _has_unready_earlier_manifest."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    first = _make_entry(
        base,
        "pending",
        extra={
            "browser_profile_id": "fb-main",
            "next_attempt_at": (datetime.now(tz=timezone.utc) + timedelta(minutes=4)).isoformat(),
            "series_key": "series-x",
            "episode_number": 1,
            "scheduled_time": (datetime.now(tz=timezone.utc) - timedelta(hours=2)).isoformat(),
        },
    )
    second_dir = base / "channel-1" / "pending" / "job-2_final"
    second_dir.mkdir(parents=True)
    (second_dir / "video.mp4").write_bytes(b"video")
    (second_dir / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-2",
                "channel_id": "channel-1",
                "platform": "tiktok",
                "profile_path": "data/browser_profiles/channel-1",
                "video_path": str(second_dir / "video.mp4"),
                "series_key": "series-x",
                "episode_number": 2,
                "scheduled_time": (datetime.now(tz=timezone.utc) - timedelta(hours=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    async def fake_upload(manifest: dict) -> dict:
        return {"ok": True}

    assert await _worker(tmp_path, redis, fake_upload).process_once() == 0
    assert first.exists() and second_dir.exists()


@pytest.mark.asyncio
async def test_entry_behind_a_backing_off_one_waits_to_keep_schedule_order(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    backing_off = _make_entry(
        base,
        "pending",
        extra={
            "next_attempt_at": (datetime.now(tz=timezone.utc) + timedelta(minutes=4)).isoformat(),
            "scheduled_time": (datetime.now(tz=timezone.utc) - timedelta(hours=2)).isoformat(),
        },
    )
    other_dir = base / "channel-1" / "pending" / "job-2_final"
    other_dir.mkdir(parents=True)
    (other_dir / "video.mp4").write_bytes(b"video")
    (other_dir / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-2",
                "channel_id": "channel-1",
                "platform": "tiktok",
                "profile_path": "data/browser_profiles/channel-1",
                "video_path": str(other_dir / "video.mp4"),
                "scheduled_time": (datetime.now(tz=timezone.utc) - timedelta(hours=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    uploads: list[dict] = []

    async def fake_upload(manifest: dict) -> dict:
        uploads.append(manifest)
        return {"ok": True}

    # Same channel, same (empty) series bucket: schedule order wins, so the
    # later entry waits with the earlier one instead of jumping the queue.
    assert await _worker(tmp_path, redis, fake_upload).process_once() == 0
    assert uploads == []
    assert backing_off.exists() and other_dir.exists()


@pytest.mark.asyncio
async def test_upload_immediately_does_not_bypass_profile_busy_backoff(tmp_path: Path) -> None:
    """A pending backoff still gates "Upload now": bypassing it every scan
    cycle is exactly the hot loop A2 exists to stop. The stamp is shortened
    instead (see test_upload_immediately_stamps_short_delay)."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _make_entry(
        base,
        "pending",
        extra={
            "upload_immediately": True,
            "next_attempt_at": (datetime.now(tz=timezone.utc) + timedelta(minutes=30)).isoformat(),
            "profile_busy_count": "3",
        },
    )
    uploads: list[dict] = []

    async def fake_upload(manifest: dict) -> dict:
        uploads.append(manifest)
        return {"ok": True}

    assert await _worker(tmp_path, redis, fake_upload).process_once() == 0
    assert uploads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("jitter", [0.9, 1.0, 1.1])
async def test_upload_immediately_stamps_short_delay(tmp_path: Path, monkeypatch, jitter: float) -> None:
    """Operator intent shortens the wait to one minute, not zero."""
    worker = _worker(tmp_path, _FakeRedis())
    monkeypatch.setattr("sever.upload_queue.worker.random.uniform", lambda *_: jitter)
    manifest = {"upload_immediately": True, "profile_busy_count": "6"}
    worker._mark_profile_busy_backoff(manifest)
    delay = _parse_datetime(manifest["next_attempt_at"]) - datetime.now(tz=timezone.utc)
    expected = int(60 * jitter)
    assert timedelta(seconds=expected - 1) < delay <= timedelta(seconds=expected)


def test_manual_retry_clears_profile_busy_backoff(tmp_path: Path) -> None:
    """API "Retry" only renames the entry; the backoff fields must be dropped."""
    from sever.api.services.upload_queue import move_upload_queue_entry

    base = tmp_path / "upload_queue"
    failed_dir = _make_entry(
        base,
        "failed",
        last_error="Browser profile busy (live browser on channel-1)",
        extra={
            "next_attempt_at": (datetime.now(tz=timezone.utc) + timedelta(minutes=30)).isoformat(),
            "profile_busy_count": "2",
        },
    )
    moved = move_upload_queue_entry("channel-1", "job-1", "pending", base_dir=base)
    assert moved["queue_status"] == "pending"
    pending_manifest = _read(base / "channel-1" / "pending" / failed_dir.name)
    assert "next_attempt_at" not in pending_manifest
    assert "profile_busy_count" not in pending_manifest


@pytest.mark.asyncio
async def test_profile_busy_backoff_cleared_once_the_profile_is_reserved(tmp_path: Path) -> None:
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _make_entry(
        base,
        "pending",
        last_error="profile busy, waiting",
        extra={
            "browser_profile_id": "fb-main",
            "profile_busy_count": "2",
            "next_attempt_at": (datetime.now(tz=timezone.utc) - timedelta(minutes=1)).isoformat(),
        },
    )
    uploads: list[dict] = []

    async def fake_upload(manifest: dict) -> dict:
        uploads.append(manifest)
        return {"ok": True}

    assert await _worker(tmp_path, redis, fake_upload).process_once() == 1
    assert len(uploads) == 1
    assert not entry_dir.exists()
    # The uploader must see a clean manifest: backoff fields gone, and the
    # busy wait must not have consumed an upload retry.
    assert "next_attempt_at" not in uploads[0]
    assert "profile_busy_count" not in uploads[0]
    assert uploads[0].get("upload_retry_count") is None


@pytest.mark.asyncio
async def test_upload_profile_busy_error_backs_off_and_is_not_retried_immediately(tmp_path: Path) -> None:
    async def busy(manifest: dict) -> dict:
        return {"ok": False, "platform": "tiktok", "error": "Browser profile busy (live browser on channel-1)"}

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _make_entry(base, "pending")
    worker = _worker(tmp_path, redis, busy)
    assert await worker.process_once() == 1

    failed_dir = base / "channel-1" / "failed" / "job-1_final"
    stored = _read(failed_dir)
    assert stored["profile_busy_count"] == "1"
    delay = _parse_datetime(stored["next_attempt_at"]) - datetime.now(tz=timezone.utc)
    assert timedelta(seconds=50) < delay <= timedelta(seconds=70)

    # Phase 1 must leave the failed entry alone until the backoff elapses.
    assert await worker.process_once() == 0
    assert failed_dir.exists()

    stored["next_attempt_at"] = (datetime.now(tz=timezone.utc) - timedelta(seconds=1)).isoformat()
    (failed_dir / "manifest.json").write_text(json.dumps(stored), encoding="utf-8")
    assert await worker.process_once() == 1
    assert not failed_dir.exists()


@pytest.mark.asyncio
async def test_other_upload_errors_still_recover_immediately(tmp_path: Path) -> None:
    async def flaky(manifest: dict) -> dict:
        return {"ok": False, "platform": "tiktok", "error": "network hiccup"}

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _make_entry(base, "pending")
    worker = _worker(tmp_path, redis, flaky)
    assert await worker.process_once() == 1
    failed_dir = base / "channel-1" / "failed" / "job-1_final"
    assert "next_attempt_at" not in _read(failed_dir)
    # Unchanged behaviour: the generic failure is requeued on the next cycle.
    assert await worker.process_once() == 1
    assert not failed_dir.exists()
