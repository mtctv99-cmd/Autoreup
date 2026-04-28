from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import job_key
from sever.core.url_utils import SourceType
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.job_init_worker import JobInitInput, JobInitWorker


def _worker_without_init(redis: _FakeRedis) -> JobInitWorker:
    worker = JobInitWorker.__new__(JobInitWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._event_emitter = None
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
    assert output.source_type == SourceType.PLAYLIST
    assert stored[b"status"] == JobStatus.COMPLETED.value.encode()
    assert stored[b"job_init_state"] == StageState.RUNNING.value.encode()
