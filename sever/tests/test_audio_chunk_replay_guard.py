from unittest.mock import AsyncMock

import pytest

from sever.services.audio_chunk_service import AudioChunkService
from sever.workers.audio_chunk_worker import AudioChunkInput, AudioChunkWorker


def blackboard(job=None, chunk=None):
    return type("Blackboard", (), {
        "get_job_fields": AsyncMock(return_value=job or {}),
        "get_chunk_fields": AsyncMock(return_value=chunk or {}),
        "set_job_fields": AsyncMock(),
        "set_chunk_fields": AsyncMock(),
    })()


@pytest.mark.asyncio
@pytest.mark.parametrize("job,chunk", [
    ({"num_chunks": "55"}, {}),
    ({"status": "running"}, {"stt_state": "done", "segments": "[cached]", "translate_state:km": "done"}),
    ({"num_chunks": "invalid"}, {}),
    ({"num_chunks": "-1"}, {}),
    ({"recovery_terminal": "true"}, {}),
])
async def test_split_guard_holds_cached_or_uncertain_job_before_media_mutation(job, chunk):
    bb = blackboard(job, chunk)
    service = AudioChunkService(bb)
    with pytest.raises(RuntimeError, match="cached_downstream_review"):
        await service.assert_split_safe("job-1")
    bb.set_chunk_fields.assert_not_awaited()
    if job.get("recovery_terminal") == "true":
        bb.set_job_fields.assert_not_awaited()
        return
    bb.set_job_fields.assert_awaited_once()
    fields = bb.set_job_fields.await_args.args[1]
    assert fields["recovery_terminal"] == "true"
    assert fields["recovery_terminal_stage"] == "audio_chunk"
    assert "num_chunks" not in fields
    assert "status" not in fields


@pytest.mark.asyncio
async def test_split_guard_allows_new_job_without_mutating_state():
    bb = blackboard({"num_chunks": "0"})
    await AudioChunkService(bb).assert_split_safe("new-job")
    bb.set_job_fields.assert_not_awaited()
    bb.set_chunk_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_blocks_replay_before_adapter_writes_any_files():
    worker = AudioChunkWorker.__new__(AudioChunkWorker)
    worker._blackboard = blackboard({"num_chunks": "55"})
    worker._adapter = type("Adapter", (), {"split_into_chunks": AsyncMock()})()
    stage_input = AudioChunkInput("job-1", "/source.mp4", None, "/preserved")
    with pytest.raises(RuntimeError, match="cached_downstream_review"):
        await worker.execute_stage(stage_input)
    worker._adapter.split_into_chunks.assert_not_awaited()


@pytest.mark.asyncio
async def test_persistence_rechecks_before_changing_parent_count_or_existing_chunks():
    bb = blackboard({"num_chunks": "55"})
    with pytest.raises(RuntimeError, match="cached_downstream_review"):
        await AudioChunkService(bb).persist_chunks("job-1", 1, ["/new.wav"], [0.0, 5.0], ["/new.mp4"])
    bb.set_chunk_fields.assert_not_awaited()
    assert len(bb.set_job_fields.await_args_list) == 1
    assert "num_chunks" not in bb.set_job_fields.await_args.args[1]


@pytest.mark.asyncio
async def test_store_read_failure_never_allows_adapter_run():
    worker = AudioChunkWorker.__new__(AudioChunkWorker)
    worker._blackboard = blackboard()
    worker._blackboard.get_job_fields.side_effect = OSError("read unavailable")
    worker._adapter = type("Adapter", (), {"split_into_chunks": AsyncMock()})()
    with pytest.raises(OSError):
        await worker.execute_stage(AudioChunkInput("job-1", "/source.mp4", None, "/out"))
    worker._adapter.split_into_chunks.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_parent_is_rejected_without_creating_hold_hash():
    bb = blackboard()
    with pytest.raises(RuntimeError, match="parent missing"):
        await AudioChunkService(bb).assert_split_safe("deleted-job")
    bb.set_job_fields.assert_not_awaited()
    bb.set_chunk_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_worker_lifecycle_parks_cache_without_retries_or_requeue():
    from sever.core.keys import chunk_key, job_key
    from sever.tests.test_audio_chunk_worker import _worker
    from sever.tests.test_blackboard import _FakeRedis

    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={
        "status": "running", "audio_chunk_state": "pending", "num_chunks": "55",
        "retry_count": "1008", "audio_chunk_retry_count": "17",
        "video_path": "/source.mp4", "output_dir": "/preserved",
    })
    await redis.hset(chunk_key("job-1", 0), mapping={
        "stt_state": "done", "segments": "[original]", "translate_state:km": "done",
    })
    before_chunk = await redis.hgetall(chunk_key("job-1", 0))
    worker = _worker(redis)
    worker._adapter = type("Adapter", (), {"split_into_chunks": AsyncMock()})()
    await worker._process_item({"job_id": "job-1", "item_id": "job-1"})
    after = await redis.hgetall(job_key("job-1"))
    assert after[b"audio_chunk_state"] == b"failed"
    assert after[b"recovery_terminal"] == b"true"
    assert after[b"retry_count"] == b"1008"
    assert after[b"audio_chunk_retry_count"] == b"17"
    assert after[b"status"] == b"running"
    assert await redis.hgetall(chunk_key("job-1", 0)) == before_chunk
    worker._adapter.split_into_chunks.assert_not_awaited()
    worker._queue_consumer.enqueue.assert_not_awaited()
    worker._inflight.release.assert_awaited_once_with("audio_chunk", "job-1")
