"""Regression tests for the burned-in subtitle detection/erase audit.

Each test pins one defect found on production frames: a fixed base_box that
disabled OCR, a blind fallback strip, stacked subtitle bands being dropped,
duplicate regions, scene texture treated as glyphs, and truncated encoder
output accepted as success.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from sever.services.overlay_render_service import (
    OverlayPlan,
    OverlayPlanEntry,
    OverlayRenderService,
    _frames_complete,
    _glyph_mask_from_roi,
)
from sever.services.watermark_vision_service import WatermarkVisionService


class _FakeFFmpeg:
    def __init__(self, width: int = 1920, height: int = 1080, duration: float = 30.0) -> None:
        self.width = width
        self.height = height
        self.duration = duration
        self.ffmpeg_path = "ffmpeg"

    async def get_duration(self, _path: str) -> float:
        return self.duration

    async def get_dimensions(self, _path: str) -> tuple[int, int]:
        return self.width, self.height


def _box(x: int, y: int, w: int, h: int, text: str = "字幕") -> dict:
    return {
        "x": x,
        "y": y,
        "w": w,
        "h": h,
        "score": 0.99,
        "text": text,
        "polygon": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
    }


def _ocr_result(boxes: list[dict]):
    entries = []
    for b in boxes:
        entries.append([b["polygon"], b["text"], b["score"]])
    return entries, None


def _frame_extractor(tmp_path: Path):
    calls = {"n": 0}

    async def fake_extract(_video: str, _timestamps: list[float]):
        calls["n"] += 1
        path = tmp_path / f"frame_{calls['n']}.jpg"
        path.write_bytes(b"frame")
        return [path]

    return fake_extract, calls


@pytest.mark.asyncio
async def test_base_box_still_samples_and_follows_observed_offset(tmp_path: Path) -> None:
    service = WatermarkVisionService(
        ffmpeg=_FakeFFmpeg(),
        ocr=lambda _p: _ocr_result([_box(300, 1000, 400, 60)]),
    )
    extract, calls = _frame_extractor(tmp_path)
    service._extract_frames = extract  # type: ignore[method-assign]

    regions = await service.detect_segment_subtitles(
        video_path="chunk.mp4",
        segments=[{"abs_start_ms": 1000, "abs_end_ms": 3000}],
        base_box={"x": 900, "y": 950, "w": 500, "h": 90},
        max_samples=8,
    )

    # OCR ran despite base_box being supplied.
    assert calls["n"] >= 3
    assert regions
    # The observed line sits left of the fixed box; the envelope follows it
    # instead of recentering (strip_x was previously assigned and never read).
    assert regions[0]["x"] == 270
    assert regions[0]["w"] >= 460
    # The strip is expanded to cover the observed band.
    assert regions[0]["y"] <= 990
    assert regions[0]["y"] + regions[0]["h"] >= 1060


@pytest.mark.asyncio
async def test_one_outlier_box_does_not_move_the_subtitle_band(tmp_path: Path) -> None:
    service = WatermarkVisionService(ffmpeg=_FakeFFmpeg())
    extract, _ = _frame_extractor(tmp_path)
    service._extract_frames = extract  # type: ignore[method-assign]
    base_boxes = [_box(600, 950, 700, 60)]
    outlier = _box(600, 360, 600, 90)  # plaque/sign in a different scene
    service._detect_text_boxes = MagicMock(  # type: ignore[method-assign]
        side_effect=[[*base_boxes]] * 5 + [[outlier]]
    )

    regions = await service.detect_segment_subtitles(
        video_path="chunk.mp4",
        segments=[
            {"abs_start_ms": 1000, "abs_end_ms": 3000},
            {"abs_start_ms": 4000, "abs_end_ms": 6000},
        ],
        base_box={"x": 600, "y": 950, "w": 700, "h": 60},
        max_samples=8,
    )

    assert regions
    # The one high OCR box must not pull the whole band up to y=360.
    assert regions[0]["y"] >= 900
    assert regions[0]["y"] + regions[0]["h"] <= 1100


def test_ass_subtitle_uses_detected_box_centre_not_frame_centre(tmp_path: Path) -> None:
    service = OverlayRenderService()
    plan = OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0,
                abs_start_ms=0,
                abs_end_ms=3000,
                tts_path="unused.mp3",
                tts_duration_ms=3000,
                translated_text="Xin chào",
                plan_start_ms=0,
                plan_duration_ms=3000,
            )
        ],
        total_duration_ms=3000,
    )
    config = {
        "_source_w": 1280,
        "_source_h": 720,
        "subtitle": {
            "font_size": 40,
            "position": "bottom",
            "alignment": "center",
            "margin_l": 10,
            "margin_r": 10,
            "margin_v": 10,
            "plain": False,
            "use_auto_box": True,
        },
        "_subtitle_auto_box": {"x": 100, "y": 500, "w": 400, "h": 80},
    }
    output = tmp_path / "subtitle.ass"

    assert service._build_ass_subtitle(plan, config, str(output)) is True
    content = output.read_text(encoding="utf-8")
    # The band centre is (300, 540), not the frame centre (640, 540).
    assert "\\pos(300,540)" in content


@pytest.mark.asyncio
async def test_no_blind_strip_when_ocr_runs_and_finds_no_text(tmp_path: Path) -> None:
    service = WatermarkVisionService(
        ffmpeg=_FakeFFmpeg(),
        ocr=lambda _p: _ocr_result([]),
    )
    extract, _ = _frame_extractor(tmp_path)
    service._extract_frames = extract  # type: ignore[method-assign]

    regions = await service.detect_segment_subtitles(
        video_path="chunk.mp4",
        segments=[{"abs_start_ms": 1000, "abs_end_ms": 3000}],
        fallback_bottom_strip=True,
    )

    assert regions == []


@pytest.mark.asyncio
async def test_blind_strip_only_when_ocr_is_unavailable(tmp_path: Path) -> None:
    service = WatermarkVisionService(ffmpeg=_FakeFFmpeg())
    service._get_ocr = lambda: None  # type: ignore[method-assign]
    service._detect_text_boxes = MagicMock(return_value=[])  # type: ignore[method-assign]
    extract, _ = _frame_extractor(tmp_path)
    service._extract_frames = extract  # type: ignore[method-assign]

    regions = await service.detect_segment_subtitles(
        video_path="chunk.mp4",
        segments=[{"abs_start_ms": 1000, "abs_end_ms": 3000}],
        fallback_bottom_strip=True,
    )

    assert len(regions) == 1
    # 0.86 * frame width plus the 30px padding on each side.
    assert regions[0]["w"] >= int(1920 * 0.86)


@pytest.mark.asyncio
async def test_segment_without_text_gets_no_region_without_base_box(tmp_path: Path) -> None:
    service = WatermarkVisionService(ffmpeg=_FakeFFmpeg())
    extract, _ = _frame_extractor(tmp_path)
    service._extract_frames = extract  # type: ignore[method-assign]
    boxes = [_box(600, 980, 700, 60)]
    service._detect_text_boxes = MagicMock(  # type: ignore[method-assign]
        side_effect=[boxes, boxes, boxes, [], [], []]
    )

    regions = await service.detect_segment_subtitles(
        video_path="chunk.mp4",
        segments=[
            {"abs_start_ms": 1000, "abs_end_ms": 2000},
            {"abs_start_ms": 4000, "abs_end_ms": 5000},
        ],
    )

    assert len(regions) == 1
    assert regions[0]["segment_index"] == 0


def test_stacked_subtitle_bands_are_both_kept() -> None:
    service = WatermarkVisionService()
    regions = [
        {"x": 300, "y": 1460, "w": 1200, "h": 50, "label": "subtitle", "_votes": 8},
        {"x": 300, "y": 1400, "w": 1200, "h": 50, "label": "subtitle", "_votes": 7},
        {"x": 300, "y": 1250, "w": 1200, "h": 50, "label": "subtitle", "_votes": 6},
        {"x": 20, "y": 20, "w": 180, "h": 50, "label": "logo", "_votes": 9},
    ]

    filtered = service._filter_target_regions(regions, 1920, 1080)

    subtitles = [r for r in filtered if r["label"] == "subtitle"]
    assert len(subtitles) == 2
    assert {r["y"] for r in subtitles} == {1400, 1460}


def test_duplicate_regions_are_merged() -> None:
    service = WatermarkVisionService()
    merged = service._merge_overlapping_regions([
        {"x": 19, "y": 0, "w": 351, "h": 119, "label": "logo", "_votes": 9},
        {"x": 19, "y": 37, "w": 279, "h": 72, "label": "logo", "_votes": 5},
    ])

    assert len(merged) == 1
    assert merged[0]["x"] == 19 and merged[0]["y"] == 0
    assert merged[0]["w"] == 351 and merged[0]["h"] == 119


def test_glyph_mask_ignores_uniform_frame() -> None:
    import cv2

    roi = np.full((60, 200, 3), 128, dtype=np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    assert _glyph_mask_from_roi(roi, kernel) is None


def test_glyph_mask_keeps_text_and_rejects_scene_noise() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))

    text_roi = np.full((60, 200, 3), 40, dtype=np.uint8)
    cv2.putText(text_roi, "SUBTITLE", (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    mask = _glyph_mask_from_roi(text_roi, kernel)
    assert mask is not None
    assert 0 < np.count_nonzero(mask) < 0.30 * mask.size

    rng = np.random.default_rng(7)
    noise_roi = rng.integers(0, 255, size=(60, 200, 3), dtype=np.uint8)
    assert _glyph_mask_from_roi(noise_roi, kernel) is None


def test_glyph_mask_uses_polygon_coordinates() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((60, 200, 3), 90, dtype=np.uint8)
    mask = _glyph_mask_from_roi(
        roi,
        kernel,
        polygons=[[[110, 40], [150, 40], [150, 60], [110, 60]]],
        offset_x=10,
        offset_y=30,
    )
    assert mask is not None
    ys, xs = np.where(mask > 0)
    assert xs.min() >= 95 and xs.max() <= 145
    assert ys.min() >= 5 and ys.max() <= 35


def test_truncated_pipe_is_not_success() -> None:
    assert _frames_complete(15, 60) is False
    assert _frames_complete(58, 60) is False
    assert _frames_complete(60, 60) is True
    assert _frames_complete(1, 0) is True


def test_polygon_mask_covers_glyphs_not_the_whole_box() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((60, 200, 3), 40, dtype=np.uint8)
    cv2.putText(roi, "SUBTITLE", (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    box = [[[0, 0], [200, 0], [200, 60], [0, 60]]]
    mask = _glyph_mask_from_roi(roi, kernel, box)
    assert mask is not None
    # Glyph pixels only: a filled detection box would smear the background.
    assert np.count_nonzero(mask) < 0.5 * 200 * 60


def test_polygon_mask_falls_back_to_box_for_non_bright_text() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((60, 200, 3), 40, dtype=np.uint8)
    cv2.putText(roi, "SUBTITLE", (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (120, 120, 120), 2)
    box = [[[0, 0], [200, 0], [200, 60], [0, 60]]]
    mask = _glyph_mask_from_roi(roi, kernel, box)
    assert mask is not None
    # Threshold cannot see the text, so the box fill is the guarantee of erasure.
    assert np.count_nonzero(mask) > 0.8 * 200 * 60


def test_bright_fallback_erases_a_line_that_fills_a_tight_roi() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((40, 240, 3), 45, dtype=np.uint8)
    cv2.putText(roi, "SUBTITLE LINE", (4, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    assert _glyph_mask_from_roi(roi, kernel) is None
    mask = _glyph_mask_from_roi(roi, kernel, bright_fallback=True)
    assert mask is not None
    assert 0 < np.count_nonzero(mask) < 0.60 * 240 * 40


def test_bright_fallback_rejects_a_washed_out_scene() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    gradient = np.tile(np.linspace(205, 255, 240, dtype=np.uint8), (60, 1))
    roi = cv2.cvtColor(gradient, cv2.COLOR_GRAY2BGR)
    assert _glyph_mask_from_roi(roi, kernel, bright_fallback=True) is None


def test_production_bright_fallback_fills_colored_text() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((60, 200, 3), 40, dtype=np.uint8)
    cv2.putText(roi, "SUBTITLE", (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (120, 120, 120), 2)
    box = [[[0, 0], [200, 0], [200, 60], [0, 60]]]
    mask = _glyph_mask_from_roi(
        roi, kernel, box, bright_fallback=True, fill_when_empty=True
    )
    assert mask is not None
    assert np.count_nonzero(mask) > 0.8 * 200 * 60


def test_ass_source_timeline_uses_abs_timestamps(tmp_path: Path) -> None:
    service = OverlayRenderService()
    plan = OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0,
                abs_start_ms=0,
                abs_end_ms=1500,
                tts_path="unused.mp3",
                tts_duration_ms=1500,
                translated_text="Xin chào",
                plan_start_ms=1000,
                plan_duration_ms=1500,
            )
        ],
        total_duration_ms=3000,
    )
    config = {
        "_source_w": 1280,
        "_source_h": 720,
        "subtitle": {"font_size": 40, "position": "bottom", "alignment": "center"},
        "_subtitle_auto_box": {"x": 100, "y": 500, "w": 400, "h": 80},
    }
    output = tmp_path / "source_timeline.ass"
    assert service._build_ass_subtitle(plan, config, str(output)) is True
    content = output.read_text(encoding="utf-8")
    assert "Dialogue: 0,0:00:00.00,0:00:01.50" in content


def test_ass_tts_timeline_is_still_available(tmp_path: Path) -> None:
    service = OverlayRenderService()
    plan = OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0,
                abs_start_ms=0,
                abs_end_ms=1500,
                tts_path="unused.mp3",
                tts_duration_ms=1500,
                translated_text="Xin chào",
                plan_start_ms=1000,
                plan_duration_ms=1500,
            )
        ],
        total_duration_ms=3000,
    )
    config = {
        "_source_w": 1280,
        "_source_h": 720,
        "subtitle": {"font_size": 40, "position": "bottom", "alignment": "center", "timeline": "tts"},
    }
    output = tmp_path / "tts_timeline.ass"
    assert service._build_ass_subtitle(plan, config, str(output)) is True
    content = output.read_text(encoding="utf-8")
    assert "Dialogue: 0,0:00:01.00,0:00:02.50" in content


def test_ass_uses_auto_box_when_zoomed(tmp_path: Path) -> None:
    service = OverlayRenderService()
    plan = OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0,
                abs_start_ms=0,
                abs_end_ms=1000,
                tts_path="unused.mp3",
                tts_duration_ms=1000,
                translated_text="Xin chào",
                plan_start_ms=0,
                plan_duration_ms=1000,
            )
        ],
        total_duration_ms=1000,
    )
    config = {
        "_source_w": 1280,
        "_source_h": 720,
        "zoom": 1.3,
        "subtitle": {
            "font_size": 40,
            "position": "bottom",
            "alignment": "center",
            "plain": False,
            "use_auto_box": True,
        },
        "_subtitle_auto_box": {"x": 100, "y": 500, "w": 400, "h": 80},
    }
    output = tmp_path / "zoomed.ass"
    assert service._build_ass_subtitle(plan, config, str(output)) is True
    content = output.read_text(encoding="utf-8")
    assert r"\pos(300,540)" in content


@pytest.mark.parametrize("stroke_width", [8, 10, 12])
def test_bright_glyph_mask_covers_thick_dark_outline(stroke_width: int) -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((120, 320, 3), 45, dtype=np.uint8)
    text = "SUB"
    org = (20, 85)
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = 1.2
    core = np.zeros((120, 320), dtype=np.uint8)
    cv2.putText(core, text, org, font, scale, 255, 2, cv2.LINE_8)
    dilate_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    ring = cv2.subtract(
        cv2.dilate(core, dilate_kernel, iterations=stroke_width // 2), core
    )
    assert np.count_nonzero(ring) > 0

    roi[ring > 0] = (0, 0, 0)
    roi[core > 0] = (255, 255, 255)
    band = [[[0, 40], [320, 40], [320, 105], [0, 105]]]
    mask = _glyph_mask_from_roi(
        roi, kernel, band, bright_fallback=True, fill_when_empty=True
    )
    assert mask is not None
    # A real glyph mask stays local; replacing it with the full band is the smear.
    assert 0 < np.count_nonzero(mask) < 0.5 * mask.size
    covered = np.count_nonzero(cv2.bitwise_and(mask, ring))
    assert covered >= 0.6 * np.count_nonzero(ring)


def test_bright_text_with_fill_when_empty_does_not_fill_full_band() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((60, 200, 3), 40, dtype=np.uint8)
    cv2.putText(roi, "SUBTITLE", (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    box = [[[0, 0], [200, 0], [200, 60], [0, 60]]]
    mask = _glyph_mask_from_roi(
        roi, kernel, box, bright_fallback=True, fill_when_empty=True
    )
    assert mask is not None
    assert 0 < np.count_nonzero(mask) < 0.5 * 200 * 60


def test_colored_text_without_polygon_stays_in_stroke_band() -> None:
    import cv2

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    roi = np.full((80, 240, 3), 40, dtype=np.uint8)
    cv2.putText(roi, "SUBTITLE", (20, 55), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (120, 120, 120), 3)
    mask = _glyph_mask_from_roi(
        roi, kernel, bright_fallback=True, fill_when_empty=True
    )
    assert mask is not None
    ys = np.where(mask > 0)[0]
    assert ys.size > 0
    assert ys.min() >= 5 and ys.max() <= 75
    assert np.count_nonzero(mask) < 0.5 * mask.size


@pytest.mark.parametrize(
    ("src_w", "src_h", "zoom"),
    [(720, 1280, 1.3), (1080, 1920, 1.35), (1440, 1080, 1.4)],
)
def test_source_box_projection_stays_inside_output(
    src_w: int, src_h: int, zoom: float
) -> None:
    config = {"_source_w": src_w, "_source_h": src_h, "zoom": zoom}
    box = {
        "x": int(src_w * 0.25),
        "y": int(src_h * 0.6),
        "w": int(src_w * 0.4),
        "h": int(src_h * 0.08),
    }
    projected = OverlayRenderService._transform_source_box_to_output(
        box, src_w, src_h, config
    )
    assert projected["w"] > 0 and projected["h"] > 0
    assert projected["x"] >= 0 and projected["x"] + projected["w"] <= src_w
    assert projected["y"] >= 0 and projected["y"] + projected["h"] <= src_h
