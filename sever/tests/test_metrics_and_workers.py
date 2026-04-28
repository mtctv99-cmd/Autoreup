from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from sever.api.routes.metrics import get_metrics
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.stt_worker import STTOutput, STTWorker, _get_funasr_runner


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
    assert translate_stage.metrics == {"processed": "12"}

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


@pytest.mark.asyncio
async def test_stt_worker_emits_video_clip_and_translate() -> None:
    worker = STTWorker.__new__(STTWorker)
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = STTOutput(
        job_id="job-1",
        chunk_index=3,
        segments=[],
        stt_file_path=None,
    )

    await worker.emit_next(output)

    expected_item = {"job_id": "job-1", "chunk_index": 3, "item_id": "job-1:chunk:3"}
    worker._queue_consumer.enqueue.assert_any_await("queue:video_clip", expected_item)
    worker._queue_consumer.enqueue.assert_any_await("queue:translate", expected_item)
    assert worker._queue_consumer.enqueue.await_count == 2


def test_get_funasr_runner_uses_shared_stt_device_authority(monkeypatch, tmp_path) -> None:
    from sever import workers as workers_pkg
    from sever.workers import stt_worker as stt_module

    monkeypatch.setattr(stt_module, "_FUNASR_RUNNER", None)
    monkeypatch.setattr(stt_module, "_MODEL_ROOT", tmp_path / "models")
    monkeypatch.setattr(stt_module, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(stt_module, "get_stt_device", lambda: "cpu")

    captured: dict[str, object] = {}

    class _FakeAutoModel:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import sys
    import types

    sys.modules.pop("funasr", None)
    monkeypatch.setitem(sys.modules, "funasr", types.SimpleNamespace(AutoModel=_FakeAutoModel))

    runner = _get_funasr_runner()

    assert runner is stt_module._FUNASR_RUNNER
    assert captured["device"] == "cpu"
    sys.modules.pop("funasr", None)
