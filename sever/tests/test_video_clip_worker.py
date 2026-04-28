from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.video_clip_worker import VideoClipOutput, VideoClipWorker


def _worker(redis: _FakeRedis) -> VideoClipWorker:
    worker = VideoClipWorker.__new__(VideoClipWorker)
    worker._blackboard = BlackboardClient(redis)
    return worker


class _Service:
    def __init__(self, *, split_success: bool = True) -> None:
        self.get_video_dimensions = AsyncMock(return_value=(1920, 1080))
        self.split_clip = AsyncMock(return_value=split_success)


@pytest.mark.asyncio
async def test_video_clip_worker_loads_video_and_segments(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"video_path": str(video_path), "output_dir": str(tmp_path)})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"segments": json.dumps([{"start": 0.0, "end": 1.5}], ensure_ascii=False)},
    )
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0})

    assert stage_input.video_path == str(video_path)
    assert stage_input.output_dir == str(tmp_path)
    assert stage_input.segments == [{"start": 0.0, "end": 1.5}]


@pytest.mark.asyncio
async def test_video_clip_worker_requires_output_dir(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"video_path": str(video_path)})
    worker = _worker(redis)

    with pytest.raises(ValueError, match="Missing output_dir"):
        await worker.load_input({"job_id": "job-1", "chunk_index": 0})


@pytest.mark.asyncio
async def test_video_clip_worker_requires_source_video_file(tmp_path: Path) -> None:
    worker = _worker(_FakeRedis())

    with pytest.raises(FileNotFoundError, match="Video file not found"):
        await worker.validate_preconditions(
            awaitable_input("job-1", 0, str(tmp_path / "missing.mp4"), [{"start": 0.0, "end": 1.0}], str(tmp_path))
        )


def awaitable_input(job_id: str, chunk_index: int, video_path: str, segments: list[dict], output_dir: str):
    from sever.workers.video_clip_worker import VideoClipInput

    return VideoClipInput(job_id, chunk_index, video_path, segments, output_dir)


@pytest.mark.asyncio
async def test_video_clip_worker_fails_when_any_segment_split_fails(tmp_path: Path) -> None:
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    worker = _worker(_FakeRedis())
    worker._service = _Service(split_success=False)

    stage_input = awaitable_input("job-1", 0, str(video_path), [{"start": 0.0, "end": 1.0}], str(tmp_path))

    with pytest.raises(RuntimeError, match="failed to split segment 0"):
        await worker.execute_stage(stage_input)


@pytest.mark.asyncio
async def test_video_clip_worker_persists_each_successful_segment_clip() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker.persist_done(VideoClipOutput("job-1", 0, [{"index": 1, "path": "/tmp/clip.mp4"}]))

    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"video_clip_path"] == b"/tmp/clip.mp4"
    assert segment[b"video_clip_state"] == StageState.DONE.value.encode()


@pytest.mark.asyncio
async def test_video_clip_worker_emits_segment_render_only_after_qc_done() -> None:
    redis = _FakeRedis()
    await redis.hset(segment_key("job-1", 0, 1), mapping={"qc_state": StageState.DONE.value})
    worker = _worker(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(VideoClipOutput("job-1", 0, [{"index": 1, "path": "/tmp/clip.mp4"}]))

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:segment_render",
        {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "item_id": "job-1:chunk:0:segment:1"},
    )


@pytest.mark.asyncio
async def test_video_clip_worker_waits_when_qc_is_not_done() -> None:
    worker = _worker(_FakeRedis())
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(VideoClipOutput("job-1", 0, [{"index": 1, "path": "/tmp/clip.mp4"}]))

    worker._queue_consumer.enqueue.assert_not_awaited()
