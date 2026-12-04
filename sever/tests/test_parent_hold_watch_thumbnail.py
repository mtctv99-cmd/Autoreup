from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from sever.core.keys import playlist_source_key, playlist_source_queue_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers import thumbnail_worker as tw
from sever.workers.watcher_worker import WatcherWorker


@pytest.mark.asyncio
@pytest.mark.parametrize("watcher_status", ["queued", "blocked"])
@pytest.mark.parametrize("late", [False, True])
async def test_watcher_preserves_held_queued_parent(monkeypatch, watcher_status, late):
    redis = _FakeRedis()
    worker = WatcherWorker(redis)
    monkeypatch.setattr(worker, "_known_upload_channel_ids", lambda: set())
    await redis.hset(playlist_source_key("s"), mapping={"id": "s", "target_channels": '["c"]'})
    await redis.hset("job:j", mapping={"status": "queued", "recovery_terminal": "false" if late else "true", "download_state": "done"})
    raw = json.dumps({"job_id": "j", "watcher_status": watcher_status, "status": "queued"})
    await redis.rpush(playlist_source_queue_key("s"), raw)
    async def languages(_):
        await redis.hset("job:j", mapping={"recovery_terminal": "true"})
        return ["vi"]
    if late:
        monkeypatch.setattr(worker, "_resolve_target_languages", languages)
    await worker._drip_feed_source("s")
    assert await redis.hgetall("job:j") == {b"status": b"queued", b"recovery_terminal": b"true", b"download_state": b"done"}
    assert await redis.lrange(playlist_source_queue_key("s"), 0, -1) == [raw.encode()]
    assert not await redis.lrange("queue:job_init", 0, -1)
    assert not await redis.smembers("jobs:active")


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_create_job_replay_cannot_reset_held_cached_parent(monkeypatch, late):
    from sever.config import runtime_settings
    redis = _FakeRedis()
    worker = WatcherWorker(redis)
    await redis.hset("job:j", mapping={"status": "queued", "recovery_terminal": "false" if late else "true", "metadata_state": "done"})
    async def profile(_):
        await redis.hset("job:j", mapping={"recovery_terminal": "true"})
        return {"video": {"width": 1280}}
    monkeypatch.setattr(runtime_settings, "get_render_config", profile)
    await worker._create_job_from_command({"job_id": "j", "render_profile_id": "p", "source_url": "https://example.invalid/video"})
    assert await redis.hgetall("job:j") == {b"status": b"queued", b"recovery_terminal": b"true", b"metadata_state": b"done"}
    assert not await redis.lrange("queue:job_init", 0, -1)


