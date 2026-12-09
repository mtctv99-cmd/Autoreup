"""Tests for OpenCV Telea Inpainting & tight polygon subtitle detection."""
import pytest
import numpy as np
import cv2
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from sever.services.watermark_vision_service import WatermarkVisionService
from sever.services.overlay_render_service import OverlayRenderService, _glyph_mask_from_roi


@pytest.mark.asyncio
async def test_watermark_vision_detect_segment_subtitles_includes_telea_polygons(tmp_path: Path):
    ffmpeg = MagicMock()
    ffmpeg.get_duration = AsyncMock(return_value=10.0)
    ffmpeg.get_video_stream_duration = AsyncMock(return_value=10.0)
    ffmpeg.get_dimensions = AsyncMock(return_value=(1920, 1080))
    
    # Fake detector returning box with polygon
    service = WatermarkVisionService(ffmpeg=ffmpeg)
    service._extract_frames = AsyncMock(return_value=[tmp_path / "f1.jpg", tmp_path / "f2.jpg", tmp_path / "f3.jpg"])
    for f in service._extract_frames.return_value:
        f.write_bytes(b"dummy")

    fake_box = {
        "x": 600,
        "y": 900,
        "w": 720,
        "h": 60,
        "score": 0.95,
        "text": "sample subtitle",
        "polygon": [[600, 900], [1320, 900], [1320, 960], [600, 960]],
    }
    service._detect_text_boxes = MagicMock(return_value=[fake_box])
    service._get_ocr = MagicMock(return_value=object())

    segments = [
        {"abs_start_ms": 1000.0, "abs_end_ms": 3000.0},
        {"abs_start_ms": 5000.0, "abs_end_ms": 8000.0},
    ]

    results = await service.detect_segment_subtitles(video_path="fake.mp4", segments=segments)
    assert len(results) == 2
    assert results[0]["inpaint_type"] == "telea"
    assert "polygons" in results[0]
    assert len(results[0]["polygons"]) > 0
    assert results[0]["label"] == "subtitle"


@pytest.mark.asyncio
async def test_overlay_render_inpaint_video_with_telea(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SEVER_ALLOW_FFMPEG_CPU_FALLBACK", "1")
    # Create a small test video with burned-in white text
    video_path = str(tmp_path / "test_src.mp4")
    out_path = str(tmp_path / "test_out.mp4")

    w, h, fps = 320, 240, 24
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(video_path, fourcc, fps, (w, h))

    for _ in range(12):
        frame = np.full((h, w, 3), 128, dtype=np.uint8)
        # Draw white text on gray background
        cv2.putText(frame, "SUBTITLE", (50, 200), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        writer.write(frame)
    writer.release()

    regions = [
        {
            "x": 40,
            "y": 170,
            "w": 200,
            "h": 40,
            "start_s": 0.0,
            "end_s": 1.0,
            "inpaint_type": "telea",
            "polygons": [[[40, 170], [240, 170], [240, 210], [40, 210]]],
        }
    ]

    service = OverlayRenderService()
    success = await service._inpaint_video_with_telea(
        source_video=video_path,
        regions=regions,
        output_path=out_path,
    )

    assert success is True
    assert Path(out_path).exists()
    assert Path(out_path).stat().st_size > 0


@pytest.mark.asyncio
async def test_overlay_render_text_glyph_masking_leaves_clean_frames_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SEVER_ALLOW_FFMPEG_CPU_FALLBACK", "1")
    video_path = str(tmp_path / "test_glyph_src.mp4")
    out_path = str(tmp_path / "test_glyph_out.mp4")

    w, h, fps = 320, 240, 24
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(video_path, fourcc, fps, (w, h))

    # Frame 0: has text
    f0 = np.full((h, w, 3), 100, dtype=np.uint8)
    cv2.putText(f0, "CHINESE SUB", (50, 195), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    writer.write(f0)

    # Frame 1: completely clean (no text)
    f1 = np.full((h, w, 3), 100, dtype=np.uint8)
    writer.write(f1)
    writer.release()

    regions = [
        {
            "x": 40,
            "y": 170,
            "w": 220,
            "h": 40,
            "start_s": 0.0,
            "end_s": 1.0,
            "label": "subtitle",
            "inpaint_type": "telea",
        }
    ]

    service = OverlayRenderService()
    success = await service._inpaint_video_with_telea(
        source_video=video_path,
        regions=regions,
        output_path=out_path,
    )

    assert success is True
    assert Path(out_path).exists()

    # Read output and check that frame 1 was untouched
    cap = cv2.VideoCapture(out_path)
    ret0, read_f0 = cap.read()
    ret1, read_f1 = cap.read()
    cap.release()

    assert ret0 and ret1
    # Verify the clean frame receives no inpainting mask before lossy encoding.
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = _glyph_mask_from_roi(f1[170:210, 40:260], kernel, bright_fallback=True)
    assert mask is None or np.count_nonzero(mask) == 0
    # The MP4 round-trip can shift otherwise identical background pixels by 1-2 levels.
    roi_f1 = read_f1[170:210, 40:260]
    non_roi_f1 = read_f1[10:50, 40:260]
    assert np.max(np.abs(roi_f1.astype(int) - non_roi_f1.astype(int))) <= 2


def test_build_boxblur_filter_parts_coalesces_many_sub_boxes_and_keeps_logo() -> None:
    from sever.services.overlay_render_service import OverlayRenderService

    # Giả lập 145 hộp phụ đề theo từng câu thoại cùng nằm trên dải dưới + 1 logo góc trên + 1 hộp nhỏ 6x6
    regions = [
        {"x": 86 + (i % 5) * 40, "y": 894, "w": 900 + (i % 4) * 100, "h": 186, "sigma": 12, "start_s": i * 2.0, "end_s": i * 2.0 + 1.8}
        for i in range(145)
    ]
    regions.append({"x": 20, "y": 20, "w": 180, "h": 60, "sigma": 10, "label": "logo"})
    regions.append({"x": 1200, "y": 20, "w": 6, "h": 6, "sigma": 20})
    regions.append({"x": 0, "y": 0, "w": 2, "h": 2})  # quá nhỏ -> bỏ qua

    parts, out_lbl = OverlayRenderService._build_boxblur_filter_parts(
        "[0:v]", regions, src_w=1440, src_h=1080
    )
    # 145 hộp sub phải được gộp gọn thành đúng 1 hộp tĩnh + 1 logo + 1 hộp nhỏ = 3 hộp ([v_boxblur_2])
    assert out_lbl == "[v_boxblur_2]"
    joined = ";".join(parts)
    assert "enable=" not in joined
    assert "crop=1354:186:86:894,boxblur=luma_radius=12:luma_power=2:chroma_radius=6:chroma_power=1" in joined
    assert "crop=180:60:20:20,boxblur=luma_radius=10:luma_power=2:chroma_radius=5:chroma_power=1" in joined
    # Hộp nhỏ 6x6 phải giới hạn chroma_radius=0 để FFmpeg không báo lỗi
    assert "crop=6:6:1200:20,boxblur=luma_radius=2:luma_power=2:chroma_radius=0:chroma_power=0" in joined

