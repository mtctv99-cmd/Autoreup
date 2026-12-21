from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import active_jobs_key, chunk_key, inflight_key, job_key, pipeline_active_jobs_key
from sever.core.revisions import lease_context
from sever.core.url_utils import SourceType
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.job_init_worker import (
    DEFAULT_MAX_ACTIVE_PIPELINE_JOBS,
    JobInitInput,
    JobInitOutput,
    JobInitWorker,
)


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


@asynccontextmanager
async def owned_job_init(redis, job):
    lease = inflight_key('job_init', job)
    await redis.set(lease, json.dumps({'lease_token': 'fixture-owner'}), ex=60)
    ctx = lease_context.set((lease, 'fixture-owner'))
    try:
        yield
    finally:
        lease_context.reset(ctx)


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

    async with owned_job_init(redis, 'job-1'):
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


# ---------------------------------------------------------------------------
# Pipeline admission control tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_slot_claimed_on_video_job(monkeypatch) -> None:
    """Video job claims a slot in pipeline:active_jobs."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.hset(job_key("j1"), mapping={"status": JobStatus.PENDING.value})

    class _Bili:
        async def get_account_for_task(self, min_tier="guest"):
            return None

    monkeypatch.setattr("sever.workers.job_init_worker.BilibiliService", _Bili)

    async with owned_job_init(redis, 'j1'):
        await worker.execute_stage(
            JobInitInput(job_id="j1", job_data={"status": JobStatus.PENDING.value, "source_url": "https://yt.com/v1", "download_type": "video"})
        )
    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"j1" in members


@pytest.mark.asyncio
async def test_pipeline_blocks_at_capacity(monkeypatch) -> None:
    """job_init waits when pipeline:active_jobs already has MAX slots filled."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    worker._running = True
    # The test fills ten slots; pin the admission limit to ten instead of
    # depending on the host's runtime default.
    await redis.set("sv2:pipeline:max_active_jobs", "10")

    # Fill 10 active jobs
    for i in range(10):
        jid = f"a{i}"
        await redis.sadd(pipeline_active_jobs_key(), jid)
        await redis.hset(job_key(jid), mapping={"status": "running"})

    await redis.hset(job_key("j-wait"), mapping={"status": JobStatus.PENDING.value})

    class _Bili:
        async def get_account_for_task(self, min_tier="guest"):
            return None

    monkeypatch.setattr("sever.workers.job_init_worker.BilibiliService", _Bili)

    # After 2 sleep iterations, mark a0 completed so slot opens
    call_count = 0
    _real_sleep = asyncio.sleep

    async def _fake_sleep(secs):
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            await redis.hset(job_key("a0"), mapping={"status": "completed"})
        await _real_sleep(0)

    monkeypatch.setattr("sever.workers.job_init_worker.asyncio.sleep", _fake_sleep)

    async with owned_job_init(redis, 'j-wait'):
        output = await worker.execute_stage(
            JobInitInput(job_id="j-wait", job_data={"status": JobStatus.PENDING.value, "source_url": "https://yt.com/v2", "download_type": "video"})
        )
    assert output.job_id == "j-wait"
    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"j-wait" in members
    assert b"a0" not in members  # self-healing pruned completed job
    assert call_count >= 2