@pytest.mark.asyncio
async def test_create_job_without_hold_still_seeds_and_enqueues():
    redis = _FakeRedis()
    await WatcherWorker(redis)._create_job_from_command({"job_id": "new", "source_url": "https://example.invalid/video"})
    assert (await redis.hgetall("job:new"))[b"metadata_state"] == b"pending"
    assert len(await redis.lrange("queue:job_init", 0, -1)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_direct_thumbnail_held_parent_has_no_claim_provider_or_write(tmp_path, monkeypatch, cached):
    redis = _FakeRedis()
    if cached:
        (tmp_path / "ai_thumbnail.jpg").write_bytes(b"cached")
    await redis.hset("job:j", mapping={"recovery_terminal": "true", "output_dir": str(tmp_path)})
    before = await redis.hgetall("job:j")
    set_mock = AsyncMock(side_effect=AssertionError("held parent must not claim"))
    monkeypatch.setattr(redis, "set", set_mock)
    monkeypatch.setattr(tw, "_post_json_sync", lambda *a, **kw: pytest.fail("provider called"))
    with pytest.raises(tw.ThumbnailParentHeld):
        await tw.generate_ai_thumbnail_for_job(redis, "j")
    assert await redis.hgetall("job:j") == before
    set_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_thumbnail_hold_arrives_while_claiming_releases_only_owned_lock(tmp_path, monkeypatch):
    redis = _FakeRedis()
    await redis.hset("job:j", mapping={"output_dir": str(tmp_path)})
    original_set = redis.set
    async def claim(*args, **kwargs):
        acquired = await original_set(*args, **kwargs)
        await redis.hset("job:j", mapping={"recovery_terminal": "true"})
        return acquired
    monkeypatch.setattr(redis, "set", claim)
    monkeypatch.setattr(tw, "_post_json_sync", lambda *a, **kw: pytest.fail("provider called"))
    with pytest.raises(tw.ThumbnailParentHeld):
        await tw.generate_ai_thumbnail_for_job(redis, "j")
    assert not await redis.exists("lock:thumbnail:j")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("held_during", ["provider", "compose", "none"])
async def test_thumbnail_rechecks_provider_and_composition_before_commit(tmp_path, monkeypatch, held_during):
    redis = _FakeRedis()
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (20, 20)).save(cover)
    await redis.hset("job:j", mapping={"thumbnail_path": str(cover), "output_dir": str(tmp_path)})
    monkeypatch.setattr(tw.SettingsDB, "hydrated_shared_tier_configs", staticmethod(lambda: []))
    calls = []
    def provider(*args, **kwargs):
        calls.append(1)
        if held_during == "provider":
            redis._hashes["job:j"]["recovery_terminal"] = "true"
        return b'{"choices":[{"message":{"content":"cover description"}}]}'
    monkeypatch.setattr(tw, "_post_json_sync", provider)
    def compose(source, dest, **kwargs):
        dest.write_bytes(b"finished image")
        if held_during == "compose":
            redis._hashes["job:j"]["recovery_terminal"] = "true"
        return dest
    monkeypatch.setattr(tw, "compose_drama_thumbnail", compose)
    if held_during == "none":
        assert await tw.generate_ai_thumbnail_for_job(redis, "j") == str(tmp_path / "ai_thumbnail.jpg")
        assert (await redis.hgetall("job:j"))[b"ai_thumbnail_path"]
    else:
        with pytest.raises(tw.ThumbnailParentHeld):
            await tw.generate_ai_thumbnail_for_job(redis, "j")
        assert not (tmp_path / "ai_thumbnail.jpg").exists()
        assert b"ai_thumbnail_path" not in await redis.hgetall("job:j")
    assert calls
    assert not list(tmp_path.glob(".ai_thumbnail.*"))
    assert not await redis.exists("lock:thumbnail:j")


@pytest.mark.asyncio
async def test_thumbnail_held_event_acks_without_attempt_or_provider(monkeypatch):
    redis = _FakeRedis()
    await redis.hset("job:j", mapping={"recovery_terminal": "true", "status": "running"})
    worker = tw.ThumbnailWorker(redis)
    worker._running = True
    raw = json.dumps({"job_id": "j", "attempt": 1})
    monkeypatch.setattr(redis, "lmove", AsyncMock(return_value=raw), raising=False)
    lset = AsyncMock(side_effect=AssertionError("must not increment held attempt"))
    monkeypatch.setattr(redis, "lset", lset, raising=False)
    monkeypatch.setattr(worker, "_recover_expired", AsyncMock())
    async def renewal(_):
        await asyncio.sleep(3600)
    monkeypatch.setattr(worker, "_renew_lease", renewal)
    acks = []
    async def ack(processing, value, retry=None):
        acks.append((value, retry))
        worker._running = False
    monkeypatch.setattr(worker, "_ack", ack)
    generation = AsyncMock(side_effect=AssertionError("must not generate held event"))
    monkeypatch.setattr(tw, "generate_ai_thumbnail_for_job", generation)
    await worker.run()
    assert acks == [(raw, None)]
    generation.assert_not_awaited()
    lset.assert_not_awaited()

@pytest.mark.asyncio
async def test_thumbnail_hold_after_claim_preserves_replacement_lock(tmp_path, monkeypatch):
    redis = _FakeRedis()
    await redis.hset("job:j", mapping={"output_dir": str(tmp_path)})
    original_set = redis.set
    async def claim(key, token, **kwargs):
        acquired = await original_set(key, token, **kwargs)
        await redis.hset("job:j", mapping={"recovery_terminal": "true"})
        await original_set(key, "replacement", ex=300)
        return acquired
    monkeypatch.setattr(redis, "set", claim)
    with pytest.raises(tw.ThumbnailParentHeld):
        await tw.generate_ai_thumbnail_for_job(redis, "j")
    assert await redis.get("lock:thumbnail:j") == b"replacement"
    assert not list(tmp_path.iterdir())
