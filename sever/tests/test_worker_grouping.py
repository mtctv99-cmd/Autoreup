from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sever.api.services.workers import collect_worker_health, list_worker_summaries, read_worker_runtime_payloads
from sever.control.reconciler import write_worker_control_fields
from sever.tests.test_blackboard import _FakeRedis


class _RuntimeManager:
    def list_managed(self, worker_name: str):
        if worker_name == "watcher":
            return [object()]
        return []

    def count_alive(self, worker_name: str) -> int:
        return len(self.list_managed(worker_name))


class _ScanningRedis:
    def __init__(self, pages, hashes):
        self.pages = pages
        self.hashes = hashes
        self.scan_calls = []
        self.hash_reads = []

    async def scan(self, cursor, *, match, count):
        self.scan_calls.append((cursor, match, count))
        return self.pages[cursor]

    def pipeline(self):
        return self

    def hgetall(self, key):
        self.hash_reads.append(key)

    async def execute(self):
        return [self.hashes.get(key, {}) for key in self.hash_reads]


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [read_worker_runtime_payloads, collect_worker_health])
async def test_worker_reads_deduplicate_scan_and_skip_deleted_hashes(reader):
    redis = _ScanningRedis(
        {0: (7, [b"worker:stt-1", "worker:gone"]), 7: (9, []), 9: (0, ["worker:stt-1", b"worker:tts-1"])},
        {"worker:stt-1": {b"runtime_status": b"busy"}, "worker:tts-1": {"status": "idle"}},
    )
    payloads = await reader(redis)
    assert [item["worker_key"] for item in payloads] == ["worker:stt-1", "worker:tts-1"]
    assert [item["runtime_status"] for item in payloads] == ["busy", "idle"]
    assert redis.hash_reads == ["worker:stt-1", "worker:gone", "worker:tts-1"]
    assert len(redis.scan_calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [read_worker_runtime_payloads, collect_worker_health])
async def test_worker_reads_bound_scan_roundtrips_for_large_sparse_keyspace(reader):
    class SparseRedis(_ScanningRedis):
        async def scan(self, cursor, *, match, count):
            assert match == "worker:*"
            assert 1 <= count <= 2000
            self.scan_calls.append((cursor, match, count))
            next_cursor = cursor + count
            return (0 if next_cursor >= 200_000 else next_cursor), (["worker:stt-1"] if cursor == 0 else [])

    redis = SparseRedis({}, {"worker:stt-1": {"status": "idle"}})
    assert len(await reader(redis)) == 1
    assert len(redis.scan_calls) <= 100


@pytest.mark.asyncio
async def test_worker_health_handles_fresh_stale_missing_invalid_and_naive_heartbeats():
    now = datetime.now(timezone.utc)
    timestamps = {
        "fresh": {b"last_heartbeat_at": now.isoformat().encode()},
        "stale": {"last_heartbeat": (now - timedelta(seconds=120)).isoformat()},
        "missing": {"status": "idle"},
        "invalid": {"last_heartbeat_at": "bad-timestamp"},
        "naive": {"last_heartbeat_at": "2026-01-01T00:00:00"},
    }
    hashes = {f"worker:{name}": fields for name, fields in timestamps.items()}
    redis = _ScanningRedis({0: (0, list(hashes))}, hashes)
    health = {item["worker_key"]: item for item in await collect_worker_health(redis)}
    assert health["worker:fresh"]["healthy"] is True
    assert health["worker:stale"]["healthy"] is False
    assert health["worker:stale"]["heartbeat_age_seconds"] >= 120
    for name in ("missing", "invalid", "naive"):
        assert health[f"worker:{name}"]["healthy"] is False
        assert health[f"worker:{name}"]["heartbeat_age_seconds"] is None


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
