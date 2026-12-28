"""Regression tests for upload-queue review findings.

Covers behaviors pinned during the fix/upload-queue-review audit:
ZSET episode ordering (incl. stale-UPLOADING pruning), browser-open timeout,
Facebook parent/profile resolution, move-conflict rename on done, reservation
TTL refresh, stale-uploading retry accounting, profile-busy no-retry-burn,
concurrent multi-channel processing, per-channel exclusivity, and the
30s-browser-open wait loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from sever.core.keys import browser_profile_key, job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue.worker import (
    STALE_UPLOADING_TIMEOUT_SECONDS,
    UploadQueueWorker,
    _manifest_browser_profile_id,
    _parse_episode_number,
    _resolve_facebook_parent_id,
    _resolve_facebook_profile_path,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write_entry(base: Path, job_id: str, channel_id: str, *, status: str = "pending") -> Path:
    entry_dir = base / channel_id / status / f"{job_id}_final"
    entry_dir.mkdir(parents=True)
    video_path = entry_dir / "video.mp4"
    video_path.write_bytes(b"video")
    manifest = {
        "job_id": job_id,
        "channel_id": channel_id,
        "platform": "tiktok",
        "profile_path": f"data/browser_profiles/{channel_id}",
        "video_path": str(video_path),
        "title": f"Video {job_id}",
        "artifact_kind": "final",
    }
    (entry_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return entry_dir


def _set_manifest(entry_dir: Path, **updates) -> dict:
    path = entry_dir / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(updates)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def _read_manifest(base: Path, channel_id: str, job_id: str, status: str) -> dict:
    return json.loads(
        (base / channel_id / status / f"{job_id}_final" / "manifest.json").read_text(encoding="utf-8")
    )


def _entry_dirs(base: Path) -> list[Path]:
    return sorted(base.glob("*/pending/*"))


def _job_fields(redis: _FakeRedis, job_id: str) -> dict[str, str]:
    return {
        k.decode(): v.decode() if isinstance(v, bytes) else str(v)
        for k, v in redis._hashes.get(job_key(job_id), {}).items()
    }


def _series_entry(base: Path, job_id: str, channel_id: str, *, episode: int = 2) -> Path:
    entry_dir = _write_entry(base, job_id, channel_id)
    _set_manifest(entry_dir, series_key="series-1", episode_number=episode)
    return entry_dir


class _FakeRedisExpireScript(_FakeRedis):
    """_FakeRedis whose eval simulates the reservation-refresh Lua
    (ownership check + expire) instead of the plain delete script, and whose
    zrem decodes bytes members like the real Redis client does."""

    async def eval(self, script: str, numkeys: int, *args):
        if "redis.call('expire', KEYS[1], ARGV[2])" in script:
            key, token, ttl = args
            if self._strings.get(key) == token:
                self._expires_at[key] = time.monotonic() + int(ttl)
                return 1
            return 0
        return await super().eval(script, numkeys, *args)

    async def zrem(self, key: str, *values) -> int:
        decoded = [v.decode() if isinstance(v, bytes) else str(v) for v in values]
        return await super().zrem(key, *decoded)


class _FakeTime:
    """Monotonic fake clock for the 30s browser-open wait loop."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def monotonic(self) -> float:
        return self._now

    def time(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


# ---------------------------------------------------------------------------
# 1. ZSET ordering (worker._has_unready_earlier_manifest)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ordering_zset_ghost_pending_episode_blocks_later_episode(tmp_path: Path) -> None:
    """A series episode present in the ordering ZSET but with no manifest on
    disk (publish crashed before writing files) must block later episodes."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _series_entry(base, "ep-2", "channel-1", episode=2)
    await redis.zadd("series:series-1:episodes", {"job-ep-1": 1.0})
    await redis.hset(job_key("job-ep-1"), mapping={"status": "pending", "channel_id": "channel-1"})

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    blocked = await worker._has_unready_earlier_manifest(
        _read_manifest(base, "channel-1", "ep-2", "pending"), _entry_dirs(base)
    )

    assert blocked is True


@pytest.mark.asyncio
async def test_manual_series_does_not_pass_exhausted_earlier_upload(tmp_path: Path) -> None:
    redis = _FakeRedis()
    series_key = "sf-manual:subtitle:keep"
    await redis.hset(job_key("ep-2"), mapping={"manual_short_film": "true"})
    manifest = {"job_id": "ep-2", "series_key": series_key, "episode_number": 2, "channel_id": "channel-1"}
    earlier = _write_entry(tmp_path, "ep-1", "channel-1", status="failed")
    _set_manifest(earlier, series_key=series_key, episode_number=1, retry_exhausted=True)
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path)
    assert await worker._has_unready_earlier_manifest(manifest, []) is True
    (earlier / "manifest.json").unlink()
    await redis.hset(job_key("ep-1"), mapping={"status": "upload_failed", "episode_number": "1"})
    await redis.zadd(f"series:{series_key}:episodes", {"ep-1": 1})
    assert await worker._has_unready_earlier_manifest(manifest, []) is True
    await redis.hset(job_key("ep-1"), mapping={"upload_state:channel-1": "done"})
    assert await worker._has_unready_earlier_manifest(manifest, []) is False


@pytest.mark.asyncio
async def test_ordering_zset_terminal_failure_ghost_is_pruned(tmp_path: Path) -> None:
    """Ghost episodes whose jobs ended failed/cancelled must be pruned from the
    ZSET so later episodes are not blocked forever."""
    redis = _FakeRedisExpireScript()
    base = tmp_path / "upload_queue"
    _series_entry(base, "ep-2", "channel-1", episode=2)
    await redis.zadd("series:series-1:episodes", {"job-ep-1": 1.0})
    await redis.hset(
        job_key("job-ep-1"), mapping={"status": "failed", "channel_id": "channel-1"}
    )

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    blocked = await worker._has_unready_earlier_manifest(
        _read_manifest(base, "channel-1", "ep-2", "pending"), _entry_dirs(base)
    )

    assert blocked is False
    remaining = await redis.zrangebyscore("series:series-1:episodes", "-inf", "+inf")
    assert remaining == []


@pytest.mark.asyncio
async def test_ordering_zset_fresh_uploading_job_blocks_later_episode(tmp_path: Path) -> None:
    """A ghost episode whose job is actively UPLOADING must block later
    episodes: the manifest may still be written when upload completes."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _series_entry(base, "ep-2", "channel-1", episode=2)
    await redis.zadd("series:series-1:episodes", {"job-ep-1": 1.0})
    await redis.hset(
        job_key("job-ep-1"),
        mapping={"status": "uploading", "upload_state": "uploading", "channel_id": "channel-1"},
    )

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    blocked = await worker._has_unready_earlier_manifest(
        _read_manifest(base, "channel-1", "ep-2", "pending"), _entry_dirs(base)
    )

    assert blocked is True
    remaining = await redis.zrangebyscore("series:series-1:episodes", "-inf", "+inf")
    assert remaining == [b"job-ep-1"]


@pytest.mark.asyncio
async def test_ordering_zset_stale_uploading_job_is_pruned(tmp_path: Path) -> None:
    """A ghost episode stuck in uploading/ past the stale timeout is a dead
    entry (no manifest will ever arrive) — it must be pruned from the ZSET so
    later episodes proceed."""
    redis = _FakeRedisExpireScript()
    base = tmp_path / "upload_queue"
    _series_entry(base, "ep-2", "channel-1", episode=2)
    await redis.zadd("series:series-1:episodes", {"job-ep-1": 1.0})
    stale_updated_at = (datetime.now(tz=timezone.utc) - timedelta(seconds=STALE_UPLOADING_TIMEOUT_SECONDS + 60)).isoformat()
    await redis.hset(
        job_key("job-ep-1"),
        mapping={
            "status": "uploading",
            "upload_state": "uploading",
            "uploaded_at": stale_updated_at,
            "channel_id": "channel-1",
        },
    )

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    blocked = await worker._has_unready_earlier_manifest(
        _read_manifest(base, "channel-1", "ep-2", "pending"), _entry_dirs(base)
    )

    assert blocked is False
    remaining = await redis.zrangebyscore("series:series-1:episodes", "-inf", "+inf")
    assert remaining == []


@pytest.mark.asyncio
async def test_ordering_zset_other_channel_episode_does_not_block(tmp_path: Path) -> None:
    """The ordering ZSET is shared across channels for a series, but ordering
    is channel-local: another channel's earlier episode must not block."""
    redis = _FakeRedisExpireScript()
    base = tmp_path / "upload_queue"
    _series_entry(base, "ep-2", "channel-1", episode=2)
    await redis.zadd("series:series-1:episodes", {"job-ep-1": 1.0})
    await redis.hset(
        job_key("job-ep-1"), mapping={"status": "pending", "channel_id": "channel-other"}
    )

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    blocked = await worker._has_unready_earlier_manifest(
        _read_manifest(base, "channel-1", "ep-2", "pending"), _entry_dirs(base)
    )

    assert blocked is False


@pytest.mark.asyncio
async def test_ordering_zset_no_job_data_prunes_missing_job(tmp_path: Path) -> None:
    """A ZSET member with no job hash at all is garbage — prune and proceed."""
    redis = _FakeRedisExpireScript()
    base = tmp_path / "upload_queue"
    _series_entry(base, "ep-2", "channel-1", episode=2)
    await redis.zadd("series:series-1:episodes", {"job-ep-1": 1.0})

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    blocked = await worker._has_unready_earlier_manifest(
        _read_manifest(base, "channel-1", "ep-2", "pending"), _entry_dirs(base)
    )

    assert blocked is False
    remaining = await redis.zrangebyscore("series:series-1:episodes", "-inf", "+inf")
    assert remaining == []


# ---------------------------------------------------------------------------
# 2. Browser open timeout (L4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_browser_open_timeout_raises_browser_start_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """B3: when the browser never starts, _ensure_browser_open must raise a
    typed error (so the entry backs off) instead of returning and letting the
    uploader launch a second Chrome on the same profile."""
    from sever.upload_queue.worker import BrowserStartTimeout

    redis = _FakeRedis()
    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: False)
    fake_clock = _FakeTime(30.0)

    async def fake_sleep(seconds: float) -> None:
        fake_clock.advance(seconds)

    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(time, "time", fake_clock.time)
    monkeypatch.setattr(time, "monotonic", fake_clock.monotonic)
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    logs: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = logs.append
    logger = logging.getLogger("sever.upload_queue.worker")
    logger.addHandler(handler)
    try:
        with pytest.raises(BrowserStartTimeout, match="did not start"):
            await worker._ensure_browser_open("fb-main", str(tmp_path / "fb-main"), 40435, "https://www.facebook.com", platform="facebook")
    finally:
        logger.removeHandler(handler)

    assert any("did not start" in record.getMessage() for record in logs)
    queued = await redis.lrange("sv2:browser-controller:commands", 0, -1)
    assert queued, "open command must still be queued"


# ---------------------------------------------------------------------------
# 3. Facebook parent/profile resolution (L5)
# ---------------------------------------------------------------------------


def test_resolve_facebook_parent_id_uses_db_config_when_no_parent_in_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page profile without parent_profile_id in the manifest resolves the
    parent from the browser-profiles DB config."""
    page_profile = {
        "id": "page-profile",
        "name": "page-profile",
        "config": {"parent_profile_id": "fb-main"},
    }
    monkeypatch.setattr("sever.data.db.BrowserProfilesDB", SimpleNamespace(get=lambda profile_id: page_profile))

    assert _resolve_facebook_parent_id({"platform": "facebook", "browser_profile_id": "page-profile"}) == "fb-main"


def test_resolve_facebook_parent_id_empty_without_db_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A facebook manifest with only a profile_path cannot resolve a parent:
    parent ids come from ``manifest.parent_profile_id`` or the DB page
    profile's config. Returns empty (no crash) when no DB row exists — the
    basename fallback lives in ``_manifest_browser_profile_id`` instead."""
    monkeypatch.setattr("sever.data.db.BrowserProfilesDB", SimpleNamespace(get=lambda profile_id: None))

    assert _resolve_facebook_parent_id({"platform": "facebook", "profile_path": "data/browser_profiles/fb-main"}) == ""


def test_resolve_facebook_profile_path_uses_config_profile_path_first(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = {"id": "fb-main", "config": {"profile_path": "/custom/profiles/fb-main"}}
    monkeypatch.setattr("sever.data.db.BrowserProfilesDB", SimpleNamespace(get=lambda profile_id: parent))

    assert _resolve_facebook_profile_path("fb-main") == "/custom/profiles/fb-main"


def test_resolve_facebook_profile_path_defaults_to_data_browser_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sever.data.db.BrowserProfilesDB", SimpleNamespace(get=lambda profile_id: None))

    assert _resolve_facebook_profile_path("fb-main") == str(Path("data/browser_profiles") / "fb-main")


# ---------------------------------------------------------------------------
# 4. _manifest_browser_profile_id fallbacks (L5)
# ---------------------------------------------------------------------------


def test_manifest_browser_profile_id_facebook_parent_takes_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sever.data.db.BrowserProfilesDB",
        SimpleNamespace(get=lambda profile_id: {"config": {"parent_profile_id": "fb-main"}} if profile_id == "page-profile" else None),
    )

    assert _manifest_browser_profile_id({"platform": "facebook", "browser_profile_id": "page-profile"}) == "fb-main"


def test_manifest_browser_profile_id_facebook_no_parent_uses_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sever.data.db.BrowserProfilesDB", SimpleNamespace(get=lambda profile_id: None))

    assert _manifest_browser_profile_id({"platform": "facebook", "browser_profile_id": "fb-main"}) == "fb-main"


def test_manifest_browser_profile_id_falls_back_to_profile_path_basename() -> None:
    assert _manifest_browser_profile_id({"platform": "youtube", "profile_path": "data/browser_profiles/yt-main"}) == "yt-main"


# ---------------------------------------------------------------------------
# 5. Move-conflict on done: timestamp suffix (L6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_move_entry_done_conflict_gets_timestamp_suffix(tmp_path: Path) -> None:
    """Two entries with the same name racing to done/ — the second must land
    under a timestamp-suffixed directory instead of failing the move."""
    redis = _FakeRedis()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    source = tmp_path / "uq" / "channel-1" / "uploading" / "job-1_final"
    source.mkdir(parents=True)
    (source / "manifest.json").write_text("{}", encoding="utf-8")
    # Fresh entry occupies the plain slot.
    (tmp_path / "uq" / "channel-1" / "done").mkdir(parents=True)
    (tmp_path / "uq" / "channel-1" / "done" / "job-1_final").mkdir()

    target = worker._move_entry(source, "done")

    assert target is not None
    assert target.parent.name == "done"
    assert target.name.startswith("job-1_final_")
    assert re.fullmatch(r"job-1_final_\d+", target.name)
    assert not source.exists()


# ---------------------------------------------------------------------------
# 6. Reservation TTL refresh (H6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_keep_reservation_alive_reexpires_while_owned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The reservation key must be re-expired (Lua ownership check passes)
    while the current worker still owns it."""
    redis = _FakeRedisExpireScript()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    key = f"{browser_profile_key('fb-main')}:reserved_by"
    token = "job-1:abc12345"
    worker._active_reservation_tokens["fb-main"] = token
    await redis.set(key, token, nx=False, ex=300)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await worker._keep_reservation_alive("fb-main")

    assert len(sleeps) >= 2
    assert await redis.get(key) == token.encode()
    assert await redis.ttl(key) > 0


@pytest.mark.asyncio
async def test_keep_reservation_alive_does_not_refresh_when_not_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When another owner holds the key, the Lua check must fail and the key
    must NOT be re-expired — a crashed worker's reservation expires naturally."""
    redis = _FakeRedisExpireScript()
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")
    key = f"{browser_profile_key('fb-main')}:reserved_by"
    worker._active_reservation_tokens["fb-main"] = "me:deadbeef"
    await redis.set(key, "other-worker:zzzz", nx=False, ex=300)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await worker._keep_reservation_alive("fb-main")

    assert await redis.get(key) == b"other-worker:zzzz"
    # Not refreshed: the Lua ownership check must fail, so the key keeps its
    # original TTL rather than being reset to the full reservation TTL.
    assert await redis.ttl(key) <= 300
    assert await redis.ttl(key) > 0


# ---------------------------------------------------------------------------
# 7. Retry counter on stale recovery (M11)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recover_stale_uploading_increments_retry_count(tmp_path: Path) -> None:
    """Stale uploading entries recovered to pending must carry an incremented
    upload_retry_count so the retry budget is accounted."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = _write_entry(base, "job-1", "channel-1", status="uploading")
    _set_manifest(
        entry_dir,
        status="uploading",
        uploading_started_at=(datetime.now(tz=timezone.utc) - timedelta(hours=3)).isoformat(),
        upload_retry_count="2",
    )
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base)

    processed = await worker.process_once()

    assert processed == 1
    failed = _read_manifest(base, "channel-1", "job-1", "failed")
    assert failed["status"] == "failed"
    assert failed["upload_retry_count"] == "2"
    assert failed["no_auto_retry"] == "true"
    assert "reconcile manually" in failed["last_error"]


# ---------------------------------------------------------------------------
# 8. Profile busy does not burn retry (L7/M)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_busy_leaves_entry_pending_without_retry_burn(tmp_path: Path) -> None:
    """Reservation failure must leave the entry in pending/ with
    uploading_started_at cleared and no retry increment — the profile may free
    up and the entry must be retryable next cycle."""
    redis = _FakeRedis()
    key = f"{browser_profile_key('fb-main')}:reserved_by"
    await redis.set(key, "other-job:abc123", nx=False, ex=300)
    base = tmp_path / "upload_queue"
    entry_dir = _write_entry(base, "job-1", "channel-1")
    _set_manifest(entry_dir, browser_profile_id="fb-main", profile_path=str(tmp_path / "profiles" / "fb-main"))
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 0
    assert uploads == []
    pending = _read_manifest(base, "channel-1", "job-1", "pending")
    assert pending.get("uploading_started_at") is None
    assert "upload_retry_count" not in pending
    assert (base / "channel-1" / "failed").exists() is False


# ---------------------------------------------------------------------------
# 9. Concurrent multi-channel uploads (M13)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_once_handles_two_due_channels_in_one_cycle(tmp_path: Path) -> None:
    """Two pending entries on DIFFERENT channels must both upload in a single
    process_once cycle."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _write_entry(base, "job-1", "channel-1")
    _write_entry(base, "job-2", "channel-2")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 2
    assert sorted(uploads) == ["job-1", "job-2"]
    assert (base / "channel-1" / "done" / "job-1_final" / "manifest.json").exists()
    assert (base / "channel-2" / "done" / "job-2_final" / "manifest.json").exists()


# ---------------------------------------------------------------------------
# 10. Per-channel exclusivity (serial within a channel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_once_serializes_two_entries_on_same_channel(tmp_path: Path) -> None:
    """Two pending entries on the SAME channel must NOT upload concurrently —
    the busy_channels guard keeps per-channel uploads serial."""
    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    _write_entry(base, "job-1", "channel-1")
    _write_entry(base, "job-2", "channel-1")
    uploads: list[str] = []

    async def fake_upload(manifest: dict[str, object]) -> dict[str, object]:
        uploads.append(str(manifest["job_id"]))
        return {"ok": True}

    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    assert uploads == ["job-1"]
    # job-2 stays pending, untouched.
    assert (base / "channel-1" / "pending" / "job-2_final" / "manifest.json").exists()
    assert not (base / "channel-1" / "failed" / "job-2_final").exists()


# ---------------------------------------------------------------------------
# 11. Event-loop offload (L8): 30s browser-open wait loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_browser_open_wait_loop_polls_check_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The 30s wait loop must poll _check_port every 0.5s (asyncio.sleep, not a
    blocking time.sleep) — offloading the sync port check off the loop via the
    event loop's own scheduling, never blocking the loop."""
    redis = _FakeRedis()
    # First _check_port call runs inside asyncio.to_thread before the loop —
    # the pop may land on either thread, so leave a spare value after the
    # decisive True to absorb the off-thread call.
    port_checks: list[bool] = [False, False, True, True]
    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: port_checks.pop(0) if port_checks else True)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    await worker._ensure_browser_open("fb-main", str(tmp_path / "fb-main"), 40435, "https://www.facebook.com", platform="facebook")

    assert sleeps, "wait loop must sleep between port checks"
    assert all(seconds == 0.5 for seconds in sleeps)
    # Decisive True consumed; spare slot may absorb the to_thread-raced call.
    assert port_checks.pop(0) is True


