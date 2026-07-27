from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from sever.api.routes.metrics import get_metrics
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.stt_worker import STTOutput, STTWorker


@pytest.mark.asyncio
async def test_metrics_reports_queue_depth_and_worker_health() -> None:
    redis = _FakeRedis()
    await redis.hset("metrics:translate", mapping={"processed": "12"})
    await redis.rpush("queue:translate", "a", "b")

    fresh = datetime.now(tz=timezone.utc).isoformat()
    stale = (datetime.now(tz=timezone.utc) - timedelta(seconds=120)).isoformat()
    await redis.hset(
        "worker:translate-1",
        mapping={"runtime_status": "running", "last_heartbeat_at": fresh},
    )
    await redis.hset(
        "worker:tts-1",
        mapping={"runtime_status": "running", "last_heartbeat_at": stale},
    )

    response = await get_metrics(redis=redis)

    translate_stage = next(stage for stage in response.stages if stage.stage == "translate")
    assert translate_stage.queue_depth == 2
    assert translate_stage.metrics["processed"] == "12"
    assert "latency_p50" in translate_stage.metrics
    assert "latency_p95" in translate_stage.metrics
    assert "latency_p99" in translate_stage.metrics

    workers = {worker.worker_key: worker for worker in response.workers}
    assert workers["worker:translate-1"].healthy is True
    assert workers["worker:tts-1"].healthy is False


@pytest.mark.asyncio
async def test_metrics_handles_invalid_heartbeat_timestamp() -> None:
    redis = _FakeRedis()
    await redis.hset(
        "worker:broken-time",
        mapping={"runtime_status": "running", "last_heartbeat_at": "not-a-timestamp"},
    )

    response = await get_metrics(redis=redis)

    worker = next(item for item in response.workers if item.worker_key == "worker:broken-time")
    assert worker.healthy is False
    assert worker.heartbeat_age_seconds is None


from unittest.mock import patch, MagicMock
@pytest.mark.asyncio
@patch("sever.core.stage_readiness.check_stage_readiness")
async def test_stt_worker_emits_translate(mock_check_readiness) -> None:
    from sever.core.stage_readiness import StageReadiness
    mock_check_readiness.return_value = StageReadiness(True)
    
    worker = STTWorker.__new__(STTWorker)
    worker._blackboard = MagicMock()
    worker._blackboard.get_job_fields = AsyncMock(return_value={"target_languages": '["vi"]', "stt_state": "done"})
    worker._blackboard.set_job_fields = AsyncMock()
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = STTOutput(
        job_id="job-1",
        chunk_index=3,
        segments=[],
        output_dir="",
    )

    await worker.emit_next(output)

    expected_item = {
        "job_id": "job-1",
        "item_id": "job-1:translate",
        "language": '["vi"]',
    }
    worker._queue_consumer.enqueue.assert_awaited_once_with("queue:translate", expected_item)

