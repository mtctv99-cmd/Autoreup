from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from sever.services.watermark_vision_service import WatermarkVisionService


class _FFmpeg:
    ffmpeg_path = "ffmpeg"

    async def get_duration(self, path: str) -> float:
        return 10.0

    async def _run_command(self, cmd: list[str], timeout: int):
        if "silencedetect" in cmd:
            return b"", b"[silencedetect @ x] silence_start: 0\n[silencedetect @ x] silence_end: 1\n"
        Path(cmd[-1]).write_bytes(b"frame")
        return b"", b""


@pytest.mark.asyncio
async def test_watermark_vision_service_sends_frame_to_ollama(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    frame = tmp_path / "frame.jpg"
    Image.new("RGB", (200, 100), color="white").save(frame)

    class FakeResponse:
        status = 200

        async def json(self):
            return {"response": '{"candidates":[{"id":1,"label":"subtitle","score":0.9,"reason":"tight text"}],"selected":[1]}' }

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, timeout: int):
            assert url == "http://localhost:11434/api/generate"
            assert json["model"] == "gemma3:4b"
            assert "Candidate boxes" in json["prompt"]
            assert '"id": 1' in json["prompt"]
            assert json["images"]
            assert json["stream"] is False
            assert timeout == 60
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = WatermarkVisionService([{"provider": "ollama", "model": "gemma3:4b"}])
    monkeypatch.setattr(
        service,
        "_candidate_regions",
        lambda frame_path, width, height: [{"id": 1, "x": 10, "y": 20, "w": 100, "h": 40, "label": "logo", "source": "top_right"}],
    )

    regions = await service._detect_frame_regions(str(frame))

    assert regions == [{"x": 10, "y": 20, "w": 100, "h": 40, "sigma": 12, "label": "subtitle", "confidence": 0.9}]


def test_watermark_vision_service_selects_widest_subtitle_candidate() -> None:
    service = WatermarkVisionService([])
    candidates = [
        {"id": 1, "x": 100, "y": 400, "w": 120, "h": 40, "label": "subtitle"},
        {"id": 2, "x": 80, "y": 1300, "w": 500, "h": 80, "label": "subtitle"},
        {"id": 3, "x": 50, "y": 200, "w": 700, "h": 80, "label": "subtitle"},
    ]

    assert service._select_subtitle_region(candidates, 1080, 1920) == {
        "x": 0,
        "y": 1300,
        "w": 756,
        "h": 80,
        "sigma": 12,
        "label": "subtitle",
    }


def test_watermark_vision_service_drops_subtitle_outside_bottom_40_percent() -> None:
    """Burned-in subtitles always sit in the bottom 40% of the frame.

    Anything higher (mid-screen scene text, top-strip logos misread as
    subtitle, etc.) must NOT be picked up — blurring those would obliterate
    real content. The threshold is ``y >= height * 0.6``.
    """
    service = WatermarkVisionService([])
    candidates = [
        # 1080×1920 portrait, height*0.6 == 1152.
        {"id": 1, "x": 0, "y": 1100, "w": 800, "h": 60, "label": "subtitle"},
        {"id": 2, "x": 0, "y": 800, "w": 800, "h": 60, "label": "subtitle"},
    ]

    assert service._select_subtitle_region(candidates, 1080, 1920) is None


def test_watermark_vision_service_keeps_subtitle_inside_bottom_40_percent() -> None:
    service = WatermarkVisionService([])
    candidates = [
        {"id": 1, "x": 0, "y": 1300, "w": 800, "h": 60, "label": "subtitle"},
    ]

    region = service._select_subtitle_region(candidates, 1080, 1920)
    assert region is not None
    assert region["y"] == 1300


def test_watermark_vision_service_rejects_low_confidence_or_bad_labels() -> None:
    service = WatermarkVisionService([])
    candidates = [
        {"id": 1, "x": 1, "y": 2, "w": 100, "h": 40, "label": "logo"},
        {"id": 2, "x": 5, "y": 6, "w": 80, "h": 20, "label": "watermark"},
    ]

    regions = service._parse_selection(
        '{"candidates":[{"id":1,"label":"face","score":0.9},'
        '{"id":1,"label":"logo","score":0.2},'
        '{"id":2,"label":"watermark","score":0.8}],"selected":[1,2]}',
        candidates,
    )

    assert regions == [{"x": 5, "y": 6, "w": 80, "h": 20, "sigma": 12, "label": "watermark", "confidence": 0.8}]


def test_select_best_region_returns_single_widest_centre_bottom_box() -> None:
    service = WatermarkVisionService([])
    # Across sampled frames: one real bottom subtitle plus two scene-text
    # false positives higher up. Only the widest centre-bottom box is returned.
    regions = [
        {"x": 163, "y": 827, "w": 756, "h": 95, "sigma": 12, "label": "subtitle"},
        {"x": 324, "y": 1683, "w": 756, "h": 48, "sigma": 12, "label": "subtitle"},
        {"x": 324, "y": 1302, "w": 600, "h": 65, "sigma": 12, "label": "subtitle"},
    ]

    best = service._select_best_region(regions)

    assert best is not None
    assert best["y"] == 1683
    assert best["w"] == 756


