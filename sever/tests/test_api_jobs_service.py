from __future__ import annotations

import json

import pytest

from sever.api.services.jobs import build_create_job_fields, create_job_payload
from sever.tests.test_blackboard import _FakeRedis


def test_build_create_job_fields_sets_video_url_alias() -> None:
    fields = build_create_job_fields(
        source_url="https://example.com/a",
        title="A",
        now="2026-04-27T00:00:00+00:00",
    )

    assert fields["source_url"] == "https://example.com/a"
    assert fields["video_url"] == "https://example.com/a"


@pytest.mark.asyncio
async def test_create_job_payload_enqueues_job_init() -> None:
    redis = _FakeRedis()

    payload = await create_job_payload(
        redis,
        source_url="https://example.com/a",
        title="A",
    )

    job_id = str(payload["job_id"])
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert queued == [{"job_id": job_id, "item_id": job_id}]
    assert await redis.sismember("jobs:all", job_id)


@pytest.mark.asyncio
async def test_create_job_payload_preserves_pipeline_config_fields() -> None:
    redis = _FakeRedis()

    payload = await create_job_payload(
        redis,
        source_url="https://example.com/a",
        title="A",
        download_type="video",
        render_profile_id="fast-cpu",
        voice_id="vi_female_1",
        target_channels=["yt-main", "tt-main"],
        upload_immediately=True,
        series_title_reuse=True,
    )

    job = await redis.hgetall(f"job:{payload['job_id']}")
    assert job[b"download_type"] == b"video"
    assert job[b"render_profile_id"] == b"fast-cpu"
    assert job[b"voice_id"] == b"vi_female_1"
    assert json.loads(job[b"target_channels"].decode()) == ["yt-main", "tt-main"]
    assert job[b"upload_immediately"] == b"true"
    assert job[b"series_title_reuse"] == b"true"


@pytest.mark.asyncio
async def test_create_job_payload_deduplicates_concurrent_active_source_url() -> None:
    redis = _FakeRedis()

    first = await create_job_payload(redis, source_url="https://example.com/unique_v1", title="First")
    second = await create_job_payload(redis, source_url="https://example.com/unique_v1", title="Second")

    assert first["job_id"] == second["job_id"]
    # Verify only one job was created and enqueued
    queued = await redis.lrange("queue:job_init", 0, -1)
    assert len(queued) == 1
