from __future__ import annotations

import json

import pytest

from sever.core.enums import JobStatus, StageState
from sever.core.keys import chunk_key, job_key, queue_key, segment_key
from sever.recovery.models import QueueState
from sever.startup.resume import startup_resume
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_startup_resume_requeues_job_scope_stage() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(key, mapping={"status": "running", "metadata_state": "running"})

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == "retry_scheduled"
    assert (await redis.hget(key, "status")).decode() == "interrupted"
    queued = [item.decode() for item in await redis.lrange(queue_key("metadata"), 0, -1)]
    assert [json.loads(item) for item in queued] == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_requeues_chunk_scope_stage() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    key = chunk_key("job-1", 0)
    await redis.hset(key, mapping={"stt_state": "running"})

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0}
    assert (await redis.hget(key, "stt_state")).decode() == "retry_scheduled"
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    queued = [item.decode() for item in await redis.lrange(queue_key("stt"), 0, -1)]
    assert [json.loads(item) for item in queued] == [
        {"job_id": "job-1", "item_id": key, "chunk_index": 0}
    ]


@pytest.mark.asyncio
async def test_startup_resume_requeues_segment_scope_stage() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    key = segment_key("job-1", 0, 1)
    await redis.hset(key, mapping={"tts_state": "running"})

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0}
    assert (await redis.hget(key, "tts_state")).decode() == "retry_scheduled"
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    queued = [item.decode() for item in await redis.lrange(queue_key("tts"), 0, -1)]
    assert [json.loads(item) for item in queued] == [
        {"job_id": "job-1", "item_id": key, "chunk_index": 0, "segment_index": 1}
    ]


@pytest.mark.asyncio
async def test_startup_resume_skips_items_with_live_inflight() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )
    await redis.set("inflight:metadata:job-1", "1")

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.RUNNING.value


@pytest.mark.asyncio
async def test_startup_resume_preserves_terminal_job_status() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.CANCELLED.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(key, "status")).decode() == JobStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_startup_resume_preserves_non_running_retry_job_status() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.WAITING_RETRY.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(key, "status")).decode() == JobStatus.WAITING_RETRY.value


@pytest.mark.asyncio
async def test_startup_resume_uses_declared_status_and_stage_values() -> None:
    redis = _FakeRedis()
    job = job_key("job-1")
    chunk = chunk_key("job-1", 0)
    segment = segment_key("job-1", 0, 1)
    await redis.hset(
        job,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )
    await redis.hset(chunk, mapping={"stt_state": StageState.RUNNING.value})
    await redis.hset(segment, mapping={"tts_state": StageState.RUNNING.value})

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 3, "failed_items": 0}
    assert (await redis.hget(job, "status")).decode() == JobStatus.INTERRUPTED.value
    assert (await redis.hget(job, "metadata_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(chunk, "stt_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(segment, "tts_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(chunk, "queue_state")).decode() == QueueState.QUEUED.value
    assert (await redis.hget(segment, "queue_state")).decode() == QueueState.QUEUED.value

    metadata_items = [item.decode() for item in await redis.lrange(queue_key("metadata"), 0, -1)]
    stt_items = [item.decode() for item in await redis.lrange(queue_key("stt"), 0, -1)]
    tts_items = [item.decode() for item in await redis.lrange(queue_key("tts"), 0, -1)]
    assert metadata_items == ['{"job_id": "job-1", "item_id": "job-1"}']
    assert stt_items == ['{"job_id": "job-1", "item_id": "job:job-1:chunk:0", "chunk_index": 0}']
    assert tts_items == ['{"job_id": "job-1", "item_id": "job:job-1:chunk:0:segment:1", "chunk_index": 0, "segment_index": 1}']


@pytest.mark.asyncio
async def test_startup_resume_skips_invalid_running_to_retry_transition() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.DONE.value,
        },
    )

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.DONE.value
    assert await redis.llen(queue_key("metadata")) == 0
    assert (await redis.hget(key, "status")).decode() == JobStatus.RUNNING.value
