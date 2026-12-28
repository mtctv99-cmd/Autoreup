from __future__ import annotations
import json
from unittest.mock import AsyncMock
import pytest
from sever.tests.test_blackboard import _FakeRedis
from sever.services.watcher_job_queue import enqueue_job_init_once
from sever.workers.watcher_worker import WatcherWorker

@pytest.fixture
def worker(monkeypatch):
    from sever.services import subtitle_policy
    async def lookup(channel):
        return {"platform": "youtube" if channel == "yt" else "facebook"}
    monkeypatch.setattr(subtitle_policy, "get_upload_target", lookup)
    w = WatcherWorker(_FakeRedis())
    monkeypatch.setattr(w, "_resolve_target_languages", AsyncMock(return_value=["vi"]))
    return w

@pytest.mark.asyncio
async def test_prebuilt_split_preserves_metadata_and_is_idempotent(worker):
    fields = {"source_url":"https://example.com/episode", "source_id":"series", "series_key":"series", "target_channels":json.dumps(["yt","fb"]), "status":"pending"}
    ids = await worker._create_policy_jobs(fields, "primary")
    assert len(ids) == 2 and ids[0] == "primary"
    assert await worker._create_policy_jobs(fields, "different") == ids
    assert len(await worker._redis.lrange("queue:job_init",0,-1)) == 2
    for jid, policy, channel in zip(ids,["boxblur","keep"],["yt","fb"]):
        job = await worker._blackboard.get_job_fields(jid)
        assert job["subtitle_policy"] == policy
        assert json.loads(job["target_channels"]) == [channel]
        assert job["source_id"] == "series"
        assert job["series_key"] == "series:subtitle:"+policy


@pytest.mark.asyncio
async def test_enqueue_wrongtype_failure_does_not_leave_success_marker(worker):
    redis = worker._redis
    await redis.hset("job:enqueue-retry", mapping={"job_id": "enqueue-retry"})
    redis._strings["queue:job_init"] = "wrong type"

    with pytest.raises(TypeError, match="WRONGTYPE"):
        await enqueue_job_init_once(redis, "enqueue-retry")
    fields = await worker._blackboard.get_job_fields("enqueue-retry")
    assert "watcher_job_init_enqueued" not in fields
    assert await redis.lrange("queue:job_init", 0, -1) == []

    await redis.delete("queue:job_init")
    assert await enqueue_job_init_once(redis, "enqueue-retry") == 1
    queued = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert [row["job_id"] for row in queued] == ["enqueue-retry"]


@pytest.mark.asyncio
async def test_prebuilt_retry_after_accepted_enqueue_and_consumer_pop_is_idempotent(worker):
    redis = worker._redis
    original_eval = redis.eval
    lose_first_reply = True

    async def accept_then_raise(script, numkeys, *args):
        nonlocal lose_first_reply
        result = await original_eval(script, numkeys, *args)
        if "WATCHER_JOB_INIT_ENQUEUE_ONCE_V1" in script and lose_first_reply:
            lose_first_reply = False
            raise TimeoutError("simulated lost Redis response after acceptance")
        return result

    redis.eval = accept_then_raise
    fields = {"source_url": "https://example.com/timeout", "source_id": "series",
              "target_channels": json.dumps(["yt", "fb"]), "status": "pending"}
    with pytest.raises(TimeoutError):
        await worker._create_policy_jobs(fields, "timeout-primary")

    accepted = json.loads((await redis.lpop("queue:job_init")).decode())
    assert accepted["job_id"] == "timeout-primary"
    persisted_ids = json.loads((await worker._blackboard.get_job_fields("timeout-primary"))["policy_job_ids"])
    assert len(persisted_ids) == 2
    # Simulate expiry of the short-lived active-source aliases. The permanent
    # lane reservation must still recover IDs even for a new delivery ID.
    import hashlib
    base = "job:active_source:" + hashlib.sha256(fields["source_url"].encode()).hexdigest()[:16]
    for key in list(redis._strings):
        if key.startswith(base + ":"):
            redis._strings.pop(key, None)
            redis._expires_at.pop(key, None)

    assert await worker._create_policy_jobs(fields, "new-delivery-id") == persisted_ids
    assert await worker._create_policy_jobs(fields, "another-primary") == persisted_ids
    remaining = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert [row["job_id"] for row in remaining] == [persisted_ids[1]]
    assert len(await redis.lrange("queue:job_init", 0, -1)) == 1


