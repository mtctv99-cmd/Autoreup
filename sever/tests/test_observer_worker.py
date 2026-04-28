from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from sever.observer.observer_worker import PipelineObserverWorker
from sever.tests.test_blackboard import _FakeRedis


class _EventEmitter:
    async def emit(self, event) -> None:
        pass

    async def create_consumer_group(self, consumer_group: str) -> None:
        pass


@pytest.mark.asyncio
async def test_observer_accepts_iso_heartbeat_timestamps(caplog) -> None:
    redis = _FakeRedis()
    worker = PipelineObserverWorker(redis=redis, event_emitter=_EventEmitter(), heartbeat_timeout=60)
    emitted: list[str] = []

    async def emit_timeout(worker_id: str) -> None:
        emitted.append(worker_id)

    worker.emit_worker_timeout_event = emit_timeout
    await redis.hset(
        "worker:stt-12345678",
        mapping={"last_heartbeat_at": datetime.now(tz=timezone.utc).isoformat()},
    )

    with caplog.at_level(logging.WARNING):
        await worker.observe_worker_heartbeats()

    assert emitted == []
    assert "could not convert string to float" not in caplog.text
