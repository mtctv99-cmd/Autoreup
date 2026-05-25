from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.overlay_chunk_worker import OverlayChunkOutput, OverlayChunkWorker


def _worker(redis: _FakeRedis) -> OverlayChunkWorker:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._inflight = type("Inflight", (), {"claim": AsyncMock(return_value=True), "release": AsyncMock()})()
    worker._metrics = type("Metrics", (), {"record_stage_duration": AsyncMock(), "record_stage_error": AsyncMock()})()
    worker._heartbeat = AsyncMock()
    worker._event_emitter = None
    worker.stage = "overlay_chunk"
    worker.queue_name = "queue:overlay_chunk"
    worker.worker_id = "overlay-chunk-test"
    worker._inflight_ttl = 60
    return worker


@pytest.mark.asyncio
async def test_overlay_chunk_loads_relative_segments(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video = tmp_path / "chunk.mp4"
    audio = tmp_path / "seg.mp3"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "render_profile_id": "0"})
    await redis.hset(
        chunk_key("job-1", 2),
        mapping={
            "video_chunk_path": str(video),
            "chunk_start_ms": "10000.0",
            "chunk_duration_ms": "5000.0",
            "total_segments": "1",
        },
    )
    await redis.hset(
        segment_key("job-1", 2, 0),
        mapping={
            "start_ms": "11000.0",
            "end_ms": "12000.0",
            "audio_path": str(audio),
            "tts_duration_ms": "700.0",
            "translated": "xin chào",
        },
    )

    stage_input = await _worker(redis).load_input({"job_id": "job-1", "chunk_index": 2, "item_id": "job-1:chunk:2"})

    assert stage_input.segments[0]["abs_start_ms"] == 1000.0
    assert stage_input.segments[0]["abs_end_ms"] == 2000.0
    assert stage_input.output_path.endswith("overlay_chunks/chunk_0002.mp4")


@pytest.mark.asyncio
async def test_overlay_chunk_loads_relative_segments_actual(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video = tmp_path / "chunk.mp4"
    audio = tmp_path / "seg.mp3"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "render_profile_id": "0"})
    await redis.hset(
        chunk_key("job-1", 2),
        mapping={
            "video_chunk_path": str(video),
            "chunk_start_ms": "2000.0",
            "chunk_duration_ms": "10000.0",
            "total_segments": "1",
        },
    )
    # This represents the actual pipeline output: relative start and end under "start" and "end" keys,
    # where relative start_ms (5000.0) is greater than chunk_start_ms (2000.0).
    await redis.hset(
        segment_key("job-1", 2, 0),
        mapping={
            "start": "5.0",
            "end": "6.0",
            "audio_path": str(audio),
            "tts_duration_ms": "700.0",
            "translated": "xin chào",
        },
    )

    stage_input = await _worker(redis).load_input({"job_id": "job-1", "chunk_index": 2, "item_id": "job-1:chunk:2"})

    assert stage_input.segments[0]["abs_start_ms"] == 5000.0
    assert stage_input.segments[0]["abs_end_ms"] == 6000.0


@pytest.mark.asyncio
async def test_overlay_chunk_emits_final_concat_when_all_chunks_ready(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    output0 = tmp_path / "chunk0.mp4"
    output1 = tmp_path / "chunk1.mp4"
    output0.write_bytes(b"video")
    output1.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"num_chunks": "2"})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"overlay_chunk_state": StageState.DONE.value, "overlay_chunk_path": str(output0)},
    )
    await redis.hset(
        chunk_key("job-1", 1),
        mapping={"overlay_chunk_state": StageState.DONE.value, "overlay_chunk_path": str(output1)},
    )

    await worker.emit_next(OverlayChunkOutput("job-1", 1, str(output1), 1000.0))

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:final_concat",
        {"job_id": "job-1", "item_id": "job-1"},
    )
