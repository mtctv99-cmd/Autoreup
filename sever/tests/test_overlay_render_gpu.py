from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.hwaccel import HWAccelConfig
from sever.services.overlay_render_service import (
    OverlayPlan,
    OverlayRenderError,
    OverlayRenderService,
    _classify_overlay_error,
)


def _service(monkeypatch, candidates: list[int], run_command: AsyncMock):
    from sever.core import hwaccel

    monkeypatch.setattr(hwaccel, "get_nvenc_candidate_gpus", lambda: candidates)
    monkeypatch.setattr(hwaccel, "pick_best_nvenc_gpu", lambda: candidates[0] if candidates else 1)
    runner = SimpleNamespace(
        hwaccel=HWAccelConfig.for_encoder("h264_nvenc"),
        ffmpeg_path="ffmpeg",
        get_dimensions=AsyncMock(return_value=(0, 0)),
        _run_command=run_command,
    )
    service = OverlayRenderService.__new__(OverlayRenderService)
    service._ffmpeg = runner
    service._build_overlay_plan = lambda *args: OverlayPlan()
    service._build_tts_track = AsyncMock(return_value=True)
    service._cleanup_temp_dir = lambda *_: None
    return service


@pytest.mark.asyncio
async def test_render_single_pass_respects_configured_gpu_pin(monkeypatch) -> None:
    monkeypatch.setenv("SEVER_RENDER_GPU", "2")
    run_command = AsyncMock(return_value=(b"", b""))
    service = _service(monkeypatch, [2], run_command)

    assert await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    command = run_command.await_args.args[0]
    assert command[command.index("-gpu") + 1] == "2"
    assert run_command.await_count == 1


@pytest.mark.asyncio
async def test_render_single_pass_auto_mode_delegates_gpu_failover_to_runner(monkeypatch) -> None:
    monkeypatch.setenv("SEVER_RENDER_GPU", "auto")
    run_command = AsyncMock(return_value=(b"", b""))
    service = _service(monkeypatch, [0, 1], run_command)

    assert await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    command = run_command.await_args.args[0]
    assert "-gpu" not in command
    assert run_command.await_count == 1


@pytest.mark.parametrize(
    ("message", "category"),
    [
        ("NVENC capacity limit reached (all eligible GPU slots busy)", "nvenc_capacity"),
        ("OpenEncodeSessionEx failed: incompatible client key (21)", "nvenc_session"),
        ("NVENC capacity check: OpenEncodeSessionEx failed: incompatible client key (21)", "nvenc_session"),
        ("Hardware encoder failed (x). CPU fallback disabled", "nvenc_session"),
        ("FFmpeg timed out after 1200s", "ffmpeg_timeout"),
        ("segment 137 cannot fit at tempo <= 1.25; shortage_ms=371", "tempo_unfit"),
        ("Missing original vocals stem", "missing_artifact"),
        ("some unexpected filter graph problem", "render_failed"),
    ],
)
def test_classify_overlay_error_categories(message, category):
    assert _classify_overlay_error(RuntimeError(message)) == category


@pytest.mark.asyncio
async def test_render_single_pass_raises_typed_category_on_last_gpu_failure(monkeypatch) -> None:
    run_command = AsyncMock(side_effect=RuntimeError("OpenEncodeSessionEx failed: incompatible client key (21)"))
    service = _service(monkeypatch, [1], run_command)

    with pytest.raises(OverlayRenderError) as raised:
        await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    assert raised.value.category == "nvenc_session"
    assert "category=nvenc_session" in str(raised.value)


@pytest.mark.asyncio
async def test_render_single_pass_empty_candidates_delegates_cpu_fallback_to_runner(monkeypatch) -> None:
    run_command = AsyncMock(return_value=(b"", b""))
    service = _service(monkeypatch, [], run_command)

    assert await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    command = run_command.await_args.args[0]
    assert "h264_nvenc" in command
    assert "-gpu" not in command
    assert run_command.await_count == 1
