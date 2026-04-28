from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.recovery.recovery_worker import RecoveryWorker
from sever.tests.test_blackboard import _FakeRedis


def _worker(redis: _FakeRedis) -> RecoveryWorker:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    worker._redis = redis
    worker._blackboard = MagicMock()
    concrete_blackboard = BlackboardClient(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=False)
    worker._blackboard.enqueue_stage_item = AsyncMock(side_effect=concrete_blackboard.enqueue_stage_item)
    worker._blackboard.set_job_fields = AsyncMock(side_effect=concrete_blackboard.set_job_fields)
    worker._blackboard.set_chunk_fields = AsyncMock(side_effect=concrete_blackboard.set_chunk_fields)
    worker._blackboard.set_segment_fields = AsyncMock(side_effect=concrete_blackboard.set_segment_fields)
    worker._blackboard.get_stage_state = AsyncMock(side_effect=concrete_blackboard.get_stage_state)
    worker._blackboard.set_stage_state = AsyncMock(side_effect=concrete_blackboard.set_stage_state)
    worker._event_emitter = None
    worker._scan_interval = 30
    worker._running = False
    return worker


@pytest.mark.asyncio
async def test_scan_blackboard_includes_job_scope_candidate() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "runtime_state": "failed",
            "current_stage": "metadata",
            "metadata_state": "failed",
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index is None
    assert candidate.segment_index is None
    assert candidate.stage == "metadata"


@pytest.mark.asyncio
async def test_scan_blackboard_includes_chunk_scope_candidate() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 2)
    await redis.hset(
        key,
        mapping={
            "runtime_state": "failed",
            "current_stage": "stt",
            "stt_state": "failed",
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index == 2
    assert candidate.segment_index is None
    assert candidate.stage == "stt"


@pytest.mark.asyncio
async def test_scan_blackboard_includes_segment_scope_candidate() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 2, 3)
    await redis.hset(
        key,
        mapping={
            "runtime_state": "failed",
            "current_stage": "tts",
            "tts_state": "failed",
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index == 2
    assert candidate.segment_index == 3
    assert candidate.stage == "tts"


@pytest.mark.asyncio
async def test_scan_blackboard_uses_declared_recovery_state_enums() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "current_stage": "stt",
            "stt_state": "failed",
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].queue_state == QueueState.NONE
    assert candidates[0].runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_scan_blackboard_logs_and_skips_invalid_recovery_state_values() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "queue_state": "",
            "runtime_state": "error",
            "current_stage": "stt",
            "stt_state": StageState.FAILED.value,
        },
    )
    worker = _worker(redis)

    with patch("sever.recovery.recovery_worker.logger") as mock_logger:
        candidates = await worker.scan_blackboard()

    assert candidates == []
    mock_logger.error.assert_called_once()
    assert "invalid recovery state" in mock_logger.error.call_args[0][0]


@pytest.mark.asyncio
async def test_scan_blackboard_skips_processing_item_with_live_inflight() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "runtime_state": "processing",
            "current_stage": "video_clip",
            "video_clip_state": "running",
        },
    )
    worker = _worker(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=True)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_execute_recovery_enqueues_json_payload_matching_scope() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(key, mapping={"queue_state": "none", "stt_state": StageState.FAILED.value})
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="stt",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:stt", 0, -1)]
    assert len(queued) == 1
    assert json.loads(queued[0]) == {
        "job_id": "job-1",
        "item_id": "job:job-1:chunk:0",
        "chunk_index": 0,
    }
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    assert (await redis.hget(key, "stt_state")).decode() == StageState.RETRY_SCHEDULED.value


@pytest.mark.asyncio
async def test_execute_recovery_updates_chunk_queue_state_on_scope_key() -> None:
    redis = _FakeRedis()
    scope_key = chunk_key("job-1", 2)
    await redis.hset(scope_key, mapping={"queue_state": "none"})
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1:chunk:2",
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=2,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="stt",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:stt", 0, -1)]
    assert json.loads(queued[0])["item_id"] == "job:job-1:chunk:2"
    assert (await redis.hget(scope_key, "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_execute_recovery_updates_segment_queue_state_on_scope_key() -> None:
    redis = _FakeRedis()
    scope_key = segment_key("job-1", 1, 3)
    await redis.hset(scope_key, mapping={"queue_state": "none"})
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1:chunk:1:segment:3",
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=1,
        segment_index=3,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="tts",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:tts", 0, -1)]
    assert json.loads(queued[0])["item_id"] == "job:job-1:chunk:1:segment:3"
    assert (await redis.hget(scope_key, "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_execute_recovery_updates_job_queue_state_on_scope_key() -> None:
    redis = _FakeRedis()
    scope_key = job_key("job-1")
    await redis.hset(scope_key, mapping={"queue_state": "none"})
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="metadata",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="metadata",
        reason="test",
    )

    await worker.execute_recovery(action)

    assert (await redis.hget(scope_key, "queue_state")).decode() == QueueState.QUEUED.value
