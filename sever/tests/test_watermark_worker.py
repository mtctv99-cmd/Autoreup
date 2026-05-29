from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.watermark_worker import WatermarkWorker


class _Detector:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def detect_regions(self, *, video_path: str, job_data: dict[str, str]) -> list[dict]:
        self.calls.append((video_path, job_data))
        return [
            {"x": 10, "y": 20, "w": 100, "h": 40, "sigma": 12, "label": "subtitle"},
            {"x": -1, "y": 5, "width": 50, "height": 20},
            {"x": 0, "y": 0, "w": 1, "h": 10},
        ]


def _worker(redis: _FakeRedis, detector: _Detector) -> WatermarkWorker:
    worker = WatermarkWorker.__new__(WatermarkWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._detector = detector
    return worker


@pytest.mark.asyncio
async def test_watermark_worker_detects_and_persists_blur_regions(tmp_path: Path) -> None:
    redis = _FakeRedis()
    detector = _Detector()
    worker = _worker(redis, detector)
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"video_path": str(video), "output_dir": str(tmp_path)})

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    assert detector.calls == [(str(video), {"video_path": str(video), "output_dir": str(tmp_path)})]
    assert not (tmp_path / "watermark_output.mp4").exists()
    stored = await redis.hget(job_key("job-1"), "watermark_blur_regions")
    assert json.loads(stored.decode()) == [
        {"x": 10, "y": 20, "w": 100, "h": 40, "sigma": 12, "label": "subtitle"},
        {"x": 0, "y": 5, "w": 50, "h": 20, "sigma": 10},
    ]
