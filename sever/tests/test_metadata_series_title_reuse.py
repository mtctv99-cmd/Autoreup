from __future__ import annotations

import asyncio

from sever.adapters_metadata import MetadataResult
from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.metadata_worker import MetadataInput, MetadataWorker


class _MetadataAdapter:
    async def prepare_metadata(self, stage_input: MetadataInput) -> MetadataResult:
        return MetadataResult(
            original_title="Original tập 2",
            translated_title="Bản dịch mới không nên dùng",
            output_dir="/tmp/new-title",
            duration=125,
            thumbnail_path="/tmp/new-title/cover.jpg",
            raw_metadata={"id": "episode-2"},
        )


def _worker(redis: _FakeRedis) -> MetadataWorker:
    worker = MetadataWorker.__new__(MetadataWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._metadata = _MetadataAdapter()
    return worker


def test_metadata_worker_reuses_cached_series_title_when_enabled() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    asyncio.run(redis.hset(job_key("job-2"), mapping={
        "series_title_reuse": "true",
        "series_key": "playlist-1",
    }))
    asyncio.run(redis.hset("series_title:playlist-1", mapping={
        "translated_title": "Tên seri đã dịch",
    }))

    output = asyncio.run(worker.execute_stage(MetadataInput(
        job_id="job-2",
        video_url="https://example.com/video-2",
        cookie_path=None,
        profile_id=None,
        platform="youtube",
        profile_name="creator",
    )))

    assert output.original_title == "Original tập 2"
    assert output.translated_title == "Tên seri đã dịch"


def test_metadata_worker_caches_first_series_title_when_enabled() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    asyncio.run(redis.hset(job_key("job-1"), mapping={
        "series_title_reuse": "true",
        "series_key": "playlist-1",
    }))

    output = asyncio.run(worker.execute_stage(MetadataInput(
        job_id="job-1",
        video_url="https://example.com/video-1",
        cookie_path=None,
        profile_id=None,
        platform="youtube",
        profile_name="creator",
    )))
    cached = asyncio.run(redis.hgetall("series_title:playlist-1"))

    assert output.translated_title == "Bản dịch mới không nên dùng"
    assert cached[b"translated_title"] == "Bản dịch mới không nên dùng".encode()
