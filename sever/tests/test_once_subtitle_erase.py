from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.workers import job_init_worker as job_init_module
from sever.services.overlay_render_service import (
    OverlayPlan,
    OverlayPlanEntry,
    OverlayRenderService,
)
from sever.services.watermark_vision_service import WatermarkVisionService


def test_visible_source_rect_clips_manual_crop_and_zoom() -> None:
    assert OverlayRenderService._visible_source_rect(1440, 1080, {
        "crop_w": 720, "crop_h": 540, "crop_x": 360, "crop_y": 270,
    }) == (360, 270, 720, 540)

    # 1440x1080 zoomed 1.4 into a 1440x1080 canvas keeps the central band only.
    x, y, w, h = OverlayRenderService._visible_source_rect(1440, 1080, {
        "_source_w": 1440, "_source_h": 1080, "zoom": 1.4,
    })
    assert x > 0 and y > 0 and w < 1440 and h < 1080


def test_plain_ass_style_has_no_border_shadow_or_position(tmp_path: Path) -> None:
    ass_path = tmp_path / "sub.ass"
    plan = OverlayPlan(entries=[
        OverlayPlanEntry(
            segment_index=0,
            abs_start_ms=0,
            abs_end_ms=1000,
            tts_path="",
            tts_duration_ms=1000,
            translated_text="Xin chào",
        )
    ])
    config = {
        "_source_w": 1280,
        "_source_h": 720,
        "_subtitle_auto_box": {"x": 0, "y": 600, "w": 1280, "h": 60},
        "subtitle": {
            "plain": True,
            "font_color": "#00FF00",
            "position": "manual",
            "x": 100,
            "y": 100,
        },
    }

    assert OverlayRenderService()._build_ass_subtitle(plan, config, str(ass_path))
    content = ass_path.read_text(encoding="utf-8")

    style_line = next(line for line in content.splitlines() if line.startswith("Style:"))
    fields = style_line.split(",")
    assert fields[3] == "&H00FFFFFF"  # PrimaryColour
    assert fields[6] == "&H00000000"  # BackColour
    assert fields[16] == "0.0"  # Outline
    assert fields[17] == "0.0"  # Shadow
    assert fields[18] == "2"  # bottom-centre alignment
    assert "\\pos" not in content
    assert "\\bord" not in content


@pytest.mark.asyncio
async def test_vote_once_regions_votes_full_width_band(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = WatermarkVisionService()
    service._ffmpeg.get_dimensions = AsyncMock(return_value=(1280, 720))  # type: ignore[method-assign]
    service._ffmpeg.get_duration = AsyncMock(return_value=60.0)  # type: ignore[method-assign]

    async def fake_extract(_video: str, _timestamps: list[float]) -> list[Path]:
        return [tmp_path / f"f{i}.png" for i in range(6)]

    def fake_boxes(_path: str, width: int, height: int) -> list[dict[str, object]]:
        return [{"x": 100, "y": 600, "w": 1080, "h": 40}]

    monkeypatch.setattr(service, "_extract_frames", fake_extract)
    monkeypatch.setattr(service, "_detect_text_boxes", fake_boxes)

    result = await service.vote_once_regions(video_path="movie.mp4")
    assert result["stable"] is True
    assert result["regions"][0]["x"] == 0
    assert result["regions"][0]["w"] == 1280
    assert result["band"]["center"] == pytest.approx(620)


@pytest.mark.asyncio
async def test_job_init_once_erase_sets_job_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"v" * (1024 * 1024 + 1))

    worker = job_init_module.JobInitWorker.__new__(job_init_module.JobInitWorker)
    worker._blackboard = SimpleNamespace(set_job_fields=AsyncMock())

    async def fake_config(_profile_id: str) -> dict[str, object]:
        return {
            "remove_sub": True,
            "zoom": 1.0,
            "subtitle": {
                "erase_once": True,
                "guard_frames": 6,
                "guard_y_tolerance_ratio": 0.03,
                "guard_h_tolerance_ratio": 0.15,
            },
        }

    class FakeVision:
        async def vote_once_regions(self, **_kwargs: object) -> dict[str, object]:
            return {
                "stable": True,
                "band": {"y": 600, "h": 40},
                "regions": [{
                    "x": 0, "y": 600, "w": 1280, "h": 40,
                    "start_s": 0.0, "end_s": 10.0, "label": "subtitle",
                }],
            }

    class FakeRenderer:
        def __init__(self) -> None:
            self._ffmpeg = SimpleNamespace(get_dimensions=AsyncMock(return_value=(1280, 720)))

        async def _inpaint_video_with_telea(self, *, output_path: str, **_kwargs: object) -> bool:
            Path(output_path).write_bytes(b"e" * (1024 * 1024 + 1))
            return True

    monkeypatch.setattr(job_init_module, "get_render_config", fake_config)
    monkeypatch.setattr(job_init_module, "WatermarkVisionService", FakeVision)
    monkeypatch.setattr(job_init_module, "OverlayRenderService", FakeRenderer)

    result = await worker._ensure_once_subtitle_erase("job-1", {}, str(source))
    assert result != str(source)
    assert Path(result).exists()
    updates = worker._blackboard.set_job_fields.await_args.args[1]
    assert updates["subtitle_erase_done"] == "true"
    assert updates["video_path"] == result
    assert updates["subtitle_erase_fp"]


@pytest.mark.asyncio
async def test_job_init_once_erase_skips_when_band_unstable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"v" * 32)

    worker = job_init_module.JobInitWorker.__new__(job_init_module.JobInitWorker)
    worker._blackboard = SimpleNamespace(set_job_fields=AsyncMock())

    async def fake_config(_profile_id: str) -> dict[str, object]:
        return {"remove_sub": True, "subtitle": {"erase_once": True}}

    class FakeVision:
        async def vote_once_regions(self, **_kwargs: object) -> dict[str, object]:
            return {"stable": False, "regions": [], "reason": "band_not_stable"}

    monkeypatch.setattr(job_init_module, "get_render_config", fake_config)
    monkeypatch.setattr(job_init_module, "WatermarkVisionService", FakeVision)

    result = await worker._ensure_once_subtitle_erase("job-2", {}, str(source))
    assert result == str(source)
    updates = worker._blackboard.set_job_fields.await_args.args[1]
    assert updates["subtitle_erase_skipped"] == "true"
    assert updates["subtitle_erase_done"] == "false"
