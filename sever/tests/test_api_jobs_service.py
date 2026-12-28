from __future__ import annotations

import json
import asyncio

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
async def test_create_job_payload_preserves_pipeline_config_fields(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from sever.services import subtitle_policy
    monkeypatch.setattr(subtitle_policy, "get_upload_target", AsyncMock(return_value={"platform": "facebook"}))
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


@pytest.mark.asyncio
async def test_concurrent_mixed_policy_requests_share_reserved_pair(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from sever.services import subtitle_policy

    async def target_for(channel):
        return {"platform": "youtube" if channel.startswith("yt") else "facebook"}

    monkeypatch.setattr(subtitle_policy, "get_upload_target", AsyncMock(side_effect=target_for))
    redis = _FakeRedis()
    args = dict(
        source_url="https://example.com/concurrent-policy-pair",
        title="Mixed upload",
        target_channels=["yt-main", "fb-main"],
    )

    first, second = await asyncio.gather(
        create_job_payload(redis, **args),
        create_job_payload(redis, **args),
    )

    assert first["job_ids"] == second["job_ids"]
    assert len(first["job_ids"]) == 2
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert sorted(item["job_id"] for item in queued) == sorted(first["job_ids"])
    assert len(queued) == 2


@pytest.mark.asyncio
async def test_manual_policy_reservation_rejects_changed_targets(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from sever.services import subtitle_policy

    monkeypatch.setattr(
        subtitle_policy,
        "get_upload_target",
        AsyncMock(side_effect=lambda channel: {"platform": "youtube" if channel.startswith("yt") else "facebook"}),
    )
    redis = _FakeRedis()
    original = await create_job_payload(
        redis,
        source_url="https://example.com/policy-target-conflict",
        title="Original",
        target_channels=["yt-main", "fb-main"],
    )

    with pytest.raises(ValueError, match="different destinations"):
        await create_job_payload(
            redis,
            source_url="https://example.com/policy-target-conflict",
            title="Changed destinations",
            target_channels=["yt-main", "fb-secondary"],
        )

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert sorted(item["job_id"] for item in queued) == sorted(original["job_ids"])
    assert len(queued) == 2


@pytest.mark.asyncio
async def test_manual_policy_pair_retry_fills_second_lane_after_enqueue_failure(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from sever.services import subtitle_policy, watcher_job_queue

    monkeypatch.setattr(
        subtitle_policy,
        "get_upload_target",
        AsyncMock(side_effect=lambda channel: {"platform": "youtube" if channel.startswith("yt") else "facebook"}),
    )
    real_enqueue = watcher_job_queue.enqueue_job_init_once
    attempted = set()

    async def fail_second_once(redis, job_id):
        if job_id not in attempted:
            attempted.add(job_id)
            if len(attempted) == 2:
                raise RuntimeError("simulated second lane enqueue failure")
        return await real_enqueue(redis, job_id)

    monkeypatch.setattr(watcher_job_queue, "enqueue_job_init_once", fail_second_once)
    redis = _FakeRedis()
    args = dict(
        source_url="https://example.com/pair-enqueue-retry",
        title="Retry pair",
        target_channels=["yt-main", "fb-main"],
    )

    with pytest.raises(RuntimeError, match="second lane"):
        await create_job_payload(redis, **args)
    first_queue = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert len(first_queue) == 1
    first_ids = {item["job_id"] for item in first_queue}

    retried = await create_job_payload(redis, **args)

    assert len(retried["job_ids"]) == 2
    assert first_ids.issubset(set(retried["job_ids"]))
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert sorted(item["job_id"] for item in queued) == sorted(retried["job_ids"])
    assert len(queued) == 2
