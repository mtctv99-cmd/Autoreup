from __future__ import annotations

import json

import pytest

from sever.core.enums import JobStatus, StageState
from sever.core.keys import chunk_key, job_key, queue_key, segment_key
from sever.recovery.models import QueueState
from sever.startup.resume import _mark_resumed_segment, startup_resume
from sever.tests.test_blackboard import _FakeRedis


async def _register_job(redis: _FakeRedis, job_id: str = "job-1") -> None:
    await redis.sadd("jobs:all", job_id)
    await redis.sadd("jobs:active", job_id)


@pytest.mark.asyncio
async def test_startup_resume_skips_orphan_job_hashes() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("orphan-1"), mapping={"status": "running", "metadata_state": "running"})
    await redis.hset(chunk_key("orphan-1", 0), mapping={"stt_state": "running"})
    await redis.hset(segment_key("orphan-1", 0, 1), mapping={"tts_state": "running"})

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 3}
    assert await redis.llen(queue_key("metadata")) == 0
    assert await redis.llen(queue_key("stt")) == 0
    assert await redis.llen(queue_key("tts")) == 0


@pytest.mark.asyncio
async def test_startup_resume_requeues_job_scope_stage() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(key, mapping={"status": "running", "metadata_state": "running"})

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == "retry_scheduled"
    assert (await redis.hget(key, "status")).decode() == "interrupted"
    queued = [item.decode() for item in await redis.lrange(queue_key("metadata"), 0, -1)]
    assert [json.loads(item) for item in queued] == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_recovers_nonterminal_jobs_all_job_missing_from_active() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.sadd("jobs:all", "job-1")
    await redis.hset(key, mapping={"status": "running", "metadata_state": "running"})

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.RETRY_SCHEDULED.value


@pytest.mark.asyncio
async def test_startup_resume_skips_retry_scheduled_item_already_in_queue() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    await redis.hset(
        key,
        mapping={
            "tts_state": StageState.RETRY_SCHEDULED.value,
            "queue_state": QueueState.QUEUED.value,
        },
    )
    await redis.rpush(
        queue_key("tts"),
        json.dumps({"job_id": "job-1", "item_id": key, "chunk_index": 0, "segment_index": 1}),
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 0}
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("tts"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": key, "chunk_index": 0, "segment_index": 1}]


@pytest.mark.asyncio
async def test_startup_resume_concurrent_caller_skipped_by_lock() -> None:
    """A second concurrent startup_resume must not requeue the same items twice."""
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "running", "metadata_state": "running"})
    await _register_job(redis)

    # First caller acquires the lock and runs the pass.
    result1 = await startup_resume(redis, event_emitter=None)
    assert result1["resumed_items"] == 1

    # Lock released — a later pass still works.
    result2 = await startup_resume(redis, event_emitter=None)
    assert result2["resumed_items"] == 0

@pytest.mark.asyncio
async def test_startup_resume_requeues_chunk_scope_stage() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    key = chunk_key("job-1", 0)
    await redis.hset(key, mapping={"stt_state": "running"})

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "stt_state")).decode() == "retry_scheduled"
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    assert await redis.llen(queue_key("stt")) == 0
    queued = [item.decode() for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert [json.loads(item) for item in queued] == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_requeues_segment_scope_stage() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    key = segment_key("job-1", 0, 1)
    await redis.hset(key, mapping={"tts_state": "running"})

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "tts_state")).decode() == "retry_scheduled"
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    assert await redis.llen(queue_key("tts")) == 0
    queued = [item.decode() for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert [json.loads(item) for item in queued] == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_download_running_with_existing_video_queues_watermark(tmp_path) -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "download_state": StageState.RUNNING.value,
            "video_path": str(video_path),
        },
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "download_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert await redis.llen(queue_key("download")) == 0
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("watermark"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_download_running_missing_video_queues_download(tmp_path) -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "download_state": StageState.RUNNING.value,
            "video_path": str(tmp_path / "missing.mp4"),
        },
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert await redis.llen(queue_key("audio_chunk")) == 0
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_chunk_running_with_existing_video_requeues_watermark(tmp_path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={"status": JobStatus.RUNNING.value, "video_path": str(video_path)},
    )
    key = chunk_key("job-1", 0)
    await redis.hset(key, mapping={"stt_state": StageState.RUNNING.value})

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "stt_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert await redis.llen(queue_key("stt")) == 1
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("stt"), 0, -1)]
    assert queued == [{"job_id": "job-1", "chunk_index": 0, "item_id": "job:job-1:chunk:0"}]
    assert await redis.llen(queue_key("watermark")) == 0


