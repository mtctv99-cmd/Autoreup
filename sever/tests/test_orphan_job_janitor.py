from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from sever.api.services.jobs import prune_orphan_job_payload
from sever.core.keys import chunk_key, job_key, queue_key, segment_key
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_prune_orphan_job_dry_run_reports_without_mutating() -> None:
    redis = _FakeRedis()
    job_id = "orphan-1"
    await redis.hset(job_key(job_id), mapping={"status": "running"})
    await redis.hset(chunk_key(job_id, 0), mapping={"stt_state": "running"})
    await redis.hset(segment_key(job_id, 0, 1), mapping={"tts_state": "running"})
    await redis.set(f"inflight:tts:{job_id}:0:1", "claim")
    await redis.set(f"recovery_lock:{job_id}:tts", "lock")
    await redis.rpush(queue_key("tts"), json.dumps({"job_id": job_id, "item_id": "stale"}))
    await redis.rpush(queue_key("tts"), json.dumps({"job_id": "live-1", "item_id": "keep"}))

    result = await prune_orphan_job_payload(redis, job_id)

    assert result["dry_run"] is True
    assert result["key_count"] == 5
    assert result["queue_payloads"] == {queue_key("tts"): 1}
    assert await redis.exists(job_key(job_id)) == 1
    assert await redis.llen(queue_key("tts")) == 2


@pytest.mark.asyncio
async def test_prune_orphan_job_deletes_keys_and_queue_payloads() -> None:
    redis = _FakeRedis()
    job_id = "orphan-1"
    await redis.hset(job_key(job_id), mapping={"status": "running"})
    await redis.hset(chunk_key(job_id, 0), mapping={"stt_state": "running"})
    await redis.hset(segment_key(job_id, 0, 1), mapping={"tts_state": "running"})
    await redis.set(f"inflight:tts:{job_id}:0:1", "claim")
    await redis.set(f"recovery_lock:{job_id}:tts", "lock")
    await redis.sadd("jobs:active", job_id)
    await redis.rpush(queue_key("tts"), json.dumps({"job_id": job_id, "item_id": "stale"}))
    await redis.rpush(queue_key("tts"), json.dumps({"job_id": "live-1", "item_id": "keep"}))

    result = await prune_orphan_job_payload(redis, job_id, dry_run=False)

    assert result["dry_run"] is False
    assert result["deleted_key_count"] == 5
    assert result["removed_queue_payloads"] == {queue_key("tts"): 1}
    assert result["removed_sets"] == {"jobs:active": 1}
    assert await redis.exists(job_key(job_id)) == 0
    assert await redis.exists(chunk_key(job_id, 0)) == 0
    assert await redis.exists(segment_key(job_id, 0, 1)) == 0
    assert [json.loads(item.decode()) for item in await redis.lrange(queue_key("tts"), 0, -1)] == [
        {"job_id": "live-1", "item_id": "keep"}
    ]


@pytest.mark.asyncio
async def test_prune_orphan_job_refuses_authoritative_job() -> None:
    redis = _FakeRedis()
    job_id = "job-1"
    await redis.sadd("jobs:all", job_id)
    await redis.hset(job_key(job_id), mapping={"status": "running"})

    with pytest.raises(HTTPException) as exc_info:
        await prune_orphan_job_payload(redis, job_id, dry_run=False)

    assert exc_info.value.status_code == 409
    assert await redis.exists(job_key(job_id)) == 1
