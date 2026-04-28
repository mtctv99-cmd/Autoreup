from __future__ import annotations

import pytest

from sever.control.factory import ControlWorkerRuntime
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
    assert heartbeat[b"runtime_status"] == b"busy"
    assert b"last_heartbeat_at" in heartbeat
