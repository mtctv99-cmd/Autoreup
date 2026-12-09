from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from sever.services.watermark_vision_service import WatermarkVisionService


class _FFmpeg:
    ffmpeg_path = "ffmpeg"

    def __init__(self, duration: float = 30.0, size: tuple[int, int] = (1080, 1920)) -> None:
        self._duration = duration
        self._size = size
        self.extracted: list[float] = []

    async def get_duration(self, path: str) -> float:
        return self._duration

    async def get_dimensions(self, path: str) -> tuple[int, int]:
        return self._size

    async def _run_command(self, cmd: list[str], timeout: int):
        ts = float(cmd[cmd.index("-ss") + 1])
        self.extracted.append(ts)
        Image.new("RGB", self._size).save(Path(cmd[-1]))
        return b"", b""


def _ocr_box(x: int, y: int, w: int, h: int, text: str = "字", score: float = 0.95):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]], text, score


def test_sample_timestamps_are_evenly_spaced_across_video() -> None:
    service = WatermarkVisionService(sample_count=4)

    timestamps = service._sample_timestamps(100.0)

    assert timestamps == [20.0, 40.0, 60.0, 80.0]


def test_detect_text_boxes_maps_ocr_polygons_to_rectangles() -> None:
    def fake_ocr(path: str):
        return [_ocr_box(100, 1500, 700, 60, "这里的水位", 0.99)], None

    service = WatermarkVisionService(ocr=fake_ocr)

    boxes = service._detect_text_boxes("frame.jpg")

    assert boxes == [
        {
            "x": 100,
            "y": 1500,
            "w": 700,
            "h": 60,
            "score": 0.99,
            "text": "这里的水位",
            "polygon": [[100, 1500], [800, 1500], [800, 1560], [100, 1560]],
        }
    ]


def test_vote_regions_keeps_band_present_in_enough_frames() -> None:
    service = WatermarkVisionService(min_vote_ratio=0.5, min_score=0.6)
    sub = {"x": 100, "y": 1500, "w": 700, "h": 60, "score": 0.99, "text": "sub"}
    sub_drift = {"x": 105, "y": 1508, "w": 690, "h": 60, "score": 0.98, "text": "sub"}
    # 3 of 4 frames see the subtitle band; one frame is empty.
    per_frame = [[sub], [sub_drift], [sub], []]

    regions = service._vote_regions(per_frame, 1080, 1920)

    assert len(regions) == 1
    region = regions[0]
    assert region["label"] == "subtitle"
    assert region["sigma"] == 12
    # Subtitle band must be widened to ~70% width and centred.
    assert region["w"] == int(1080 * 0.7)
    assert region["x"] == (1080 - region["w"]) // 2
    assert region["y"] <= 1500


def test_vote_regions_drops_one_off_scene_text() -> None:
    service = WatermarkVisionService(min_vote_ratio=0.45, min_score=0.6)
    sub = {"x": 100, "y": 1500, "w": 700, "h": 60, "score": 0.99, "text": "sub"}
    scene = {"x": 300, "y": 400, "w": 200, "h": 80, "score": 0.99, "text": "noise"}
    # subtitle in 4 frames, scene text in a single frame only
    per_frame = [[sub], [sub], [sub], [sub, scene]]

    regions = service._vote_regions(per_frame, 1080, 1920)

    assert len(regions) == 1
    assert 380 <= regions[0]["y"] + regions[0]["h"] / 2 or regions[0]["y"] >= 1400


def test_vote_regions_drops_low_score_and_narrow_boxes() -> None:
    service = WatermarkVisionService(min_vote_ratio=0.4, min_score=0.6, min_width_ratio=0.04)
    low_score = {"x": 100, "y": 1500, "w": 700, "h": 60, "score": 0.3, "text": "x"}
    narrow = {"x": 100, "y": 1700, "w": 10, "h": 60, "score": 0.99, "text": "x"}
    per_frame = [[low_score, narrow], [low_score, narrow], [low_score, narrow]]

    regions = service._vote_regions(per_frame, 1080, 1920)

    assert regions == []


def test_vote_regions_empty_returns_empty() -> None:
    service = WatermarkVisionService()

    assert service._vote_regions([], 1080, 1920) == []


def test_vote_regions_returns_multiple_persistent_bands() -> None:
    service = WatermarkVisionService(min_vote_ratio=0.5, min_score=0.6)
    watermark = {"x": 850, "y": 80, "w": 180, "h": 50, "score": 0.95, "text": "logo"}
    subtitle = {"x": 100, "y": 1500, "w": 700, "h": 60, "score": 0.99, "text": "sub"}
    per_frame = [[watermark, subtitle], [watermark, subtitle], [watermark, subtitle]]

    regions = service._vote_regions(per_frame, 1080, 1920)

    assert len(regions) == 2
    ys = sorted(r["y"] for r in regions)
    assert ys[0] < 200
    assert ys[1] > 1400


