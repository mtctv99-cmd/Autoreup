from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.workers.overlay_chunk_worker import OverlayChunkInput, OverlayChunkWorker


def test_overlay_chunk_merges_detected_blur_regions_with_profile_regions() -> None:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    render_config = {"blur_regions": [{"x": 1, "y": 2, "w": 3, "h": 4, "sigma": 5}], "zoom": 1.0}
    job_data = {
        "watermark_blur_regions": json.dumps([
            {"x": 10, "y": 20, "w": 30, "h": 40, "sigma": 12},
        ])
    }

    merged = worker._merge_detected_blur_regions(render_config, job_data)

    assert merged["blur_regions"] == [
        {"x": 1, "y": 2, "w": 3, "h": 4, "sigma": 5},
        {"x": 10, "y": 20, "w": 30, "h": 40, "sigma": 12},
    ]
    assert render_config["blur_regions"] == [{"x": 1, "y": 2, "w": 3, "h": 4, "sigma": 5}]
    assert merged["_subtitle_auto_box"] == {"x": 10, "y": 20, "w": 30, "h": 40}


def test_overlay_chunk_no_detected_regions_skips_auto_box() -> None:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    render_config = {"zoom": 1.0}
    job_data = {}
    merged = worker._merge_detected_blur_regions(render_config, job_data)
    assert "_subtitle_auto_box" not in merged
    assert merged["blur_regions"] == []


@pytest.mark.asyncio
async def test_overlay_chunk_accepts_speechless_chunk(tmp_path: Path) -> None:
    from sever.services.overlay_render_service import OverlayRenderService

    source_video = tmp_path / "source.mp4"
    output_path = tmp_path / "overlay" / "chunk_0040.mp4"
    source_video.write_bytes(b"speechless-video")

    mock_service = OverlayRenderService.__new__(OverlayRenderService)

    async def _fake_render(source, segments, output, config, duration):
        Path(output).write_bytes(b"RENDERED_PASSTHROUGH")
        return True

    mock_service._render_single_pass = _fake_render

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = mock_service
    stage_input = OverlayChunkInput(
        job_id="job-1",
        chunk_index=40,
        source_video=str(source_video),
        segments=[],
        output_path=str(output_path),
        render_config={},
        duration_ms=2360.0,
    )

    await worker.validate_preconditions(stage_input)
    output = await worker.execute_stage(stage_input)

    assert output.output_path == str(output_path)
    assert output_path.exists()


@pytest.mark.asyncio
async def test_overlay_chunk_defaults_zoom_to_1_when_target_has_no_zoom(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    fake_video = tmp_path / "c.mp4"
    fake_video.write_bytes(b"video")

    async def fake_get_upload_target(cid):
        return {"channel_name": "Test", "zoom": None}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = AsyncMock()
    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "target_channels": json.dumps(["cid1"]),
        "render_profile_id": "zoom_720p",
        "output_dir": str(tmp_path),
    })
    worker._blackboard.get_chunk_fields = AsyncMock(return_value={
        "video_chunk_path": str(fake_video),
        "duration_ms": "1000",
    })
    worker._blackboard.get_segment_fields = AsyncMock(return_value={})

    inp = await worker.load_input({"job_id": "j1", "chunk_index": 0})
    assert inp.render_config["zoom"] == 1.0

