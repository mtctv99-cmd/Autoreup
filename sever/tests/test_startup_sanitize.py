"""Tests for startup_sanitize hygiene.

Verifies:
- Terminal and missing jobs are removed from jobs:active and jobs:pipeline_active.
- Dead queue items (cancelled/failed/missing jobs or high retries) are drained.
- Running jobs and their queue items are preserved.
- Ephemeral keys (worker, inflight, recovery_lock) are deleted without touching durable job keys.
"""

from __future__ import annotations

import json

import pytest

from sever.core.enums import JobStatus
from sever.core.keys import (
    active_jobs_key,
    inflight_key,
    job_key,
    pipeline_active_jobs_key,
    queue_key,
    recovery_lock_key,
    worker_key,
)
from sever.startup.sanitize import startup_sanitize
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_startup_sanitize_terminal_active_jobs_removed() -> None:
    # Arrange
    redis = _FakeRedis()
    # Active job: running (keep)
    await redis.hset(job_key("job-running"), mapping={"status": JobStatus.RUNNING.value})
    # Terminal jobs in active sets (should be removed)
    await redis.hset(job_key("job-cancelled"), mapping={"status": JobStatus.CANCELLED.value})
    await redis.hset(job_key("job-failed"), mapping={"status": JobStatus.FAILED.value})
    await redis.hset(job_key("job-completed"), mapping={"status": JobStatus.COMPLETED.value})
    # Missing job (no hash in Redis)
    await redis.sadd(active_jobs_key(), "job-running", "job-cancelled", "job-failed", "job-completed", "job-missing")
    await redis.sadd(pipeline_active_jobs_key(), "job-running", "job-cancelled")

    # Act
    summary = await startup_sanitize(redis)

    # Assert
    active_remaining = {k.decode() if isinstance(k, bytes) else k for k in await redis.smembers(active_jobs_key())}
    pipeline_remaining = {k.decode() if isinstance(k, bytes) else k for k in await redis.smembers(pipeline_active_jobs_key())}
    assert active_remaining == {"job-running"}
    assert pipeline_remaining == {"job-running"}
    assert summary["cleaned_terminal_active_jobs"] == 5


@pytest.mark.asyncio
async def test_startup_sanitize_dead_job_queue_items_drained() -> None:
    # Arrange
    redis = _FakeRedis()
    await redis.hset(job_key("job-live"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(job_key("job-cancelled"), mapping={"status": JobStatus.CANCELLED.value})

    # Items for live job, cancelled job, and missing job
    live_item = json.dumps({"job_id": "job-live", "item_id": "live-chunk-1", "retry_count": 0})
    cancelled_item = json.dumps({"job_id": "job-cancelled", "item_id": "cancelled-chunk-1", "retry_count": 0})
    missing_item = json.dumps({"job_id": "job-nonexistent", "item_id": "missing-chunk-1", "retry_count": 0})

    q = queue_key("overlay_chunk")
    await redis.rpush(q, live_item, cancelled_item, missing_item)

    # Act
    summary = await startup_sanitize(redis)

    # Assert
    remaining = await redis.lrange(q, 0, -1)
    remaining_decoded = [item.decode() if isinstance(item, bytes) else item for item in remaining]
    assert remaining_decoded == [live_item]
    assert summary["drained_stale_queue_items"] == 2


@pytest.mark.asyncio
async def test_startup_sanitize_high_retry_items_drained() -> None:
    # Arrange
    redis = _FakeRedis()
    await redis.hset(job_key("job-live"), mapping={"status": JobStatus.RUNNING.value})

    normal_item = json.dumps({"job_id": "job-live", "item_id": "chunk-normal", "retry_count": 2})
    exhausted_item = json.dumps({"job_id": "job-live", "item_id": "chunk-exhausted", "retry_count": 15})

    q = queue_key("tts")
    await redis.rpush(q, normal_item, exhausted_item)

    # Act
    summary = await startup_sanitize(redis)

    # Assert
    remaining = await redis.lrange(q, 0, -1)
    remaining_decoded = [item.decode() if isinstance(item, bytes) else item for item in remaining]
    assert remaining_decoded == [normal_item]
    assert summary["drained_stale_queue_items"] == 1


@pytest.mark.asyncio
async def test_startup_sanitize_ephemeral_keys_deleted() -> None:
    # Arrange
    redis = _FakeRedis()
    await redis.hset(worker_key("worker-1"), mapping={"runtime_status": "idle"})
    await redis.set(inflight_key("stt", "item-1"), "claim")
    await redis.set(recovery_lock_key("item-1"), "lock")
    await redis.hset(job_key("job-live"), mapping={"status": JobStatus.RUNNING.value})

    # Act
    summary = await startup_sanitize(redis)

    # Assert
    assert await redis.exists(worker_key("worker-1")) == 0
    assert await redis.exists(inflight_key("stt", "item-1")) == 0
    assert await redis.exists(recovery_lock_key("item-1")) == 0
    assert await redis.exists(job_key("job-live")) == 1
    assert summary["deleted_workers"] == 1
    assert summary["deleted_inflight"] == 1
    assert summary["deleted_locks"] == 1