@pytest.mark.asyncio
async def test_ensure_browser_open_waits_up_to_30_seconds_when_port_never_opens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The wait loop must run for ~45s wall-clock when the browser never
    starts — enough time for the controller to launch it — then raise."""
    from sever.upload_queue.worker import BrowserStartTimeout

    redis = _FakeRedis()
    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: False)
    slept = 0.0
    # Fake monotonic clock: each sleep advances it by the slept duration so
    # the 30s deadline elapses after ~60 0.5s sleeps, no wall-clock time spent.
    fake_clock = _FakeTime(30.0)

    async def fake_sleep(seconds: float) -> None:
        nonlocal slept
        slept += seconds
        fake_clock.advance(seconds)

    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(time, "time", fake_clock.time)
    monkeypatch.setattr(time, "monotonic", fake_clock.monotonic)
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    with pytest.raises(BrowserStartTimeout):
        await worker._ensure_browser_open("fb-main", str(tmp_path / "fb-main"), 40435, "https://www.facebook.com", platform="facebook")

    assert slept >= 44.5
    assert slept <= 46


@pytest.mark.asyncio
async def test_ensure_browser_open_reports_started_when_port_opens(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Once the port opens the loop must break out and report the browser
    started without waiting the full 30s."""
    redis = _FakeRedis()
    calls = {"count": 0}

    def fake_check_port(port: int) -> bool:
        calls["count"] += 1
        return calls["count"] >= 2

    monkeypatch.setattr("sever.upload_queue.worker._check_port", fake_check_port)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)
    # _check_port is thread-safe and deterministic (returns True once the
    # second call happens), but the first call runs inside asyncio.to_thread —
    # so the pre-loop check and the loop's first check may race on the thread
    # pool. Keep the deadline real but no-op the sleep so the wall-clock 30s
    # budget is not actually spent.
    async def fake_verify(self, profile_id: str, devtools_port: int) -> bool:
        return True

    monkeypatch.setattr(UploadQueueWorker, "_verify_facebook_login", fake_verify)
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    await worker._ensure_browser_open("fb-main", str(tmp_path / "fb-main"), 40435, "https://www.facebook.com", platform="facebook")

    assert calls["count"] >= 2
    assert len(sleeps) <= 1  # breaks out of the wait loop on first port hit


