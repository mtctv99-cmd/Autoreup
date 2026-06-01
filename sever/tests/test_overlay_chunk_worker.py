from __future__ import annotations

import json

from sever.workers.overlay_chunk_worker import OverlayChunkWorker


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
    assert merged["_subtitle_auto_box"] == {"y": 20, "h": 40}


def test_overlay_chunk_no_detected_regions_skips_auto_box() -> None:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    render_config = {"zoom": 1.0}
    job_data = {}
    merged = worker._merge_detected_blur_regions(render_config, job_data)
    assert "_subtitle_auto_box" not in merged
    assert merged["blur_regions"] == []
