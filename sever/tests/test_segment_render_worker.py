from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import chunk_key, job_key, segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.segment_render_worker import RenderOutput, SegmentRenderWorker


def _worker(redis: _FakeRedis) -> SegmentRenderWorker:
    worker = SegmentRenderWorker.__new__(SegmentRenderWorker)
    worker._blackboard = BlackboardClient(redis)
    return worker


@pytest.mark.asyncio
async def test_segment_render_worker_loads_artifacts_and_render_profile(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "clip.mp4"
    audio_path = tmp_path / "audio.mp3"
    video_path.write_bytes(b"video")
    audio_path.write_bytes(b"audio")
    await redis.hset(
        job_key("job-1"),
        mapping={"output_dir": str(tmp_path), "profile_id": "bilibili-cookie", "render_profile_id": "fast-cpu"},
    )
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={"video_clip_path": str(video_path), "audio_path": str(audio_path), "translated": "xin chào"},
    )
    get_render_profile = AsyncMock(return_value={"encoder": {"use_gpu": False, "preset": "veryfast"}})
    monkeypatch.setattr("sever.workers.segment_render_worker.get_render_profile", get_render_profile)
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    get_render_profile.assert_awaited_once_with("fast-cpu")
    assert stage_input.video_path == str(video_path)
    assert stage_input.audio_path == str(audio_path)
    assert stage_input.text == "xin chào"
    assert stage_input.render_config == {"encoder": {"use_gpu": False, "preset": "veryfast"}}
    assert stage_input.output_path == str(tmp_path / "rendered_segments" / "chunk_0" / "seg_1.mp4")


@pytest.mark.asyncio
async def test_segment_render_worker_validates_required_files(tmp_path: Path) -> None:
    worker = _worker(_FakeRedis())
    stage_input = type(
        "Input",
        (),
        {
            "segment_index": 1,
            "video_path": str(tmp_path / "missing-video.mp4"),
            "audio_path": str(tmp_path / "missing-audio.mp3"),
            "output_path": str(tmp_path / "out.mp4"),
        },
    )()

    with pytest.raises(FileNotFoundError, match="Video clip file not found"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_segment_render_worker_persists_render_path_without_duplicate_state() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker.persist_done(RenderOutput("job-1", 0, 1, "/tmp/render.mp4"))

    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"render_path"] == b"/tmp/render.mp4"
    assert b"render_state" not in segment
    assert b"segment_render_state" not in segment


@pytest.mark.asyncio
async def test_segment_render_worker_emits_merge_only_after_all_job_segments_done() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "2"})
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "2"})
    await redis.hset(chunk_key("job-1", 1), mapping={"total_segments": "1"})
    await redis.hset(segment_key("job-1", 0, 0), mapping={"segment_render_state": "done"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"segment_render_state": "done"})
    await redis.hset(segment_key("job-1", 1, 0), mapping={"segment_render_state": "done"})
    worker = _worker(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(RenderOutput("job-1", 0, 1, "/tmp/render.mp4"))

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:merge",
        {"job_id": "job-1", "item_id": "job-1"},
    )


@pytest.mark.asyncio
async def test_segment_render_worker_waits_for_other_chunks_before_merge() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "2"})
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "1"})
    await redis.hset(chunk_key("job-1", 1), mapping={"total_segments": "1"})
    await redis.hset(segment_key("job-1", 0, 0), mapping={"segment_render_state": "done"})
    await redis.hset(segment_key("job-1", 1, 0), mapping={"segment_render_state": "pending"})
    worker = _worker(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(RenderOutput("job-1", 0, 0, "/tmp/render.mp4"))

    worker._queue_consumer.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_segment_render_worker_persists_job_render_progress() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "2"})
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "2"})
    await redis.hset(chunk_key("job-1", 1), mapping={"total_segments": "1"})
    await redis.hset(segment_key("job-1", 0, 0), mapping={"segment_render_state": "done"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"segment_render_state": "done"})
    await redis.hset(segment_key("job-1", 1, 0), mapping={"segment_render_state": "pending"})
    worker = _worker(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(RenderOutput("job-1", 0, 1, "/tmp/render.mp4"))

    job = await redis.hgetall(job_key("job-1"))
    assert job[b"render_total_segments"] == b"3"
    assert job[b"render_done_segments"] == b"2"
    assert job[b"render_missing_count"] == b"1"
    assert job[b"render_progress"] == b"66.67"
    assert job[b"render_ready_for_merge"] == b"false"
    assert job[b"render_first_missing"] == b"chunk:1:segment:0"