@pytest.mark.asyncio
async def test_self_healing_prunes_terminal_jobs(tmp_path) -> None:
    """_count_active_pipeline_jobs removes terminal and fully-done jobs."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    done_fc_video = tmp_path / "done-fc.mp4"
    done_fc_video.write_bytes(b"video")

    # Terminal job
    await redis.sadd(pipeline_active_jobs_key(), "dead")
    await redis.hset(job_key("dead"), mapping={"status": "failed"})

    # Orphan (no hash)
    await redis.sadd(pipeline_active_jobs_key(), "ghost")

    # All final_concat done
    await redis.sadd(pipeline_active_jobs_key(), "done-fc")
    await redis.hset(job_key("done-fc"), mapping={
        "status": "running",
        "target_languages": json.dumps(["vi"]),
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(done_fc_video),
    })

    # Truly active
    await redis.sadd(pipeline_active_jobs_key(), "alive")
    await redis.hset(job_key("alive"), mapping={"status": "running"})

    # Interrupted job
    await redis.sadd(pipeline_active_jobs_key(), "interrupted-job")
    await redis.hset(job_key("interrupted-job"), mapping={"status": "interrupted"})

    # Timed out stale job (> timeout)
    await redis.sadd(pipeline_active_jobs_key(), "stale-job")
    await redis.hset(job_key("stale-job"), mapping={
        "status": "running",
        "updated_at": "2020-01-01T00:00:00+00:00",
    })

    count = await worker._count_active_pipeline_jobs()
    assert count == 1
    members = await redis.smembers(pipeline_active_jobs_key())
    assert members == {b"alive"}


@pytest.mark.asyncio
async def test_count_active_pipeline_jobs_keeps_slot_when_suffix_language_pending(tmp_path) -> None:
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    vi_final = tmp_path / "vi.mp4"
    vi_final.write_bytes(b"video")
    await redis.sadd(pipeline_active_jobs_key(), "multi")
    await redis.hset(job_key("multi"), mapping={
        "status": "running",
        "target_languages": json.dumps(["vi", "th"]),
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(vi_final),
        "final_concat_state:th": StageState.PENDING.value,
    })

    assert await worker._count_active_pipeline_jobs() == 1
    assert b"multi" in await redis.smembers(pipeline_active_jobs_key())


@pytest.mark.asyncio
async def test_smart_routing_queues_missing_suffix_publish_without_completing_job(tmp_path) -> None:
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    vi_final = tmp_path / "vi.mp4"
    vi_final.write_bytes(b"video")
    th_final = tmp_path / "th.mp4"
    th_final.write_bytes(b"video")

    await redis.sadd(pipeline_active_jobs_key(), "multi-publish")
    await redis.sadd(active_jobs_key(), "multi-publish")
    await redis.hset(job_key("multi-publish"), mapping={
        "status": JobStatus.RUNNING.value,
        "target_languages": json.dumps(["vi", "th"]),
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(vi_final),
        "final_concat_state:th": StageState.DONE.value,
        "final_video_path:th": str(th_final),
        "publish_state": StageState.DONE.value,
        "publish_state:th": StageState.PENDING.value,
    })

    await worker._route_video_job("multi-publish")

    stored = await redis.hgetall(job_key("multi-publish"))
    assert stored[b"status"] == JobStatus.RUNNING.value.encode()
    assert stored[b"publish_state:th"] == StageState.RETRY_SCHEDULED.value.encode()
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:publish", 0, -1)]
    assert any(item.get("language") == "th" for item in queued)
    assert b"multi-publish" in await redis.smembers(active_jobs_key())


@pytest.mark.asyncio
async def test_smart_routing_reuses_cached_audio_chunks_without_requeue(tmp_path) -> None:
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video" * 1000)
    await redis.hset(job_key("cached-job"), mapping={
        "status": JobStatus.RUNNING.value,
        "title": "cached chunks test",
        "video_path": str(video),
        "metadata_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "subtitle_erase_skipped": "true",
        "subtitle_erase_reason": "remove_sub_disabled",
        "audio_chunk_state": StageState.FAILED.value,
        "translate_state": StageState.PENDING.value,
        "num_chunks": "2",
        "target_languages": '["vi"]',
    })
    for index in range(2):
        audio = tmp_path / f"audio_chunk_{index}.wav"
        audio.write_bytes(b"audio")
        await redis.hset(chunk_key("cached-job", index), mapping={
            "audio_segment_path": str(audio),
            "stt_state": StageState.PENDING.value,
        })

    await worker._route_video_job("cached-job")

    stored = await redis.hgetall(job_key("cached-job"))
    assert stored[b"audio_chunk_state"] == StageState.DONE.value.encode()
    assert await redis.lrange("queue:audio_chunk", 0, -1) == []
    queued_stt = [json.loads(item.decode()) for item in await redis.lrange("queue:stt", 0, -1)]
    assert sorted(item["chunk_index"] for item in queued_stt) == [0, 1]


@pytest.mark.asyncio
async def test_smart_routing_routes_missing_suffix_language_without_completing_job(tmp_path) -> None:
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    vi_final = tmp_path / "vi.mp4"
    vi_final.write_bytes(b"video")
    overlay = tmp_path / "chunk_0_th.mp4"
    overlay.write_bytes(b"video")
    chunk_video = tmp_path / "chunk_0.mp4"
    chunk_video.write_bytes(b"video")

    await redis.sadd(pipeline_active_jobs_key(), "multi-route")
    await redis.sadd(active_jobs_key(), "multi-route")
    await redis.hset(job_key("multi-route"), mapping={
        "status": JobStatus.RUNNING.value,
        "target_languages": json.dumps(["vi", "th"]),
        "title": "multi language test",
        "video_path": str(chunk_video),
        "metadata_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(vi_final),
        "publish_state": StageState.DONE.value,
        "num_chunks": "1",
    })
    await redis.hset("job:multi-route:chunk:0", mapping={
        "video_chunk_path": str(chunk_video),
        "total_segments": "0",
        "translate_state:th": StageState.DONE.value,
        "overlay_chunk_state:th": StageState.DONE.value,
        "overlay_chunk_path:th": str(overlay),
    })

    await worker._route_video_job("multi-route")

    stored = await redis.hgetall(job_key("multi-route"))
    assert stored[b"status"] == JobStatus.RUNNING.value.encode()
    assert stored[b"final_concat_state:th"] == StageState.RETRY_SCHEDULED.value.encode()
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:final_concat", 0, -1)]
    assert any(item.get("language") == "th" for item in queued)
    assert b"multi-route" in await redis.smembers(pipeline_active_jobs_key())


@pytest.mark.asyncio
async def test_get_max_active_jobs_redis_override() -> None:
    """Redis key sv2:pipeline:max_active_jobs overrides default."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.set("sv2:pipeline:max_active_jobs", "5")
    assert await worker._get_max_active_jobs() == 5


