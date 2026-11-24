from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.hwaccel import HWAccelConfig
from sever.services.overlay_render_service import OverlayPlan, OverlayRenderService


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
    run_command = AsyncMock(return_value=(b"", b""))
    service = _service(monkeypatch, [2], run_command)

    assert await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    command = run_command.await_args.args[0]
    assert command[command.index("-gpu") + 1] == "2"
    assert run_command.await_count == 1


@pytest.mark.asyncio
async def test_render_single_pass_tries_alternate_gpu_after_failure(monkeypatch) -> None:
    run_command = AsyncMock(side_effect=[RuntimeError("GPU 0 failed"), (b"", b"")])
    service = _service(monkeypatch, [0, 1], run_command)

    assert await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    commands = [call.args[0] for call in run_command.await_args_list]
    assert [command[command.index("-gpu") + 1] for command in commands] == ["0", "1"]


@pytest.mark.asyncio
async def test_render_single_pass_empty_candidates_delegates_cpu_fallback_to_runner(monkeypatch) -> None:
    run_command = AsyncMock(return_value=(b"", b""))
    service = _service(monkeypatch, [], run_command)

    assert await service._render_single_pass("source.mp4", [], "out.mp4", {"subtitle": {"enabled": False}}, 1000)

    command = run_command.await_args.args[0]
    assert "h264_nvenc" in command
    assert "-gpu" not in command
    assert run_command.await_count == 1