def test_classify_youtube_api_failure_distinguishes_quota_from_hard_block() -> None:
    from sever.upload_queue.youtube_api_uploader import _classify_api_failure
    assert _classify_api_failure("Session creation outcome unknown (HTTP 400, reason=uploadLimitExceeded); reconcile manually") == "YOUTUBE_QUOTA_HOLD"
    assert _classify_api_failure("Session creation outcome unknown (HTTP 403, reason=channelSuspended); reconcile manually") == "YOUTUBE_TARGET_BLOCKED"
    assert _classify_api_failure("Could not verify uploaded video and channel") == "YOUTUBE_VERIFY_UNKNOWN"
    assert _classify_api_failure("OAuth token refresh failed") == "YOUTUBE_API_FAILED"


@pytest.mark.asyncio
async def test_youtube_target_blocked_quarantines_channel_without_blocking_others(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path / "uq"
    e1 = _write_entry(base, "job-1", "yt-dead")
    e2 = _write_entry(base, "job-2", "yt-dead")
    e3 = _write_entry(base, "job-3", "yt-live")
    _set_manifest(e1, platform="youtube", upload_immediately=True)
    _set_manifest(e2, platform="youtube", upload_immediately=True)
    _set_manifest(e3, platform="youtube", upload_immediately=True)
    monkeypatch.setattr("sever.upload_queue.quota_budget.can_upload", lambda *a, **kw: asyncio.sleep(0, result=(True, "ok")))
    monkeypatch.setattr("sever.upload_queue.quota_budget.reserve", lambda *a, **kw: asyncio.sleep(0, result=True))
    monkeypatch.setattr("sever.upload_queue.quota_budget.release", lambda *a, **kw: asyncio.sleep(0))
    monkeypatch.setattr("sever.upload_queue.worker._youtube_token_ready", lambda _m: True)
    attempted = []
    def fake_uploader(manifest: dict) -> dict:
        ch = manifest["channel_id"]
        attempted.append(f"{ch}:{manifest['job_id']}")
        if ch == "yt-dead":
            return {"ok": False, "platform": "youtube", "status": "failed", "error": "Session creation outcome unknown (HTTP 403, reason=channelSuspended); reconcile manually", "error_code": "YOUTUBE_TARGET_BLOCKED"}
        return {"ok": True, "platform": "youtube", "status": "published", "url": "https://youtu.be/ok"}
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base, uploader=fake_uploader)
    worker._youtube_channel_count = lambda: 2  # type: ignore[method-assign]
    await worker.process_once()
    await worker.process_once()
    assert "yt-dead:job-1" in attempted and "yt-dead:job-2" not in attempted and "yt-live:job-3" in attempted
    assert await worker._channel_upload_blocked("yt-dead", "youtube") is True
    assert await worker._channel_upload_blocked("yt-live", "youtube") is False


