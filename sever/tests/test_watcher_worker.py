from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from sever.core.contracts import build_job_creation_fields
from sever.core.enums import JobStatus, StageState
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.watcher_worker import WatcherWorker


class _WatcherBackend:
    def __init__(self) -> None:
        self.scan_all_sources = AsyncMock()
        self.scan_single_source = AsyncMock(return_value=True)
        self.drip_feed_queues = AsyncMock()
        self.periodic_scan_for_new_videos = AsyncMock()


def _worker(redis: _FakeRedis) -> WatcherWorker:
    worker = WatcherWorker(redis)
    worker._running = False
    return worker


def test_watcher_string_command_handlers_are_explicit() -> None:
    assert set(WatcherWorker.string_command_handlers()) == {"SCAN", "ADD_PLAYLIST", "DRIP"}


def test_watcher_json_command_handlers_are_explicit() -> None:
    assert set(WatcherWorker.json_command_handlers()) == {"SCAN", "CREATE_JOB"}


def test_watcher_create_job_payload_uses_core_contract() -> None:
    fields = build_job_creation_fields(
        source_url="https://example.com/v/1",
        title="Example",
        now="2026-04-24T00:00:00+00:00",
    )

    assert fields["status"] == JobStatus.PENDING.value
    assert fields["source_url"] == "https://example.com/v/1"
    assert fields["video_url"] == "https://example.com/v/1"
    assert fields["title"] == "Example"
    assert fields["created_at"] == "2026-04-24T00:00:00+00:00"
    assert fields["updated_at"] == "2026-04-24T00:00:00+00:00"
    assert fields["metadata_state"] == StageState.PENDING.value
    assert fields["publish_state"] == StageState.PENDING.value


def test_watcher_legacy_backend_bridge_is_explicit_compatibility_exception() -> None:
    boundary = WatcherWorker.legacy_backend_bridge_boundary()

    assert boundary["adapter_builder"] == "sever.adapters.build_legacy_watcher_adapter"
    assert boundary["scope"] == "watcher backend only"
    assert "long-term watcher architecture" in boundary["limit"]


@pytest.mark.asyncio
async def test_create_job_from_command_carries_series_title_reuse_context() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker._create_job_from_command({
        "job_id": "job-1",
        "video_url": "https://example.com/v/1",
        "series_title_reuse": True,
        "series_key": "playlist-1",
    })

    stored = await redis.hgetall("job:job-1")
    assert stored[b"series_title_reuse"] == b"true"
    assert stored[b"series_key"] == b"playlist-1"


@pytest.mark.asyncio
async def test_create_job_from_command_enqueues_job_init_payload() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker._create_job_from_command({"job_id": "job-1", "video_url": "https://example.com/v/1"})

    stored = await redis.hgetall("job:job-1")
    queued = [item.decode() for item in await redis.lrange("queue:job_init", 0, -1)]

    assert stored[b"job_id"] == b"job-1"
    assert stored[b"source"] == b"watcher"
    assert stored[b"video_url"] == b"https://example.com/v/1"
    assert stored[b"source_url"] == b"https://example.com/v/1"
    assert stored[b"status"] == JobStatus.PENDING.value.encode()
    assert stored[b"metadata_state"] == StageState.PENDING.value.encode()
    assert stored[b"publish_state"] == StageState.PENDING.value.encode()
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job-1"}


@pytest.mark.asyncio
async def test_create_reup_job_carries_playlist_series_title_reuse_context() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={
        "options": json.dumps({"series_title_reuse": True}),
    })
    await redis.hset("job:video-1", mapping={"title": "Episode 1"})

    assert await service.create_reup_job("playlist-1", "video-1", ["yt-main"])

    stored = await redis.hgetall("job:video-1")
    assert stored[b"series_title_reuse"] == b"true"
    assert stored[b"series_key"] == b"playlist-1"


@pytest.mark.asyncio
async def test_scan_single_source_uses_backend_boundary() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    backend = _WatcherBackend()
    worker._watcher_backend = backend

    await worker._scan_single_source("source-1", force=True)

    backend.scan_single_source.assert_awaited_once_with("source-1", force=True)


@pytest.mark.asyncio
async def test_queue_consumer_dispatches_json_scan_command() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    backend = _WatcherBackend()
    worker._watcher_backend = backend
    await worker._handle_queue_command(json.dumps({"command": "SCAN", "args": "source-1", "payload": {}}))

    backend.scan_single_source.assert_awaited_once_with("source-1", force=False)


@pytest.mark.asyncio
async def test_get_watcher_backend_builds_adapter_once(monkeypatch) -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    backend = _WatcherBackend()
    build_backend = AsyncMock(return_value=backend)

    monkeypatch.setattr("sever.adapters.build_legacy_watcher_adapter", build_backend)

    first = await worker._get_watcher_backend()
    second = await worker._get_watcher_backend()

    assert first is backend
    assert second is backend
    build_backend.assert_awaited_once_with(redis)