@pytest.mark.asyncio
async def test_detect_regions_end_to_end_with_fake_ocr() -> None:
    ff = _FFmpeg(duration=30.0, size=(1080, 1920))

    def fake_ocr(path: str):
        return [_ocr_box(120, 1520, 680, 64, "这里的水位肉眼可见", 0.99)], None

    service = WatermarkVisionService(ffmpeg=ff, ocr=fake_ocr, sample_count=5)

    regions = await service.detect_regions(video_path="video.mp4", job_data={})

    assert len(ff.extracted) == 5
    assert len(regions) == 1
    region = regions[0]
    assert region["label"] == "subtitle"
    assert region["y"] <= 1520
    assert region["w"] >= 680
    assert "_votes" not in region


@pytest.mark.asyncio
async def test_detect_regions_returns_empty_for_zero_duration() -> None:
    ff = _FFmpeg(duration=0.0)
    service = WatermarkVisionService(ffmpeg=ff, ocr=lambda path: ([], None))

    regions = await service.detect_regions(video_path="video.mp4", job_data={})

    assert regions == []


@pytest.mark.asyncio
async def test_detect_regions_returns_empty_when_no_text_detected() -> None:
    ff = _FFmpeg(duration=20.0)
    service = WatermarkVisionService(ffmpeg=ff, ocr=lambda path: ([], None), sample_count=4)

    regions = await service.detect_regions(video_path="video.mp4", job_data={})

    assert regions == []


@pytest.mark.asyncio
async def test_detect_segment_subtitles_bridges_gaps_and_pads() -> None:
    ff = _FFmpeg(duration=20.0, size=(1280, 720))

    def fake_ocr(path: str):
        return [_ocr_box(200, 600, 400, 40, "中文字幕", 0.99)], None

    service = WatermarkVisionService(ffmpeg=ff, ocr=fake_ocr)
    segments = [
        {"abs_start_ms": 1000, "abs_end_ms": 2000, "text": "seg0"},
        {"abs_start_ms": 2500, "abs_end_ms": 4000, "text": "seg1"},  # Gap = 0.5s <= merge_gap_s (2.0s)
        {"abs_start_ms": 7000, "abs_end_ms": 9000, "text": "seg2"},  # Gap = 3.0s > merge_gap_s
    ]

    res = await service.detect_segment_subtitles(video_path="video.mp4", segments=segments)

    assert len(res) == 3
    # Seg0 starts with lead-in padding (1.0 - 1.2 -> clamped to 0.0)
    assert res[0]["start_s"] == 0.0
    # Seg0 and Seg1 are bridged seamlessly at mid_t = (2.0 + 2.5)/2 = 2.25
    assert res[0]["end_s"] == 2.25
    assert res[1]["start_s"] == 2.25
    # Gap 3.0s is now inside merge_gap_s (6.0s): seg1/seg2 bridge at
    # mid_t = (4.0 + 7.0)/2 = 5.5 instead of exposing the source subtitle.
    assert res[1]["end_s"] == 5.5
    assert res[2]["start_s"] == 5.5
    # Last segment keeps lead-out padding (9.0 + 1.2 = 10.2)
    assert res[2]["end_s"] == 10.2
    # Vertical strip Y and H are locked
    assert res[0]["y"] == res[1]["y"] == res[2]["y"]
    assert res[0]["h"] == res[1]["h"] == res[2]["h"]


@pytest.mark.asyncio
async def test_refine_regions_with_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    service = WatermarkVisionService()
    regions = [
        {"x": 10, "y": 10, "w": 100, "h": 30, "text": "@channel_logo", "label": "logo"},
        {"x": 100, "y": 900, "w": 300, "h": 40, "text": "nhân vật nói chuyện", "label": "subtitle"},
        {"x": 50, "y": 300, "w": 80, "h": 20, "text": "Quán Cơm", "label": "logo"},
        {"x": 20, "y": 120, "w": 150, "h": 35, "text": "Zalo 0988xxx tuyển sinh", "label": "logo"},
    ]

    async def fake_get_shared_tier_configs():
        return [
            {"provider": "ollama", "model": "llama", "base_url": "http://ollama:11434"},  # Should be skipped!
            {"provider": "proxyapi", "model": "gemini", "base_url": "http://proxy:8080/v1"},
        ]

    monkeypatch.setattr("sever.config.dynamic.get_shared_tier_configs", fake_get_shared_tier_configs)

    # Mock aiohttp ClientSession post
    ai_response = json.dumps([
        {"id": 0, "category": "watermark_logo"},
        {"id": 1, "category": "subtitle"},
        {"id": 2, "category": "scene_text"},  # Must be dropped!
        {"id": 3, "category": "ad_text"},  # Must be kept as logo/watermark!
    ])

    class _MockResponse:
        status = 200
        async def json(self):
            return {"choices": [{"message": {"content": ai_response}}]}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass

    class _MockSession:
        def post(self, url, **kwargs):
            assert "ollama" not in url  # Verify ollama is never invoked
            return _MockResponse()
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass

    import aiohttp
    monkeypatch.setattr(aiohttp, "ClientSession", _MockSession)

    refined = await service._refine_regions_with_ai(regions, width=1080, height=1000)

    # Region 2 (Quán Cơm - scene_text) must be dropped
    assert len(refined) == 3
    assert refined[0]["label"] == "logo"
    assert refined[0]["text"] == "@channel_logo"
    assert refined[1]["label"] == "subtitle"
    assert refined[1]["text"] == "nhân vật nói chuyện"
    assert refined[2]["label"] == "logo"
    assert refined[2]["text"] == "Zalo 0988xxx tuyển sinh"




