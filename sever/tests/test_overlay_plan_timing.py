import pytest
from sever.services.overlay_render_service import OverlayRenderService, OverlayPlanEntry


def test_build_overlay_plan_anchors_to_speech_onset_no_centering_delay():
    """Verify that when TTS is shorter than the speech window, plan_start anchors

    directly to abs_start instead of being centered and delayed by (window - tts) / 2.
    """
    service = OverlayRenderService.__new__(OverlayRenderService)
    segments = [
        {
            "abs_start_ms": 1000.0,
            "abs_end_ms": 5000.0,  # 4.0s window
            "tts_duration_ms": 1500.0,  # 1.5s TTS
            "tts_path": "/tmp/dummy.mp3",
            "translated_text": "Xin chào",
        }
    ]
    plan = service._build_overlay_plan(segments, 10000.0, {})
    assert len(plan.entries) == 1
    entry = plan.entries[0]

    # Must start directly at abs_start_ms (1000.0), NOT at 1000 + (4000-1500)/2 = 2250.0
    assert entry.plan_start_ms == 1000.0
    assert entry.plan_duration_ms == 1500.0
    assert entry.atempo == 1.0


def test_build_overlay_plan_respects_higher_atempo_headroom():
    """Verify that overflowing TTS can speed up cleanly up to max_atempo (1.25)."""
    service = OverlayRenderService.__new__(OverlayRenderService)
    segments = [
        {
            "abs_start_ms": 1000.0,
            "abs_end_ms": 3000.0,  # 2.0s window
            "tts_duration_ms": 2400.0,  # 2.4s TTS -> needs atempo 1.2
            "tts_path": "/tmp/dummy1.mp3",
            "translated_text": "Câu 1",
        },
        {
            "abs_start_ms": 3100.0,  # Next segment only 100ms away
            "abs_end_ms": 5000.0,
            "tts_duration_ms": 1500.0,
            "tts_path": "/tmp/dummy2.mp3",
            "translated_text": "Câu 2",
        },
    ]
    config = {"overlay": {"max_atempo": 1.25, "min_gap_keep_ms": 100}}
    plan = service._build_overlay_plan(segments, 10000.0, config)
    assert len(plan.entries) == 2

    # Segment 0: available span is 3100 - 100 - 1000 = 2000ms.
    # needed_atempo = 2400 / 2000 = 1.2.
    # Since 1.2 <= 1.25, it fits without pushing segment 1!
    e0 = plan.entries[0]
    assert e0.atempo == pytest.approx(1.2, abs=0.01)
    assert e0.plan_duration_ms == pytest.approx(2000.0, abs=5.0)

    # Segment 1 starts exactly at its abs_start_ms (3100.0) without drift!
    e1 = plan.entries[1]
    assert e1.plan_start_ms == pytest.approx(3100.0, abs=1.0)