@pytest.mark.asyncio
async def test_startup_resume_segment_running_missing_video_requeues_download() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={"status": JobStatus.RUNNING.value, "video_path": "/tmp/missing-source.mp4"},
    )
    key = segment_key("job-1", 0, 1)
    await redis.hset(key, mapping={"tts_state": StageState.RUNNING.value})

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "tts_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert await redis.llen(queue_key("tts")) == 0
    queued = [json.loads(item.decode()) for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_is_idempotent_for_retry_scheduled_segments() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    key = segment_key("job-1", 0, 1)
    await redis.hset(
        key,
        mapping={
            "tts_state": StageState.RETRY_SCHEDULED.value,
            "queue_state": QueueState.QUEUED.value,
        },
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    # Classifier sees retry_scheduled + queue_state=queued + item missing from queue
    # → REQUEUE_SAME_STAGE. The resume handler runs and may redirect via
    # choose_artifact_resume_target (e.g. to download if video_path missing).
    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}


@pytest.mark.asyncio
async def test_mark_resumed_segment_tolerates_already_retry_scheduled_state() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(key, mapping={"tts_state": StageState.RETRY_SCHEDULED.value})

    await _mark_resumed_segment(redis, "tts", job_id="job-1", chunk_index=0, segment_index=1)

    assert (await redis.hget(key, "tts_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_startup_resume_skips_items_with_live_inflight() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )
    await redis.set("inflight:metadata:job-1", "1")

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.RUNNING.value


@pytest.mark.asyncio
async def test_startup_resume_preserves_terminal_job_status() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.CANCELLED.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    # Terminal jobs are skipped by the classifier — no resume, no requeue.
    assert result == {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "status")).decode() == JobStatus.CANCELLED.value
    # metadata_state remains running because the classifier skips terminal jobs
    # (the job is already terminal, recovery does not touch it)


@pytest.mark.asyncio
async def test_startup_resume_preserves_non_running_retry_job_status() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.WAITING_RETRY.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(key, "status")).decode() == JobStatus.WAITING_RETRY.value


@pytest.mark.asyncio
async def test_startup_resume_uses_declared_status_and_stage_values() -> None:
    redis = _FakeRedis()
    job = job_key("job-1")
    chunk = chunk_key("job-1", 0)
    segment = segment_key("job-1", 0, 1)
    await redis.hset(
        job,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.RUNNING.value,
        },
    )
    await redis.hset(chunk, mapping={"stt_state": StageState.RUNNING.value})
    await redis.hset(segment, mapping={"tts_state": StageState.RUNNING.value})

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 3, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(job, "status")).decode() == JobStatus.INTERRUPTED.value
    assert (await redis.hget(job, "metadata_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(chunk, "stt_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(segment, "tts_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(chunk, "queue_state")).decode() == QueueState.QUEUED.value
    assert (await redis.hget(segment, "queue_state")).decode() == QueueState.QUEUED.value

    metadata_items = [json.loads(item.decode()) for item in await redis.lrange(queue_key("metadata"), 0, -1)]
    stt_items = [json.loads(item.decode()) for item in await redis.lrange(queue_key("stt"), 0, -1)]
    tts_items = [json.loads(item.decode()) for item in await redis.lrange(queue_key("tts"), 0, -1)]
    download_items = [json.loads(item.decode()) for item in await redis.lrange(queue_key("download"), 0, -1)]
    assert metadata_items == [{"job_id": "job-1", "item_id": "job-1"}]
    assert stt_items == []
    assert tts_items == []
    assert download_items == [{"job_id": "job-1", "item_id": "job-1"}]


@pytest.mark.asyncio
async def test_startup_resume_skips_invalid_running_to_retry_transition() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.DONE.value,
        },
    )

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == StageState.DONE.value
    assert await redis.llen(queue_key("metadata")) == 0
    assert (await redis.hget(key, "status")).decode() == JobStatus.RUNNING.value


@pytest.mark.asyncio
async def test_startup_resume_skips_non_hash_job_pattern_matches() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(key, mapping={"status": "running", "metadata_state": "running"})
    await redis.rpush(f"{key}:audit", "not-a-job-hash")

    await _register_job(redis)
    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 1, "failed_items": 0, "skipped_orphan_items": 0}
    assert (await redis.hget(key, "metadata_state")).decode() == "retry_scheduled"


@pytest.mark.asyncio
async def test_startup_resume_heals_corrupt_done_status_and_skips_resume() -> None:
    """A corrupt 'done' status on a finished upload job is healed, not resumed.

    Mirrors the recovery self-heal: an upload-queued job whose status field was
    corrupted to the StageState value "done" must be repaired to the terminal
    ready_for_upload (so the upload_queue worker owns it) and treated as
    non-resumable, not requeued back into the pipeline.
    """
    redis = _FakeRedis()
    key = job_key("job-corrupt")
    await redis.sadd("jobs:all", "job-corrupt")
    await redis.hset(
        key,
        mapping={
            "status": "done",  # corrupt: StageState value in JobStatus field
            "publish_state": StageState.DONE.value,
            "final_video_path": "/out/final.mp4",
            "queued_for_upload": "true",
            "metadata_state": StageState.DONE.value,
        },
    )

    result = await startup_resume(redis, event_emitter=None)

    assert result == {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 1}
    assert (await redis.hget(key, "status")).decode() == JobStatus.READY_FOR_UPLOAD.value
    assert not await redis.sismember("jobs:active", "job-corrupt")