@pytest.mark.asyncio
async def test_segment_sample_budget_spreads_across_segments(tmp_path: Path) -> None:
    ff = _FFmpeg(duration=45.0, size=(1280, 720))
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"frame")
    seen: list[float] = []

    def fake_ocr(path: str):
        return [_ocr_box(200, 600, 400, 40, "中文字幕", 0.99)], None

    service = WatermarkVisionService(ffmpeg=ff, ocr=fake_ocr)

    async def fake_extract(video_path: str, timestamps: list[float]):
        seen.extend(timestamps)
        return [frame]

    service._extract_frames = fake_extract  # type: ignore[method-assign]
    segments = [
        {"abs_start_ms": i * 1000, "abs_end_ms": i * 1000 + 800, "text": f"seg{i}"}
        for i in range(40)
    ]

    res = await service.detect_segment_subtitles(
        video_path="video.mp4", segments=segments, max_samples=16
    )

    assert len(seen) == 16
    sampled_segments = {min(39, max(0, int(t))) for t in seen}
    # Old equidistant downsampling touched only ~5 segments; round-robin must
    # cover most of the budget so segment transitions are actually sampled.
    assert len(sampled_segments) >= 12
    assert len(res) == 40


def test_select_longest_segment_midpoints_picks_top_longest() -> None:
    segments = [
        {"abs_start_ms": 1000, "abs_end_ms": 2000, "text": "Ngắn"},
        {"abs_start_ms": 5000, "abs_end_ms": 9000, "text": "Câu thoại rất dài số một để kiểm tra chiều ngang phụ đề"},
        {"abs_start_ms": 15000, "abs_end_ms": 19000, "text": "Câu thoại rất dài số hai dài hơn nữa để đo khung boxblur"},
        {"abs_start_ms": 25000, "abs_end_ms": 26000, "text": "Ừ"},
        {"abs_start_ms": 30000, "abs_end_ms": 34000, "text": "Câu thoại dài số ba cũng rất dài"},
    ]
    mids = WatermarkVisionService.select_longest_segment_midpoints(segments, sample_count=3)
    assert mids == [7.0, 17.0, 32.0]


@pytest.mark.asyncio
async def test_detect_global_subtitle_box_from_segments_merges_and_filters_noise(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    video.write_bytes(b"mp4")
    f0 = tmp_path / "f0.jpg"
    f1 = tmp_path / "f1.jpg"
    f2 = tmp_path / "f2.jpg"
    for f in (f0, f1, f2):
        f.write_bytes(b"jpg")

    ff = _FFmpeg(duration=120.0, size=(1280, 720))

    def fake_ocr(path: str):
        p = Path(path).name
        if p == "f0.jpg":
            # 1 dòng sub + 1 chữ bảng hiệu lẻ ở giữa ảnh
            return [_ocr_box(220, 610, 600, 44, "sub line 1", 0.98), _ocr_box(50, 390, 120, 30, "noise", 0.9)], None
        if p == "f1.jpg":
            # Câu sub dài nhất (rộng từ 140 đến 1140)
            return [_ocr_box(140, 612, 1000, 46, "very long subtitle line", 0.99)], None
        return [_ocr_box(260, 608, 700, 42, "sub line 3", 0.97)], None

    service = WatermarkVisionService(ffmpeg=ff, ocr=fake_ocr)

    async def fake_extract(video_path: str, timestamps: list[float]):
        return [f0, f1, f2]

    service._extract_frames = fake_extract  # type: ignore[method-assign]
    segments = [
        {"abs_start_ms": 10000, "abs_end_ms": 14000, "text": "Câu dài 1 " * 6},
        {"abs_start_ms": 30000, "abs_end_ms": 34000, "text": "Câu dài 2 " * 8},
        {"abs_start_ms": 60000, "abs_end_ms": 64000, "text": "Câu dài 3 " * 7},
    ]

    box = await service.detect_global_subtitle_box_from_segments(
        video_path=str(video), segments=segments, sample_count=3
    )
    assert box is not None
    assert box["label"] == "subtitle"
    assert box["inpaint_type"] == "boxblur"
    # Phải bao trọn câu dài nhất (x: 140..1140, y: 608..658) + padding, không dính noise ở y=390
    assert box["x"] <= 140
    assert box["x"] + box["w"] >= 1140
    assert box["y"] >= 580
    assert not f0.exists() and not f1.exists() and not f2.exists()

