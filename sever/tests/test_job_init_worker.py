from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import job_key
from sever.core.url_utils import SourceType
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.job_init_worker import JobInitInput, JobInitOutput, JobInitWorker


class _QueueConsumer:
    def __init__(self, blackboard: BlackboardClient) -> None:
        self._blackboard = blackboard

    async def enqueue(self, queue_name: str, item: dict) -> None:
        stage = queue_name.removeprefix("queue:")
        await self._blackboard.enqueue_stage_item(stage, item)


def _worker_without_init(redis: _FakeRedis) -> JobInitWorker:
    worker = JobInitWorker.__new__(JobInitWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = _QueueConsumer(worker._blackboard)
    worker._event_emitter = None
    worker.stage = "job_init"
    worker.queue_name = "queue:job_init"
    return worker


def test_job_init_worker_supported_download_types_are_explicit() -> None:
    assert JobInitWorker.supported_download_types() == frozenset({"", "video", "playlist", "short_film"})


@pytest.mark.asyncio
async def test_job_init_worker_playlist_execution_leaves_stage_running_for_lifecycle_done(monkeypatch) -> None:
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.hset(job_key("job-1"), mapping={"job_init_state": StageState.RUNNING.value})
    add_playlist = AsyncMock()

    class _WatcherService:
        def __init__(self, redis):
            pass

        async def add_playlist(self, request):
            await add_playlist(request)

    monkeypatch.setattr("sever.services.watcher.WatcherService", _WatcherService)

    output = await worker.execute_stage(
        JobInitInput(
            job_id="job-1",
            job_data={
                "status": JobStatus.RUNNING.value,
                "source_url": "https://example.com/playlist",
                "download_type": "playlist",
            },
        )
    )

    stored = await redis.hgetall(job_key("job-1"))
    add_playlist.assert_awaited_once()
    assert add_playlist.await_args.args[0].source_type == "playlist"
    assert output.source_type == SourceType.PLAYLIST
    assert stored[b"status"] == JobStatus.COMPLETED.value.encode()
    assert stored[b"job_init_state"] == StageState.RUNNING.value.encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", [JobStatus.PENDING.value, JobStatus.RUNNING.value])
async def test_job_init_worker_video_without_bilibili_account_does_not_write_none_profile_id(
    monkeypatch,
    initial_status: str,
) -> None:
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.hset(job_key("job-1"), mapping={"status": initial_status})

    class _BilibiliService:
        async def get_account_for_task(self, min_tier: str = "guest"):
            return None

    monkeypatch.setattr("sever.workers.job_init_worker.BilibiliService", _BilibiliService)

    output = await worker.execute_stage(
        JobInitInput(
            job_id="job-1",
            job_data={
                "status": initial_status,
                "source_url": "https://www.bilibili.com/video/BV1s1421o7a1/",
                "download_type": "video",
            },
        )
    )
    persist_output = JobInitOutput(job_id="job-1", source_type=output.source_type)
    await worker.persist_done(persist_output)
    # Seed job_init_state to RUNNING so _mark_stage_done CAS succeeds
    await worker._blackboard.set_job_fields("job-1", {"job_init_state": StageState.RUNNING.value})
    # Base class _mark_stage_done handles the stage state transition (persist_done no longer does)
    await worker._mark_stage_done({"job_id": "job-1", "item_id": "job-1"})
    await worker.emit_next(output)

    stored = await redis.hgetall(job_key("job-1"))
    assert output.source_type == SourceType.VIDEO
    assert b"profile_id" not in stored
    assert stored[b"job_init_state"] == StageState.DONE.value.encode()
    queued_priority = await redis.lrange("queue:metadata:priority", 0, -1)
    queued_standard = await redis.lrange("queue:metadata", 0, -1)
    queued = queued_priority or queued_standard
    assert [json.loads(item.decode()) for item in queued] == [{"job_id": "job-1", "item_id": "job-1"}]