@pytest.mark.asyncio
async def test_get_max_active_jobs_env_override(monkeypatch) -> None:
    """Env var SEVER_MAX_ACTIVE_PIPELINE_JOBS used when no Redis key."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    monkeypatch.setenv("SEVER_MAX_ACTIVE_PIPELINE_JOBS", "7")
    assert await worker._get_max_active_jobs() == 7


@pytest.mark.asyncio
async def test_get_max_active_jobs_default() -> None:
    """Falls back to the production default pipeline cap."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    assert await worker._get_max_active_jobs() == DEFAULT_MAX_ACTIVE_PIPELINE_JOBS


@pytest.mark.asyncio
async def test_playlist_job_does_not_claim_pipeline_slot(monkeypatch) -> None:
    """Playlist jobs skip pipeline admission — no slot claimed."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.hset(job_key("p1"), mapping={"job_init_state": StageState.RUNNING.value})

    add_playlist = AsyncMock()

    class _WS:
        def __init__(self, redis):
            pass
        async def add_playlist(self, request):
            await add_playlist(request)

    monkeypatch.setattr("sever.services.watcher.WatcherService", _WS)

    await worker.execute_stage(
        JobInitInput(job_id="p1", job_data={"status": JobStatus.RUNNING.value, "source_url": "https://x.com/pl", "download_type": "playlist"})
    )
    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"p1" not in members


@pytest.mark.asyncio
async def test_job_init_backpressure_waits_when_overlay_queue_saturated(monkeypatch) -> None:
    """When queue:overlay_chunk is saturated, job_init waits and does not claim immediately."""
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    monkeypatch.setenv("SEVER_MAX_OVERLAY_QUEUE_DEPTH", "10")

    # Fill overlay_chunk queue to 10
    for i in range(10):
        await redis.rpush("queue:overlay_chunk", json.dumps({"chunk": i}))

    # Set up sleep to pop from queue so loop exits on second check
    orig_sleep = asyncio.sleep
    call_count = 0
    async def fake_sleep(dur):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Drain queue below threshold
            await redis.delete("queue:overlay_chunk")
        await orig_sleep(0.01)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    await redis.hset(job_key("job-backpressure"), mapping={"status": "pending"})
    async with owned_job_init(redis, 'job-backpressure'):
        assert await worker._wait_and_claim_pipeline_slot("job-backpressure")
    assert call_count >= 1
    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"job-backpressure" in members


@pytest.mark.asyncio
async def test_concurrent_job_init_claims_respect_pipeline_limit(monkeypatch):
    redis = _FakeRedis()
    first = _worker_without_init(redis)
    second = _worker_without_init(redis)
    await redis.set("sv2:pipeline:max_active_jobs", "1")
    for job in ("first", "second"):
        await redis.hset(job_key(job), mapping={"status": "pending"})
    counts = 0
    both_counted = asyncio.Event()

    async def count():
        nonlocal counts
        counts += 1
        if counts == 2:
            both_counted.set()
        await both_counted.wait()
        return 0

    for worker in (first, second):
        worker._count_active_pipeline_jobs = count

    async def stop_waiting(_):
        first._running = second._running = False

    monkeypatch.setattr("sever.workers.job_init_worker.asyncio.sleep", stop_waiting)
    async def claim(worker, job):
        async with owned_job_init(redis, job):
            return await worker._wait_and_claim_pipeline_slot(job)

    assert sum(await asyncio.gather(claim(first, 'first'), claim(second, 'second'))) == 1
    assert len(await redis.smembers(pipeline_active_jobs_key())) == 1


@pytest.mark.asyncio
async def test_redis_lease_lookup_failure_does_not_release_parked_slot():
    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.sadd(pipeline_active_jobs_key(), "job")
    await redis.hset(job_key("job"), mapping={"status": "running", "translate_state": "failed"})
    redis.scan = AsyncMock(side_effect=ConnectionError("Redis unavailable"))
    assert await worker._count_active_pipeline_jobs() == 1
    assert await redis.smembers(pipeline_active_jobs_key()) == {b"job"}


@pytest.mark.asyncio
async def test_count_active_pipeline_jobs_releases_terminal_failed_and_cooldown_slots() -> None:
    import time

    redis = _FakeRedis()
    worker = _worker_without_init(redis)
    await redis.sadd(pipeline_active_jobs_key(), "j-term", "j-fail", "j-cool", "j-live")
    await redis.hset(job_key("j-term"), mapping={"status": "running", "recovery_terminal": "true"})
    await redis.hset(job_key("j-fail"), mapping={"status": "running", "translate_state": "failed"})
    await redis.hset(job_key("j-cool"), mapping={"status": "running", "download_state": "retry_scheduled", "stage_retry_at": str(time.time() + 120)})
    await redis.hset(job_key("j-live"), mapping={"status": "running", "download_state": "running"})

    count = await worker._count_active_pipeline_jobs()
    assert count == 1
    assert await redis.smembers(pipeline_active_jobs_key()) == {b"j-live"}
