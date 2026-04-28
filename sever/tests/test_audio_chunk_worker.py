from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key
from sever.services.audio_chunk_service import AudioChunkService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.audio_chunk_worker import AudioChunkWorker


class _Chunker:
    async def split_into_chunks(self, stage_input):
        return type(
            "Result",
            (),
            {
                "num_chunks": 1,
                "chunk_paths": ["/tmp/chunk0.wav"],
                "split_points": [0.0, 5.0],
            },
        )()


def _worker(redis: _FakeRedis) -> AudioChunkWorker:
    worker = AudioChunkWorker.__new__(AudioChunkWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._inflight = type("Inflight", (), {"claim": AsyncMock(return_value=True), "release": AsyncMock()})()
    worker._metrics = type(
        "Metrics",
        (),
        {"record_stage_duration": AsyncMock(), "record_stage_error": AsyncMock()},
    )()
    worker._event_emitter = None
    worker._adapter = _Chunker()
    worker.stage = "audio_chunk"
    worker.worker_id = "audio-test"
    worker._inflight_ttl = 60
    return worker


@pytest.mark.asyncio
async def test_persist_chunks_leaves_audio_chunk_lifecycle_to_stage_worker_base() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"audio_chunk_state": StageState.RUNNING.value})
    service = AudioChunkService(blackboard=BlackboardClient(redis))

    await service.persist_chunks(
        job_id="job-1",
        num_chunks=1,
        chunk_paths=["/tmp/chunk0.wav"],
        split_points=[0.0, 5.0],
    )

    stored = await redis.hgetall(job_key("job-1"))
    assert stored[b"audio_chunk_state"] == StageState.RUNNING.value.encode()


@pytest.mark.asyncio
async def test_persist_chunks_initializes_all_chunk_stage_states() -> None:
    redis = _FakeRedis()
    service = AudioChunkService(blackboard=BlackboardClient(redis))

    await service.persist_chunks(
        job_id="job-1",
        num_chunks=1,
        chunk_paths=["/tmp/chunk0.wav"],
        split_points=[0.0, 5.0],
    )

    stored = await redis.hgetall(chunk_key("job-1", 0))
    assert stored[b"audio_segment_path"] == b"/tmp/chunk0.wav"
    assert stored[b"stt_state"] == StageState.PENDING.value.encode()
    assert stored[b"translate_state"] == StageState.PENDING.value.encode()
    assert stored[b"video_clip_state"] == StageState.PENDING.value.encode()


@pytest.mark.asyncio
async def test_audio_chunk_process_item_marks_stage_done_after_persisting_chunks() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "audio_chunk_state": StageState.PENDING.value,
            "video_path": "/tmp/video.mp4",
            "output_dir": "/tmp/out",
        },
    )

    await worker._process_item({"job_id": "job-1", "item_id": "job-1"})

    job = await redis.hgetall(job_key("job-1"))
    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert job[b"audio_chunk_state"] == StageState.DONE.value.encode()
    assert job[b"num_chunks"] == b"1"
    assert chunk[b"audio_segment_path"] == b"/tmp/chunk0.wav"
    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:stt",
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0"},
    )