@pytest.mark.asyncio
async def test_concurrent_prebuilt_deliveries_share_reserved_policy_ids(worker):
    import asyncio
    fields = {"source_url": "https://example.com/concurrent", "source_id": "series",
              "target_channels": json.dumps(["yt", "fb"]), "status": "pending"}
    first, second = await asyncio.gather(
        worker._create_policy_jobs(fields, "concurrent-a"),
        worker._create_policy_jobs(fields, "concurrent-b"),
    )
    assert first == second
    assert len(await worker._redis.lrange("queue:job_init", 0, -1)) == 2


@pytest.mark.asyncio
async def test_ttl_lane_reservations_allow_fresh_ids_after_expiry(worker):
    import hashlib
    from sever.services.watcher_job_queue import reserve_policy_lane_ids

    identity = "https://example.com/manual-ttl"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    reservations = [f"manual:lane:{digest}:boxblur"]
    aliases = [f"job:active_source:{digest}:boxblur"]
    first = await reserve_policy_lane_ids(
        worker._redis, reservations, aliases, ["first-id"], ["[\"yt\"]"],
        reservation_ttl_seconds=86400,
    )
    duplicate = await reserve_policy_lane_ids(
        worker._redis, reservations, aliases, ["duplicate-id"], ["[\"yt\"]"],
        reservation_ttl_seconds=86400,
    )
    assert first == duplicate == ["first-id"]

    import time
    for key in (*reservations, f"{reservations[0]}:targets", *aliases):
        worker._redis._expires_at[key] = time.monotonic() - 1
    refreshed = await reserve_policy_lane_ids(
        worker._redis, reservations, aliases, ["fresh-id"], ["[\"fb\"]"],
        reservation_ttl_seconds=86400,
    )
    assert refreshed == ["fresh-id"]


@pytest.mark.asyncio
async def test_concurrent_prebuilt_destination_change_conflicts_before_overwrite(worker):
    import asyncio
    url = "https://example.com/concurrent-destinations"
    first_fields = {"source_url": url, "source_id": "series",
                    "target_channels": json.dumps(["yt", "fb"]), "status": "pending"}
    second_fields = {**first_fields, "target_channels": json.dumps(["yt", "fb-other"])}
    results = await asyncio.gather(
        worker._create_policy_jobs(first_fields, "destination-a"),
        worker._create_policy_jobs(second_fields, "destination-b"),
        return_exceptions=True,
    )
    created = [value for value in results if isinstance(value, list)]
    conflicts = [value for value in results if isinstance(value, ValueError)]
    assert len(created) == 1 and len(conflicts) == 1
    jobs = [await worker._blackboard.get_job_fields(jid) for jid in created[0]]
    assert len(jobs) == 2
    keep = next(job for job in jobs if job["subtitle_policy"] == "keep")
    assert json.loads(keep["target_channels"]) in (["fb"], ["fb-other"])
    assert len(await worker._redis.lrange("queue:job_init", 0, -1)) == 2


