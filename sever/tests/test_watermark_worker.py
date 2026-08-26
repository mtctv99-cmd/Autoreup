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
            {
                "x": 10,
                "y": 20,
                "w": 100,
                "h": 40,
                "sigma": 12,
                "label": "subtitle",
                "inpaint_type": "telea",
                "start_s": 1.5,
                "end_s": 4.25,
                "polygons": [[[0, 0], [10, 0], [10, 10]]],
                "segment_index": 3,
            },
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
        {
            "x": 10,
            "y": 20,
            "w": 100,
            "h": 40,
            "sigma": 12,
            "label": "subtitle",
            "inpaint_type": "telea",
            "start_s": 1.5,
            "end_s": 4.25,
            "polygons": [[[0, 0], [10, 0], [10, 10]]],
            "segment_index": 3,
        },
        {"x": 0, "y": 5, "w": 50, "h": 20, "sigma": 10, "inpaint_type": "telea"},
    ]


@pytest.mark.asyncio
async def test_watermark_worker_skips_detection_when_render_profile_disables_remove_sub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A render profile with ``remove_sub=False`` skips the AI detector entirely.

    Some sources (clean re-uploads, AMV channels) do not need the burned-in
    subtitle blur and the detector wastes Ollama calls and frame extraction.
    The worker must short-circuit to an empty region list.
    """
    redis = _FakeRedis()
    detector = _Detector()
    worker = _worker(redis, detector)
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_path": str(video),
            "output_dir": str(tmp_path),
            "render_profile_id": "shorts",
        },
    )

    async def fake_get_render_profile(profile_id: str):
        return {"workflow": {"mode": "tts_dubbed"}, "remove_sub": False}

    monkeypatch.setattr(
        "sever.workers.watermark_worker.get_render_profile", fake_get_render_profile
    )

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    # Detector must not have been invoked.
    assert detector.calls == []
    stored = await redis.hget(job_key("job-1"), "watermark_blur_regions")
    assert json.loads(stored.decode()) == []
