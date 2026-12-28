import pytest
from pathlib import Path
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


def test_build_overlay_plan_default_cap_allows_135x_fit():
    """Default cap is 1.4x: a 1.35x overflow now fits instead of failing."""
    service = OverlayRenderService.__new__(OverlayRenderService)
    segments = [
        {"abs_start_ms": 0.0, "abs_end_ms": 2000.0, "tts_duration_ms": 2700.0,
         "tts_path": "/tmp/a.mp3", "translated_text": "Câu dài"},
        {"abs_start_ms": 2100.0, "abs_end_ms": 5000.0, "tts_duration_ms": 1000.0,
         "tts_path": "/tmp/b.mp3", "translated_text": "Câu ngắn"},
    ]
    plan = service._build_overlay_plan(segments, 5000.0, {"overlay": {"min_gap_keep_ms": 100}})
    assert plan.entries[0].atempo == pytest.approx(1.35, abs=0.01)
    assert plan.entries[0].plan_duration_ms == pytest.approx(2000.0, abs=5.0)


def test_build_overlay_plan_stretches_video_for_unfittable_tts():
    """Overflow beyond the atempo cap widens the timeline instead of failing."""
    service = OverlayRenderService.__new__(OverlayRenderService)
    segments = [
        {"abs_start_ms": 0.0, "abs_end_ms": 2000.0, "tts_duration_ms": 6000.0,
         "tts_path": "/tmp/a.mp3", "translated_text": "Câu rất dài"},
        {"abs_start_ms": 2100.0, "abs_end_ms": 5000.0, "tts_duration_ms": 1000.0,
         "tts_path": "/tmp/b.mp3", "translated_text": "Câu ngắn"},
    ]
    plan, factor, scaled, total = service._build_overlay_plan_with_stretch(
        segments, 5000.0, {"overlay": {"max_atempo": 1.4, "max_video_stretch": 1.5}}
    )
    assert factor > 1.0
    assert total == pytest.approx(5000.0 * factor)
    assert scaled[0]["abs_end_ms"] == pytest.approx(2000.0 * factor)
    assert plan.entries[0].atempo <= 1.4 + 1e-6
    assert plan.entries[1].plan_start_ms >= 2100.0 * factor - 1.0


def test_unfittable_tts_falls_back_to_lenient_plan():
    """Beyond the stretch cap, keep the legacy placement instead of failing."""
    service = OverlayRenderService.__new__(OverlayRenderService)
    segments = [
        {"abs_start_ms": 0.0, "abs_end_ms": 2000.0, "tts_duration_ms": 12000.0,
         "tts_path": "/tmp/a.mp3", "translated_text": "Câu cực dài"},
        {"abs_start_ms": 2100.0, "abs_end_ms": 5000.0, "tts_duration_ms": 1000.0,
         "tts_path": "/tmp/b.mp3", "translated_text": "Câu ngắn"},
    ]
    plan, factor, scaled, total = service._build_overlay_plan_with_stretch(
        segments, 5000.0,
        {"overlay": {"max_atempo": 1.4, "max_video_stretch": 1.5, "lenient_fit": True}},
    )
    assert factor == 1.0
    assert len(plan.entries) == 2
    assert plan.entries[0].atempo <= 1.4 + 1e-6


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

def _schedule(durations, starts, total, gap=100):
    service = OverlayRenderService.__new__(OverlayRenderService)
    return service._build_overlay_plan([
        dict(abs_start_ms=start, abs_end_ms=start + 1000,
             tts_duration_ms=duration, tts_path='unused.wav')
        for start, duration in zip(starts, durations)
    ], total, {'overlay': {'min_gap_keep_ms': gap}})


def test_complete_suffix_overflow_fails():
    with pytest.raises(ValueError, match=r'segment 0.*shortage_ms=2771.4'):
        _schedule([4000] * 3, [0, 2000, 4000], 6000)