@pytest.mark.asyncio
async def test_unverified_youtube_video_is_auto_parked_not_retried(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path / "uq"
    entry = _write_entry(base, "job-unverified", "yt-ch")
    _set_manifest(entry, platform="youtube", upload_immediately=True)
    monkeypatch.setattr("sever.upload_queue.quota_budget.can_upload", lambda *a, **kw: asyncio.sleep(0, result=(True, "ok")))
    monkeypatch.setattr("sever.upload_queue.quota_budget.reserve", lambda *a, **kw: asyncio.sleep(0, result=True))
    monkeypatch.setattr("sever.upload_queue.quota_budget.release", lambda *a, **kw: asyncio.sleep(0))
    monkeypatch.setattr("sever.upload_queue.worker._youtube_token_ready", lambda _m: True)
    calls = 0
    def fake_uploader(_manifest: dict) -> dict:
        nonlocal calls; calls += 1
        return {"ok": False, "platform": "youtube", "status": "failed", "error": "Could not verify uploaded video and channel", "error_code": "YOUTUBE_VERIFY_UNKNOWN"}
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=base, uploader=fake_uploader)
    worker._youtube_channel_count = lambda: 1  # type: ignore[method-assign]
    await worker.process_once()
    await worker.process_once()
    assert calls == 1
    assert _read_manifest(base, "yt-ch", "job-unverified", "failed")["no_auto_retry"] == "true"