@pytest.mark.asyncio
async def test_prebuilt_retry_fills_missing_second_lane_without_duplicate_first(worker):
    redis = worker._redis
    original_eval = redis.eval
    enqueue_attempts = 0

    async def fail_before_second_acceptance(script, numkeys, *args):
        nonlocal enqueue_attempts
        if "WATCHER_JOB_INIT_ENQUEUE_ONCE_V1" in script:
            enqueue_attempts += 1
            if enqueue_attempts == 2:
                raise TimeoutError("simulated failure before second lane acceptance")
        return await original_eval(script, numkeys, *args)

    redis.eval = fail_before_second_acceptance
    fields = {"source_url": "https://example.com/second-lane", "source_id": "series",
              "target_channels": json.dumps(["yt", "fb"]), "status": "pending"}
    with pytest.raises(TimeoutError):
        await worker._create_policy_jobs(fields, "second-lane-primary")
    first_queue = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert len(first_queue) == 1
    ids = json.loads((await worker._blackboard.get_job_fields("second-lane-primary"))["policy_job_ids"])
    assert first_queue[0]["job_id"] == ids[0]

    assert await worker._create_policy_jobs(fields, "second-lane-primary") == ids
    final_queue = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert [row["job_id"] for row in final_queue] == ids

@pytest.mark.asyncio
async def test_uploaded_primary_missing_or_failed_secondary_never_completes(worker):
    await worker._redis.hset("job:a",mapping={"status":"uploaded"})
    item = {"job_id":"a","job_ids":["a","b"]}
    assert await worker._refresh_policy_item(item)
    assert item["watcher_status"] == "blocked"
    await worker._redis.hset("job:b",mapping={"status":"failed"})
    await worker._refresh_policy_item(item)
    assert item["watcher_status"] == "blocked"
    await worker._redis.hset("job:b",mapping={"status":"uploading"})
    await worker._refresh_policy_item(item)
    assert item["watcher_status"] == "running"
    await worker._redis.hset("job:b",mapping={"status":"uploaded"})
    await worker._refresh_policy_item(item)
    assert item["watcher_status"] == "completed"
    assert await worker._redis.lrange("queue:job_init",0,-1) == []

@pytest.mark.asyncio
async def test_uploaded_primary_upload_failed_secondary_stays_blocked(worker):
    await worker._redis.hset("job:primary", mapping={"status": "uploaded"})
    await worker._redis.hset("job:secondary", mapping={"status": "upload_failed"})
    item = {"job_id": "primary", "job_ids": ["primary", "secondary"]}

    assert await worker._refresh_policy_item(item)
    assert item["watcher_status"] == "blocked"
    assert "retry" in item["block_reason"]
    assert await worker._redis.lrange("queue:job_init", 0, -1) == []

@pytest.mark.asyncio
async def test_command_creation_splits_and_retains_primary(worker):
    await worker._create_job_from_command({"job_id":"command","source_url":"https://example.com/cmd","target_channels":["yt","fb"],"source_id":"source"})
    rows = [json.loads(x) for x in await worker._redis.lrange("queue:job_init",0,-1)]
    assert len(rows) == 2
    jobs = [await worker._blackboard.get_job_fields(x["job_id"]) for x in rows]
    assert {j["subtitle_policy"] for j in jobs} == {"keep","boxblur"}
    assert any(j["job_id"] == "command" for j in jobs)

@pytest.mark.asyncio
async def test_legacy_active_source_overlap_is_rejected(worker):
    import hashlib
    url="https://example.com/old"
    await worker._redis.set("job:active_source:"+hashlib.sha256(url.encode()).hexdigest()[:16],"legacy")
    await worker._redis.hset("job:legacy",mapping={"status":"running","target_channels":json.dumps(["yt","fb"])})
    worker._blackboard.job_is_active = AsyncMock(return_value=True)
    with pytest.raises(ValueError,match="legacy"):
        await worker._create_policy_jobs({"source_url":url,"target_channels":json.dumps(["yt","fb"])})
    assert await worker._redis.lrange("queue:job_init",0,-1) == []