def test_select_best_region_prefers_text_label_over_logo() -> None:
    service = WatermarkVisionService([])
    regions = [
        {"x": 10, "y": 50, "w": 900, "h": 60, "sigma": 12, "label": "logo"},
        {"x": 100, "y": 1600, "w": 700, "h": 48, "sigma": 12, "label": "subtitle"},
    ]

    best = service._select_best_region(regions)

    assert best is not None
    assert best["label"] == "subtitle"


def test_select_best_region_empty_returns_none() -> None:
    service = WatermarkVisionService([])
    assert service._select_best_region([]) is None


def test_select_best_region_picks_consensus_cluster_over_one_off_outlier() -> None:
    """Box must appear in multiple frames to win, not be a single false hit.

    Scrape outputs one box per frame; the AI sometimes hallucinates a
    convincing-looking subtitle on a single frame. Cluster overlapping
    detections by IoU and pick the cluster with the most votes — a single
    outlier with high y but no support across frames is rejected.
    """
    service = WatermarkVisionService([])
    # 4 frames see the real bottom subtitle; 1 frame sees a higher false hit.
    real = {"x": 100, "y": 1500, "w": 700, "h": 60, "sigma": 12, "label": "subtitle"}
    real_drift = {"x": 105, "y": 1505, "w": 690, "h": 60, "sigma": 12, "label": "subtitle"}
    outlier = {"x": 200, "y": 1700, "w": 600, "h": 70, "sigma": 12, "label": "subtitle"}
    regions = [real, real_drift, real, real_drift, outlier]

    best = service._select_best_region(regions)

    assert best is not None
    # Outlier wins on y/w alone; consensus winner is the supported cluster.
    assert 90 <= best["x"] <= 110
    assert 1490 <= best["y"] <= 1510
    assert 680 <= best["w"] <= 710


def test_select_best_region_drops_singleton_when_majority_cluster_exists() -> None:
    """Singletons lose to any cluster of 2+ supporting frames."""
    service = WatermarkVisionService([])
    real = {"x": 100, "y": 1500, "w": 700, "h": 60, "label": "subtitle"}
    singleton = {"x": 50, "y": 1700, "w": 800, "h": 80, "label": "subtitle"}
    regions = [real, real, singleton]

    best = service._select_best_region(regions)

    assert best is not None
    assert best["y"] == 1500


def test_select_subtitle_region_accepts_30_percent_wide_box() -> None:
    """Real burned-in subtitles can be much narrower than 70% of frame width.

    The previous threshold of 10% was too low (missed false positives) and
    the post-pick width expansion forced everything to 70%, but the gating
    width threshold itself should match real-world subtitle widths around
    30-90%. Anything skinnier is almost certainly a logo strip.
    """
    service = WatermarkVisionService([])
    candidates = [
        # 1080×1920 portrait, height*0.6 == 1152.
        {"id": 1, "x": 200, "y": 1500, "w": 350, "h": 50, "label": "subtitle"},
    ]

    region = service._select_subtitle_region(candidates, 1080, 1920)

    assert region is not None
    assert region["y"] == 1500


def test_select_subtitle_region_drops_too_narrow_box() -> None:
    """Boxes narrower than 25% frame width are still rejected as logo-shaped."""
    service = WatermarkVisionService([])
    candidates = [
        {"id": 1, "x": 200, "y": 1500, "w": 200, "h": 50, "label": "subtitle"},
    ]

    assert service._select_subtitle_region(candidates, 1080, 1920) is None


def test_candidate_regions_scans_full_bottom_band(tmp_path: Path) -> None:
    """OpenCV must look at the whole bottom strip with the ``subtitle`` label.

    The earlier setup labelled corner detections as ``logo`` even when they
    fell on the bottom band, which lost real subtitles whose bounding box
    was off-centre or split across the corner regions. Add an explicit
    ``bottom`` source covering the bottom 15% of the frame and gate it as a
    ``subtitle`` candidate so detection is not solely contour-based.
    """
    frame = tmp_path / "frame.jpg"
    Image.new("RGB", (200, 100), color="white").save(frame)
    service = WatermarkVisionService([])

    sources = service._candidate_region_sources(width=200, height=100)

    bottom_strip = next((s for s in sources if s[0] == "bottom"), None)
    assert bottom_strip is not None, "expected a 'bottom' source covering the bottom band"
    label, x0, y0, x1, y1 = bottom_strip
    assert y0 >= int(100 * 0.85)
    assert y1 == 100
    assert x0 == 0 and x1 == 200


@pytest.mark.asyncio
async def test_watermark_vision_service_samples_non_silent_regions() -> None:
    service = WatermarkVisionService([], ffmpeg=_FFmpeg())

    timestamps = await service._sample_speech_timestamps("video.mp4", 10.0)

    assert timestamps
    assert all(1.0 <= value <= 10.0 for value in timestamps[:1])


@pytest.mark.asyncio
async def test_watermark_vision_service_samples_five_frames_for_consensus() -> None:
    """Always emit five timestamps so the consensus voter has enough ballots.

    Earlier code allowed as few as three samples. With three frames a
    single AI hallucination plus two real hits split the cluster vote and
    the wrong box wins. Five samples make the majority robust.
    """
    service = WatermarkVisionService([], ffmpeg=_FFmpeg())

    timestamps = await service._sample_speech_timestamps("video.mp4", 30.0)

    assert len(timestamps) == 5
