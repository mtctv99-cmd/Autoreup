from __future__ import annotations

import pytest

from sever.control.factory import ControlWorkerRuntime
from sever.core.heartbeat import HeartbeatService
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.tests.test_blackboard import _FakeRedis


class _OneShotRuntime(WorkerRuntimeBase):
    async def run(self) -> None:
        self._running = False


@pytest.mark.asyncio
async def test_control_worker_runtime_writes_heartbeat_key() -> None:
    redis = _FakeRedis()
    runtime = ControlWorkerRuntime(
        worker_name="watcher",
        worker_id="watcher-12345678",
        redis=redis,
        wrapped=_OneShotRuntime(),
    )

    await runtime.start()

    heartbeat = await redis.hgetall("worker:watcher-12345678")
    # Status can be "idle" or "stopping" depending on timing of mark_stopping()
    assert heartbeat.get(b"runtime_status") in {b"idle", b"stopping"}, (
        f"unexpected runtime_status: {heartbeat.get(b'runtime_status')}"
    )
    assert b"last_heartbeat_at" in heartbeat


@pytest.mark.asyncio
async def test_heartbeat_service_writes_idle_busy_context_and_processed_count() -> None:
    redis = _FakeRedis()
    heartbeat = HeartbeatService(redis)

    await heartbeat.start("translate-12345678", stage="translate", queue="queue:translate", name="translate")
    await heartbeat.renew_once()

    idle_payload = await redis.hgetall("worker:translate-12345678")
    assert idle_payload[b"runtime_status"] == b"idle"
    assert idle_payload[b"stage"] == b"translate"
    assert idle_payload[b"queue"] == b"queue:translate"
    assert idle_payload[b"processed_count"] == b"0"

    await heartbeat.mark_busy(
        stage="translate",
        queue="queue:translate",
        item={"job_id": "job-1", "item_id": "chunk-2", "chunk_index": 2},
        claimed_at="2026-05-09T00:00:00+00:00",
    )

    busy_payload = await redis.hgetall("worker:translate-12345678")
    assert busy_payload[b"runtime_status"] == b"busy"
    assert busy_payload[b"current_job"] == b"job-1"
    assert busy_payload[b"current_item"] == b"chunk-2"
    assert busy_payload[b"chunk_index"] == b"2"
    assert busy_payload[b"claimed_at"] == b"2026-05-09T00:00:00+00:00"

    await heartbeat.mark_idle(processed=True)

    done_payload = await redis.hgetall("worker:translate-12345678")
    assert done_payload[b"runtime_status"] == b"idle"
    assert done_payload[b"processed_count"] == b"1"
    assert done_payload[b"current_job"] == b""
    assert done_payload[b"current_item"] == b""