@pytest.mark.asyncio
async def test_regular_drip_tracks_both_jobs(worker, monkeypatch):
    from sever.core.keys import playlist_source_key, playlist_source_queue_key
    monkeypatch.setattr(worker, "_known_upload_channel_ids", lambda: set())
    await worker._redis.hset(playlist_source_key("s"), mapping={"id":"s","target_channels":json.dumps(["yt","fb"])})
    await worker._redis.rpush(playlist_source_queue_key("s"), json.dumps({"url":"https://example.com/drip","bvid":"BV","identity":"BV"}))
    await worker._drip_feed_source("s")
    item=json.loads((await worker._redis.lrange(playlist_source_queue_key("s"),0,-1))[0])
    assert len(item["job_ids"]) == 2
    await worker._drip_feed_source("s")
    assert len(await worker._redis.lrange("queue:job_init",0,-1)) == 2

@pytest.mark.asyncio
async def test_shortfilm_drip_tracks_both_policy_series(worker, monkeypatch):
    monkeypatch.setattr(worker,"_short_film_source",AsyncMock(return_value={"id":"s","target_channels":json.dumps(["yt","fb"])}))
    monkeypatch.setattr(worker,"_update_short_film_status",AsyncMock())
    await worker._redis.rpush(worker._short_film_queue_key("s"),json.dumps({"url":"https://example.com/film","bvid":"BV","identity":"BV","episode":1}))
    await worker._drip_short_film_source("s")
    item=json.loads((await worker._redis.lrange(worker._short_film_queue_key("s"),0,-1))[0])
    assert len(item["job_ids"]) == 2
    jobs=[await worker._blackboard.get_job_fields(jid) for jid in item["job_ids"]]
    assert {j["series_key"] for j in jobs} == {"s:subtitle:boxblur","s:subtitle:keep"}
    await worker._drip_short_film_source("s")
    assert len(await worker._redis.lrange("queue:job_init",0,-1)) == 2


@pytest.mark.asyncio
async def test_legacy_queued_activation_preserves_source_fields_for_both_lanes(monkeypatch):
    from sever.services import subtitle_policy
    from sever.services.watcher import WatcherService
    async def lookup(channel):
        return {"platform": "youtube" if channel == "yt" else "facebook"}
    monkeypatch.setattr(subtitle_policy, "get_upload_target", lookup)
    redis = _FakeRedis()
    service = WatcherService(redis)
    from sever.core.keys import playlist_source_key
    await redis.hset(playlist_source_key("series"), mapping={"id":"series"})
    source = {
        "job_id":"queued-primary", "source_url":"https://example.com/source",
        "video_url":"https://example.com/source", "title":"Original episode",
        "bvid":"BV123", "video_identity":"BV123:p2", "episode_number":"2",
        "status":"queued", "target_languages":json.dumps(["vi"]),
    }
    await redis.hset("job:queued-primary", mapping=source)
    assert await service.create_reup_job("series", "queued-primary", ["yt", "fb"])
    jobs = [await service._blackboard.get_job_fields(jid) for jid in ["queued-primary"]]
    sibling_ids = json.loads((await service._blackboard.get_job_fields("queued-primary"))["policy_job_ids"])
    jobs.extend([await service._blackboard.get_job_fields(jid) for jid in sibling_ids if jid != "queued-primary"])
    assert len(jobs) == 2
    for job in jobs:
        for field in ("source_url", "video_url", "title", "bvid", "video_identity", "episode_number"):
            assert job[field] == source[field]
    queued = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert {row["job_id"] for row in queued} == set(sibling_ids)


