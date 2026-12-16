"""Static-slideshow detector: synthetic static vs moving clips."""

from __future__ import annotations

import subprocess

import pytest

from sever.config.static import resolve_ffmpeg_path
from sever.services.static_video_detector import detect


def _make(tmp_path, name, video_filter, seconds=20):
    path = tmp_path / name
    subprocess.run(
        [resolve_ffmpeg_path(), "-y", "-v", "error",
         "-f", "lavfi", "-i", video_filter,
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=20",
         "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
         str(path)],
        check=True, capture_output=True,
    )
    return str(path)


def test_static_color_video_is_detected(tmp_path):
    path = _make(tmp_path, "static.mp4", "color=c=blue:s=320x180:r=25:d=20")
    assert detect(path, use_vision=False)["static"] is True


def test_slideshow_with_cuts_is_detected(tmp_path):
    # Three 6.6s stills = hard cuts but no motion in between.
    graph = (
        "color=c=red:s=320x180:r=25:d=6.6[a];"
        "color=c=green:s=320x180:r=25:d=6.6[b];"
        "color=c=blue:s=320x180:r=25:d=6.6[c];[a][b][c]concat=n=3:v=1:a=0"
    )
    path = _make(tmp_path, "slideshow.mp4", graph)
    result = detect(path, use_vision=False)
    assert result["static"] is True
    assert result["hard_cuts"] >= 1


def test_moving_video_is_not_static(tmp_path):
    path = _make(tmp_path, "motion.mp4", "testsrc2=s=320x180:r=25:d=20")
    assert detect(path, use_vision=False)["static"] is False


def test_missing_file_reports_reason():
    result = detect("/nonexistent/video.mp4", use_vision=False)
    assert result["static"] is False
    assert result["reason"] == "missing_file"


def test_vision_verdict_wins_for_cut_heavy_slideshow(tmp_path, monkeypatch):
    """Alternating still panels defeat frame-diff; the vision verdict decides."""
    from PIL import Image
    from sever.services import static_video_detector as svd

    path = tmp_path / "panels.mp4"
    path.write_bytes(b"x")
    images = [
        Image.new("RGB", (320, 180), (255 * (i % 2), 0, 0)) for i in range(72)
    ]
    monkeypatch.setattr(svd, "_sample_images", lambda *_a, **_k: images)
    monkeypatch.setattr(svd, "_ask_vision", lambda _p: {
        "vision_static": True, "vision_confidence": 0.97,
        "vision_reason": "still comic panels", "vision_model": "test",
    })
    result = svd.detect(str(path), samples=72, use_vision=True)
    assert result["heuristic_static"] is False
    assert result["static"] is True
    assert result["reason"].endswith("(vision)")


def test_low_confidence_vision_falls_back_to_heuristic(tmp_path, monkeypatch):
    path = _make(tmp_path, "motion2.mp4", "testsrc2=s=320x180:r=25:d=12")
    from sever.services import static_video_detector as svd
    monkeypatch.setattr(svd, "_ask_vision", lambda _p: {
        "vision_static": True, "vision_confidence": 0.4, "vision_reason": "unsure",
    })
    monkeypatch.setattr(svd, "make_montage", lambda *_a, **_k: "x.jpg")
    result = svd.detect(path, use_vision=True)
    assert result["static"] is False
    assert result["reason"] == "motion"


def test_frozen_feed_stays_static_even_if_vision_says_motion(tmp_path, monkeypatch):
    """Plain colour slideshows confuse the vision model; heuristic covers them."""
    path = _make(tmp_path, "frozen.mp4", "color=c=teal:s=320x180:r=25:d=12")
    from sever.services import static_video_detector as svd
    monkeypatch.setattr(svd, "_ask_vision", lambda _p: {
        "vision_static": False, "vision_confidence": 0.98, "vision_reason": "colour blocks move",
    })
    result = svd.detect(path, use_vision=True)
    assert result["heuristic_static"] is True
    assert result["static"] is True


def test_motion_intro_then_static_body_is_static(tmp_path, monkeypatch):
    """Real films open with motion; image-story rest must still be caught."""
    from PIL import Image
    from sever.services import static_video_detector as svd

    path = tmp_path / "intro_then_static.mp4"
    path.write_bytes(b"x")
    frames = []
    for i in range(72):
        if i < 24:
            frames.append(Image.new("RGB", (320, 180), (255 * (i % 2), 0, 0)))
        else:
            frames.append(Image.new("RGB", (320, 180), (30, 30, 30)))
    monkeypatch.setattr(svd, "_sample_images", lambda *_a, **_k: frames)
    result = svd.detect(str(path), samples=72, use_vision=False)
    assert result["static_window_fraction"] >= 0.6
    assert result["static"] is True
    assert result["reason"].endswith("(heuristic)")


def test_vision_majority_overrides_motion_heuristic(tmp_path, monkeypatch):
    from PIL import Image
    from sever.services import static_video_detector as svd

    path = tmp_path / "mixed.mp4"
    path.write_bytes(b"x")
    frames = [
        Image.new("RGB", (320, 180), (255 * (i % 2), 0, 0)) for i in range(72)
    ]
    monkeypatch.setattr(svd, "_sample_images", lambda *_a, **_k: frames)
    verdicts = [
        {"vision_static": False, "vision_confidence": 0.9, "vision_reason": "motion", "vision_model": "t"},
        {"vision_static": True, "vision_confidence": 0.9, "vision_reason": "still", "vision_model": "t"},
        {"vision_static": True, "vision_confidence": 0.9, "vision_reason": "still", "vision_model": "t"},
    ]
    monkeypatch.setattr(svd, "_ask_vision", lambda _p: verdicts.pop(0))
    result = svd.detect(str(path), samples=72, use_vision=True)
    assert result["heuristic_static"] is False
    assert result["vision_static_votes"] == 2
    assert result["static"] is True

def test_temporal_motion_vetoes_vision_static(tmp_path, monkeypatch):
    """Sparse montages of animation/camera movement must not be called slideshow."""
    from PIL import Image
    from sever.services import static_video_detector as svd

    path = tmp_path / "animated.mp4"
    path.write_bytes(b"x")
    frames = [Image.new("RGB", (320, 180), (255 * (i % 2), 0, 0)) for i in range(72)]
    monkeypatch.setattr(svd, "_sample_images", lambda *_a, **_k: frames)
    monkeypatch.setattr(svd, "_sample_motion_windows", lambda *_a, **_k: [18.8, 11.8, 4.1])
    monkeypatch.setattr(svd, "_ask_vision", lambda _p: {
        "vision_static": True, "vision_confidence": 0.95,
        "vision_reason": "cinematic stills with cuts", "vision_model": "test",
    })
    result = svd.detect(str(path), samples=72, use_vision=True)
    assert result["motion_detected"] is True
    assert result["static"] is False
    assert result["reason"] == "motion (temporal probe)"
