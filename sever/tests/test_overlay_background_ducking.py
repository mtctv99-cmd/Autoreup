"""Background ducking: speech regions must drop the original track below the dub."""

from __future__ import annotations

from sever.services.overlay_render_service import (
    OverlayPlan,
    OverlayPlanEntry,
    OverlayRenderService,
    _db_to_linear,
    _volume_to_linear,
)


def _entry(index: int, start_s: float, end_s: float, tts_ms: float) -> OverlayPlanEntry:
    entry = OverlayPlanEntry(
        segment_index=index,
        abs_start_ms=start_s * 1000.0,
        abs_end_ms=end_s * 1000.0,
        tts_path=f"seg_{index}.mp3",
        tts_duration_ms=tts_ms,
        translated_text="xin chào",
    )
    entry.plan_start_ms = entry.abs_start_ms
    entry.plan_duration_ms = tts_ms
    return entry


def _service() -> OverlayRenderService:
    return OverlayRenderService.__new__(OverlayRenderService)


def test_volume_parsing():
    assert _volume_to_linear("-20dB") == 0.1
    assert _volume_to_linear("-6") == 10 ** (-6 / 20)
    assert _volume_to_linear(0.5) == 0.5
    assert _volume_to_linear("") == 1.0
    assert _db_to_linear(6.0) == 1.0  # gains are clamped: ducking only


def test_flat_volume_when_mute_in_speech_disabled():
    plan = OverlayPlan(entries=[_entry(0, 1.0, 2.0, 900.0)])
    svc = _service()
    filt = svc._build_background_filter(
        plan, {"mute_original_in_speech": False}, {"volume": "-20dB"}, True
    )
    assert filt == "volume=-20dB"


def test_disabled_background_mutes_track():
    plan = OverlayPlan(entries=[_entry(0, 1.0, 2.0, 900.0)])
    svc = _service()
    assert svc._build_background_filter(plan, {}, {"volume": "-20dB"}, False) == "volume=0"


def test_speech_regions_duck_below_background():
    plan = OverlayPlan(entries=[_entry(0, 2.0, 4.0, 900.0)])
    svc = _service()
    filt = svc._build_background_filter(
        plan,
        {"mute_original_in_speech": True},
        {"volume": "-20dB", "duck_db": -20.0, "duck_pad_ms": 300.0, "duck_fade_ms": 150.0},
        True,
    )
    # background 0.1 outside, 0.1 * 0.1 inside, region padded 300ms on each side
    assert filt.startswith("volume=eval=frame:volume='")
    assert "between(t,1.700,4.300)" in filt
    assert "0.1000000000" in filt
    assert "0.0100000000" in filt


def test_duck_depth_follows_configured_db():
    plan = OverlayPlan(entries=[_entry(0, 2.0, 4.0, 900.0)])
    svc = _service()
    filt = svc._build_background_filter(
        plan, {}, {"volume": "-12dB", "duck_db": -18.0}, True
    )
    base = 10 ** (-12 / 20)
    inside = base * 10 ** (-18 / 20)
    assert f"{base:.10f}" in filt
    assert f"{inside:.10f}" in filt


def test_no_entries_keeps_flat_volume():
    svc = _service()
    assert svc._build_background_filter(OverlayPlan(), {}, {"volume": "-20dB"}, True) == "volume=-20dB"


def test_large_plan_chains_filters():
    entries = [_entry(i, 1.0 + i * 3.0, 1.4 + i * 3.0, 400.0) for i in range(70)]
    svc = _service()
    filt = svc._build_background_filter(OverlayPlan(entries=entries), {}, {"volume": "-20dB"}, True)
    assert filt.count("eval=frame") > 1
