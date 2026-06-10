from __future__ import annotations

import pytest

from sever.api.services.workers import list_worker_summaries
from sever.control.reconciler import write_worker_control_fields
from sever.tests.test_blackboard import _FakeRedis


class _RuntimeManager:
    def list_managed(self, worker_name: str):
        if worker_name == "watcher":
            return [object()]
        return []

    def count_alive(self, worker_name: str) -> int:
        return len(self.list_managed(worker_name))


@pytest.mark.asyncio
async def test_worker_summaries_group_runtime_instances_by_worker_type() -> None:
    redis = _FakeRedis()
    await write_worker_control_fields(
        redis,
        "stt",
        desired_state="running",
        desired_scale=1,
        updated_at="2026-04-27T00:00:00+00:00",
    )
    await redis.hset(
        "worker:stt-228e905e",
        mapping={
            "name": "stt-228e905e",
            "runtime_status": "busy",
            "last_heartbeat_at": "2026-04-27T15:26:51+00:00",
        },
    )

    summaries = await list_worker_summaries(redis)

    names = [item["name"] for item in summaries]
    stt_summary = next(item for item in summaries if item["name"] == "stt")
    assert stt_summary["actual_scale"] == 1
    assert stt_summary["desired_scale"] == 1
    assert stt_summary["instances"] == [
        {
            "worker_key": "worker:stt-228e905e",
            "name": "stt",
            "runtime_status": "busy",
            "last_heartbeat_at": "2026-04-27T15:26:51+00:00",
            "queue": None,
            "stage": None,
            "current_job": None,
            "current_item": None,
            "item_id": None,
            "chunk_index": None,
            "segment_index": None,
            "claimed_at": None,
            "processed_count": None,
        }
    ]
    assert "stt-228e905e" not in names


@pytest.mark.asyncio
async def test_worker_summaries_count_managed_control_workers_without_heartbeat() -> None:
    redis = _FakeRedis()
    await write_worker_control_fields(
        redis,
        "watcher",
        desired_state="running",
        desired_scale=1,
        updated_at="2026-04-27T00:00:00+00:00",
    )

    summaries = await list_worker_summaries(redis, runtime_manager=_RuntimeManager())

    watcher_summary = next(item for item in summaries if item["name"] == "watcher")
    assert watcher_summary["actual_scale"] == 1
    assert watcher_summary["desired_scale"] == 1