@pytest.mark.asyncio
async def test_legacy_activation_retry_after_accepted_enqueue_is_idempotent(monkeypatch):
    from sever.services import subtitle_policy
    from sever.services.watcher import WatcherService
    async def lookup(channel):
        return {"platform": "youtube" if channel == "yt" else "facebook"}
    monkeypatch.setattr(subtitle_policy, "get_upload_target", lookup)
    redis = _FakeRedis()
    service = WatcherService(redis)
    from sever.core.keys import playlist_source_key
    await redis.hset(playlist_source_key("series"), mapping={"id": "series"})
    await redis.hset("job:queued-primary", mapping={
        "job_id": "queued-primary", "source_url": "https://example.com/legacy-timeout",
        "video_url": "https://example.com/legacy-timeout", "title": "Episode",
        "status": "queued", "target_languages": json.dumps(["vi"]),
    })
    original_eval = redis.eval
    lose_first_reply = True

    async def accept_then_raise(script, numkeys, *args):
        nonlocal lose_first_reply
        result = await original_eval(script, numkeys, *args)
        if "WATCHER_JOB_INIT_ENQUEUE_ONCE_V1" in script and lose_first_reply:
            lose_first_reply = False
            raise TimeoutError("simulated lost Redis response after acceptance")
        return result

    redis.eval = accept_then_raise
    with pytest.raises(TimeoutError):
        await service.create_reup_job("series", "queued-primary", ["yt", "fb"])
    accepted = json.loads((await redis.lpop("queue:job_init")).decode())
    assert accepted["job_id"] == "queued-primary"
    ids = json.loads((await service._blackboard.get_job_fields("queued-primary"))["policy_job_ids"])
    assert len(ids) == 2

    assert await service.create_reup_job("series", "queued-primary", ["yt", "fb"])
    queued = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert [row["job_id"] for row in queued] == [ids[1]]
    assert await service.create_reup_job("series", "queued-primary", ["yt", "fb"])
    assert len(await redis.lrange("queue:job_init", 0, -1)) == 1


@pytest.mark.asyncio
async def test_concurrent_legacy_activation_binds_destination_set(monkeypatch):
    import asyncio
    from sever.services import subtitle_policy
    from sever.services.watcher import WatcherService
    async def lookup(channel):
        return {"platform": "youtube" if channel == "yt" else "facebook"}
    monkeypatch.setattr(subtitle_policy, "get_upload_target", lookup)
    redis = _FakeRedis()
    service = WatcherService(redis)
    from sever.core.keys import playlist_source_key
    await redis.hset(playlist_source_key("series"), mapping={"id": "series"})
    await redis.hset("job:queued-primary", mapping={
        "job_id": "queued-primary", "source_url": "https://example.com/legacy-race",
        "status": "queued", "target_languages": json.dumps(["vi"]),
    })

    outcomes = await asyncio.gather(
        service.create_reup_job("series", "queued-primary", ["yt", "fb"]),
        service.create_reup_job("series", "queued-primary", ["yt", "fb-other"]),
        return_exceptions=True,
    )
    assert outcomes.count(True) == 1
    conflicts = [result for result in outcomes if isinstance(result, ValueError)]
    assert len(conflicts) == 1
    assert "destination" in str(conflicts[0]).lower() or "conflict" in str(conflicts[0]).lower()
    ids = json.loads((await service._blackboard.get_job_fields("queued-primary"))["policy_job_ids"])
    jobs = [await service._blackboard.get_job_fields(jid) for jid in ids]
    assert len(jobs) == 2
    keep_job = next(job for job in jobs if job["subtitle_policy"] == "keep")
    assert json.loads(keep_job["target_channels"]) in (["fb"], ["fb-other"])
    queue = [json.loads(raw) for raw in await redis.lrange("queue:job_init", 0, -1)]
    assert {row["job_id"] for row in queue} == set(ids)
    accepted_channels = json.loads((await service._blackboard.get_job_fields("queued-primary"))["policy_target_channels"])
    rejected_channels = ["yt", "fb"] if accepted_channels == ["yt", "fb-other"] else ["yt", "fb-other"]
    with pytest.raises(ValueError, match="different destination"):
        await service.create_reup_job("series", "queued-primary", rejected_channels)
    assert len(await redis.lrange("queue:job_init", 0, -1)) == 2