def test_borrow_later_slack_without_rejecting_feasible_schedule():
    plan = _schedule([4000, 1000], [0, 2000], 6000)
    assert len(plan.entries) == 2
    assert plan.entries[0].plan_duration_ms == pytest.approx(4000 / 1.4, abs=5.0)
    assert plan.entries[1].plan_start_ms == pytest.approx(4000 / 1.4 + 100, abs=5.0)
    assert plan.entries[-1].plan_start_ms + plan.entries[-1].plan_duration_ms <= 6000


def test_exact_boundary_and_configured_gap():
    plan = _schedule([2500, 2500], [0, 2100], 4100)
    first, last = plan.entries
    assert first.plan_start_ms == 0
    assert last.plan_start_ms - first.plan_duration_ms == pytest.approx(100)
    assert last.plan_start_ms + last.plan_duration_ms == pytest.approx(4100)


def test_twenty_two_normal_utterances_keep_onsets():
    starts = [i * 2000 for i in range(22)]
    plan = _schedule([1000] * 22, starts, 44000)
    assert [e.plan_start_ms for e in plan.entries] == starts
    assert all(e.atempo == 1 for e in plan.entries)


def test_late_utterance_never_moves_before_source_onset():
    from sever.services.qc_service import AudioQualityError
    with pytest.raises(AudioQualityError) as caught:
        _schedule([2000], [9000], 10000)
    assert caught.value.quality_state == "failed_quality"


@pytest.mark.asyncio
async def test_real_overlay_retains_final_identifiable_tone_and_tail(tmp_path):
    import subprocess
    import numpy as np
    from sever.config.static import resolve_ffmpeg_path
    from sever.core.audio_native import decode_audio
    from sever.services.qc_service import AudioQualityError
    service = OverlayRenderService()
    segments = []
    for i, frequency in enumerate((440, 660, 880)):
        path = tmp_path / f"tone-{frequency}.wav"
        subprocess.run([resolve_ffmpeg_path(), "-y", "-f", "lavfi", "-i",
                        f"sine=frequency={frequency}:sample_rate=48000:duration=1", str(path)], check=True, capture_output=True)
        segments.append(dict(abs_start_ms=i*2000, abs_end_ms=i*2000+1000,
                             tts_duration_ms=1000, tts_path=str(path)))
    plan = service._build_overlay_plan(segments, 6000, {})
    output = tmp_path / "rendered.wav"
    assert await service._build_tts_track(plan, 6000, str(output))
    samples, rate = decode_audio(str(output))
    metrics = {"duration_seconds": len(samples)/rate, "tones": []}
    for i, frequency in enumerate((440, 660, 880)):
        edge = samples[int((i*2+.8)*rate):int((i*2+.95)*rate)].reshape(-1)
        spectrum = np.abs(np.fft.rfft(edge))
        peak = float(np.fft.rfftfreq(len(edge), 1/rate)[np.argmax(spectrum)])
        rms = float(np.sqrt(np.mean(edge**2)))
        assert abs(peak-frequency) < 10
        assert rms > .05
        metrics["tones"].append(dict(frequency=frequency, tail_peak_hz=peak, tail_rms=rms))
    assert metrics["duration_seconds"] == pytest.approx(6, abs=.02)
    impossible = [dict(s, tts_duration_ms=4000) for s in segments]
    with pytest.raises(AudioQualityError):
        service._build_overlay_plan(impossible, 6000, {})
    # Deterministic offline evidence shared with the release validation report.
    import json, shutil
    evidence = Path(__file__).resolve().parents[3] / "out/audio-audit-2026-12-10/resume-validation"
    evidence.mkdir(parents=True, exist_ok=True)
    shutil.copy2(output, evidence / "overlay-final-tone-tail.wav")
    (evidence / "overlay-tail-metrics.json").write_text(json.dumps(metrics, indent=2))


def test_heavy_telea_regions_demote_to_boxblur():
    """Chunks with more regions than the limit skip Telea to avoid timeouts."""
    telea = [{"x": i, "y": 0, "w": 10, "h": 10} for i in range(101)]
    remaining, blurred = OverlayRenderService._demote_heavy_telea(telea, [], 100)
    assert remaining == []
    assert len(blurred) == 101
    remaining, blurred = OverlayRenderService._demote_heavy_telea(telea[:100], [], 100)
    assert len(remaining) == 100
    assert blurred == []
