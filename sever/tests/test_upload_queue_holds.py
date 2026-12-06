"""Durable upload holds must fence discovery and the final claim boundary."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from sever.data import db
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue import quota_budget
from sever.upload_queue import worker as upload


@pytest.fixture
def settings(monkeypatch):
    values = {}
    monkeypatch.setattr(db.SettingsDB, "get_all", staticmethod(lambda: values))
    return values


@pytest.fixture
def worker(tmp_path, monkeypatch, settings):
    result = upload.UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=tmp_path / "queue")
    monkeypatch.setattr(result, "_cleanup_old_entries", AsyncMock())
    monkeypatch.setattr(result, "_check_disk_space", lambda: True)
    monkeypatch.setattr("sever.upload_queue.base_agent.BaseAgentUploader.cleanup_old_logs", lambda **kw: None)
    monkeypatch.setattr(upload, "_youtube_token_ready", lambda m: True)
    monkeypatch.setattr(result, "_youtube_channel_count", lambda: 1)
    monkeypatch.setattr(quota_budget, "can_upload", AsyncMock(return_value=(True, "")))
    return result


def entry(worker, job, channel="fb-page", platform="facebook", status="pending", **fields):
    path = worker._base / channel / status / (job + "_final")
    path.mkdir(parents=True)
    # A real window would cause auto-compaction to rewrite these expired slots.
    manifest = {
        "job_id": job, "channel_id": channel, "platform": platform,
        "video_path": str(path / "video.mp4"), "title": job,
        "scheduled_time": "2020-01-01T10:00:00+07:00",
        "upload_window": {"times": ["10:00"], "tz": "Asia/Ho_Chi_Minh"},
        **fields,
    }
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (path / "video.mp4").write_bytes(b"source")
    return path


def snapshot(worker):
    return {str(p.relative_to(worker._base)): p.read_bytes()
            for p in worker._base.rglob("*") if p.is_file()}


@pytest.mark.asyncio
async def test_platform_hold_preserves_fb_pending_failed_and_allows_youtube(worker, settings, monkeypatch):
    settings["upload_holds"] = {"platforms": ["facebook"], "channels": []}
    fb_pending = entry(worker, "fb-pending")
    fb_failed = entry(worker, "fb-failed", status="failed")
    yt_pending = entry(worker, "yt-pending", "yt-channel", "youtube", upload_immediately=True)
    before = snapshot(worker)
    claimed = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_process_entry", claimed)
    compacted = Mock()
    monkeypatch.setattr(upload, "compact_channel_pending", compacted)

    assert await worker.process_once() == 1
    claimed.assert_awaited_once_with(yt_pending)
    assert snapshot(worker) == before
    assert fb_pending.is_dir() and fb_failed.is_dir()
    assert all(call.args[1] != "fb-page" for call in compacted.call_args_list)


@pytest.mark.asyncio
async def test_channel_hold_is_exact_and_uses_directory_for_legacy_missing_id(worker, settings, monkeypatch):
    settings["upload_holds"] = {"channels": ["fb-page"]}
    held = entry(worker, "held", channel_id="")
    allowed = entry(worker, "allowed", "fb-page-2", upload_immediately=True)
    before = (held / "manifest.json").read_bytes()
    claimed = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_process_entry", claimed)
    assert await worker.process_once() == 1
    claimed.assert_awaited_once_with(allowed)
    assert (held / "manifest.json").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["no_auto_retry", "retry_exhausted"])
@pytest.mark.parametrize("value", [True, "true", "TRUE", "1", "yes"])
async def test_manual_pending_flags_fence_scan_and_direct_claim(worker, flag, value, monkeypatch):
    pending = entry(worker, "manual", browser_profile_id="parent", **{flag: value})
    before = snapshot(worker)
    reserve = AsyncMock(side_effect=AssertionError("held entry must not reserve"))
    state = AsyncMock(side_effect=AssertionError("held entry must not change job status"))
    monkeypatch.setattr(worker, "_reserve_browser_profile", reserve)
    monkeypatch.setattr(worker, "_set_job_upload_state", state)
    compacted = Mock(side_effect=AssertionError("held schedule must not compact"))
    monkeypatch.setattr(upload, "compact_channel_pending", compacted)
    assert await worker.process_once() == 0
    assert await worker._process_entry(pending) is False
    assert snapshot(worker) == before
    reserve.assert_not_awaited()
    state.assert_not_awaited()


@pytest.mark.asyncio
async def test_hold_activated_after_discovery_is_rechecked_before_any_claim_mutation(worker, settings, monkeypatch):
    pending = entry(worker, "late-hold", browser_profile_id="parent", upload_immediately=True)
    before = snapshot(worker)
    reads = iter([{}, {"upload_holds": {"platforms": ["facebook"]}}])
    monkeypatch.setattr(db.SettingsDB, "get_all", staticmethod(lambda: next(reads)))
    reserve = AsyncMock(side_effect=AssertionError("new hold must win before reservation"))
    monkeypatch.setattr(worker, "_reserve_browser_profile", reserve)
    monkeypatch.setattr(upload, "compact_channel_pending", lambda *a: None)
    assert await worker.process_once() == 0
    assert snapshot(worker) == before and pending.is_dir()
    reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_41_parked_outcomes_and_four_quota_backoffs_remain_unchanged(worker, settings, monkeypatch):
    settings["upload_holds"] = {"platforms": ["facebook"]}
    for i in range(41):
        entry(worker, f"parked-{i}", f"channel-{i}", "youtube", "failed",
              no_auto_retry="true", last_error="reconcile manually", upload_retry_count="2")
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    for i in range(4):
        entry(worker, f"quota-{i}", "yt-channel", "youtube", "failed",
              next_attempt_at=until, quota_hold_code="YOUTUBE_QUOTA_HOLD", upload_retry_count="1")
    entry(worker, "held-fb")
    before = snapshot(worker)
    claimed = AsyncMock(side_effect=AssertionError("nothing is eligible"))
    monkeypatch.setattr(worker, "_process_entry", claimed)
    assert await worker.process_once() == 0
    assert snapshot(worker) == before
    claimed.assert_not_awaited()


@pytest.mark.parametrize("value", [None, [], "facebook", {"platforms": "facebook"},
                                    {"platforms": ["facebok"]}, {"channels": [4]},
                                    {"channels": [""]}, {"platform": ["facebook"]}])
@pytest.mark.asyncio
async def test_malformed_hold_configuration_fails_closed_without_queue_changes(worker, settings, value):
    settings["upload_holds"] = value
    pending = entry(worker, "pending", browser_profile_id="parent")
    entry(worker, "failed", status="failed")
    before = snapshot(worker)
    assert await worker.process_once() == 0
    assert await worker._process_entry(pending) is False
    assert snapshot(worker) == before


@pytest.mark.asyncio
async def test_settings_read_failure_fails_closed_without_queue_changes(worker, monkeypatch):
    pending = entry(worker, "pending", browser_profile_id="parent")
    before = snapshot(worker)
    def unavailable():
        raise OSError("unavailable")
    monkeypatch.setattr(db.SettingsDB, "get_all", staticmethod(unavailable))
    assert await worker.process_once() == 0
    assert await worker._process_entry(pending) is False
    assert snapshot(worker) == before


def test_missing_hold_preserves_defaults_and_platform_case_is_normalized(settings):
    assert upload._load_upload_holds() == (set(), set())
    settings["upload_holds"] = {"platforms": [" Facebook "], "channels": ["channel-1"]}
    assert upload._load_upload_holds() == ({"facebook"}, {"channel-1"})


def test_hold_persists_across_fresh_settings_reads_and_corrupt_values_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "sever.db")
    monkeypatch.setattr(db, "_db_initialized", False)
    db.SettingsDB.set("upload_holds", {"platforms": ["facebook"], "channels": []})
    assert upload._load_upload_holds() == ({"facebook"}, set())
    # Every SettingsDB call opens a fresh connection; no process-local cache.
    assert upload._load_upload_holds() == ({"facebook"}, set())
    with db.get_db() as conn:
        conn.execute("UPDATE settings SET value = ? WHERE key = ?", ("{broken", "upload_holds"))
        conn.commit()
    assert upload._load_upload_holds() is None


def test_retry_schedule_shift_does_not_rewrite_held_manual_pending(worker, monkeypatch):
    pending = entry(worker, "manual", no_auto_retry="true")
    before = snapshot(worker)
    monkeypatch.setattr(upload, "next_free_slot_after", lambda *a: "2030-01-01T00:00:00Z")
    assert worker._shift_same_channel_pending("fb-page", anchor="2026-12-04T00:00:00Z") == 0
    assert snapshot(worker) == before and pending.is_dir()


@pytest.mark.parametrize("flag", [None, "no_auto_retry", "retry_exhausted"])
def test_direct_failed_recovery_rechecks_hold_before_move_or_retry_mutation(worker, settings, flag):
    failed = entry(worker, "failed", status="failed", upload_retry_count="2",
                   **({flag: "true"} if flag else {}))
    manifest = worker._read_manifest(failed)
    original_manifest = dict(manifest)
    if flag is None:
        # Models a hold enabled after this manifest was discovered.
        settings["upload_holds"] = {"platforms": ["facebook"]}
    before = snapshot(worker)
    taken_slots = {"2030-01-01T00:00:00Z"}
    assert worker._recover_failed_entry(failed, manifest, taken_slots) is False
    assert snapshot(worker) == before and failed.is_dir()
    assert manifest == original_manifest
    assert taken_slots == {"2030-01-01T00:00:00Z"}


@pytest.mark.asyncio
@pytest.mark.parametrize("acquired", [True, False])
@pytest.mark.parametrize("fence", ["platform", "no_auto_retry", "retry_exhausted"])
async def test_hold_arriving_during_profile_reservation_preserves_pending_and_releases_lock(
    worker, settings, monkeypatch, acquired, fence
):
    pending = entry(worker, "during-reserve", browser_profile_id="parent")
    before = snapshot(worker)
    reserve = worker._reserve_browser_profile
    reservation_key = f"{upload.browser_profile_key('parent')}:reserved_by"
    if not acquired:
        await worker._redis.set(reservation_key, "other-worker", nx=True)

    async def reserve_then_hold(profile_id, manifest):
        result = await reserve(profile_id, manifest)
        assert result is acquired
        if fence == "platform":
            settings["upload_holds"] = {"platforms": ["facebook"]}
        else:
            current = worker._read_manifest(pending)
            current[fence] = "true"
            (pending / "manifest.json").write_text(json.dumps(current), encoding="utf-8")
            # This operator change is the only permitted queue file mutation.
            before.update(snapshot(worker))
        return result

    monkeypatch.setattr(worker, "_reserve_browser_profile", reserve_then_hold)
    assert await worker._process_entry(pending) is False
    assert snapshot(worker) == before and pending.is_dir()
    assert "parent" not in worker._active_reservation_tokens
    assert await worker._redis.get(reservation_key) == (None if acquired else b"other-worker")
    assert not worker._redis._lists  # No browser-controller command was sent.


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", ["platform", "channel", "no_auto_retry", "retry_exhausted"])
async def test_held_stale_uploading_entry_is_not_parked_or_rewritten(worker, settings, fence):
    fields = {"uploading_started_at": "2020-01-01T00:00:00Z"}
    if fence in {"no_auto_retry", "retry_exhausted"}:
        fields[fence] = "true"
    else:
        settings["upload_holds"] = {
            "platforms": ["facebook"] if fence == "platform" else [],
            "channels": ["fb-page"] if fence == "channel" else [],
        }
    stale = entry(worker, "stale", status="uploading", **fields)
    before = snapshot(worker)
    assert await worker.process_once() == 0
    assert snapshot(worker) == before and stale.is_dir()


def test_is_short_film_or_playlist_manifest() -> None:
    assert upload._is_short_film_or_playlist_manifest({"content_type": "short_film"}) is True
    assert upload._is_short_film_or_playlist_manifest({"content_type": "playlist"}) is True
    assert upload._is_short_film_or_playlist_manifest({"series_key": "bili-series-2464183"}) is True
    assert upload._is_short_film_or_playlist_manifest({"series_key": "bili-video-BV17JsV6PEsW"}) is True
    assert upload._is_short_film_or_playlist_manifest({"content_type": "single", "series_key": ""}) is False
    assert upload._is_short_film_or_playlist_manifest({}) is False
