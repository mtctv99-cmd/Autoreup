from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import chunk_key, job_key, segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.merge_worker import MergeOutput, MergeWorker


class _FFmpeg:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    async def concat_videos(self, paths: list[str], output_path: str) -> bool:
        self.calls.append((paths, output_path))
        Path(output_path).write_bytes(b"final")
        return True


def _worker(redis: _FakeRedis) -> MergeWorker:
    worker = MergeWorker.__new__(MergeWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._ffmpeg = _FFmpeg()
    return worker


@pytest.mark.asyncio
async def test_merge_worker_loads_all_rendered_segments_for_job(tmp_path: Path) -> None:
    redis = _FakeRedis()
    paths = []
    for chunk_index, total_segments in [(0, 2), (1, 1)]:
        await redis.hset(chunk_key("job-1", chunk_index), mapping={"total_segments": str(total_segments)})
        for segment_index in range(total_segments):
            path = tmp_path / f"chunk_{chunk_index}_seg_{segment_index}.mp4"
            path.write_bytes(b"segment")
            paths.append(str(path))
            await redis.hset(
                segment_key("job-1", chunk_index, segment_index),
                mapping={"render_path": str(path)},
            )
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "num_chunks": "2"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert stage_input.job_id == "job-1"
    assert stage_input.segment_paths == paths
    assert stage_input.output_path == str(tmp_path / "final.mp4")


@pytest.mark.asyncio
async def test_merge_worker_persists_final_video_path_without_duplicate_state() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker.persist_done(MergeOutput("job-1", "/tmp/final.mp4"))

    job = await redis.hgetall(job_key("job-1"))
    assert job[b"final_video_path"] == b"/tmp/final.mp4"
    assert b"merge_state" not in job


@pytest.mark.asyncio
async def test_merge_worker_emits_publish_for_final_job() -> None:
    worker = _worker(_FakeRedis())
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(MergeOutput("job-1", "/tmp/final.mp4"))

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:publish",
        {"job_id": "job-1", "item_id": "job-1"},
    )
