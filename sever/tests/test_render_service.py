from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sever.services.overlay_render_service import OverlayPlan, OverlayPlanEntry, OverlayRenderService
from sever.services.render_service import RenderService


class _FFmpeg:
    ffmpeg_path = "ffmpeg"
    ffprobe_path = "ffprobe"
    encoder = "h264_nvenc"
    use_gpu = True

    def __init__(
        self,
        *,
        video_duration: float = 4.0,
        audio_duration: float = 2.0,
        video_silence: tuple[float, float] = (0.0, 0.0),
        audio_silence: tuple[float, float] = (0.0, 0.0),
    ) -> None:
        self._durations = [video_duration, audio_duration]
        self._silences = [video_silence, audio_silence]

    async def get_duration(self, path: str) -> float:
        return self._durations.pop(0)

    async def detect_edge_silence(self, path: str, *, noise_threshold: int = -30, min_duration: float = 0.2) -> tuple[float, float]:
        return self._silences.pop(0)

    async def has_video_stream(self, path: str) -> bool:
        return True


class _Proc:
    returncode = 0

    async def communicate(self):
        return b"", b""


@pytest.mark.asyncio
async def test_overlay_render_blur_region_uses_valid_filter_labels(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={"background_blur": False, "blur_regions": [{"x": 10, "y": 20, "w": 30, "h": 12, "sigma": 18}]},
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "boxblur=3:3[blur0_tmp]" in filter_complex
    assert ";[blur0_tmp]scale=30:12[blur0_ov]" in filter_complex
    assert "[blur0_ov]overlay=10:20[v_after_blur0]" in filter_complex
    assert filter_complex.count("[blur0_ov]") == 2
    assert "boxblur=18:18,blur0_tmp" not in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_multiple_blur_regions_chain_sequentially(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={
            "background_blur": False,
            "blur_regions": [
                {"x": 10, "y": 20, "w": 30, "h": 12, "sigma": 18},
                {"x": 40, "y": 50, "w": 60, "h": 14, "sigma": 10},
            ],
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "[vbase]split=2[blur0_base][blur0_src]" in filter_complex
    assert "[blur0_base][blur0_ov]overlay=10:20[v_after_blur0]" in filter_complex
    assert "[v_after_blur0]split=2[blur1_base][blur1_src]" in filter_complex
    assert "[blur1_base][blur1_ov]overlay=40:50[v_after_blur1]" in filter_complex
    assert "[v_after_blur1]ass=" in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_forces_cpu_encoder_and_maps_nvenc_preset(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={
            "background_blur": False,
            "encoder": {"use_gpu": True, "preset": "p4", "crf": 26, "audio_bitrate": "160k", "fps": 30},
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    assert render_cmd[render_cmd.index("-c:v") + 1] == "libx264"
    assert render_cmd[render_cmd.index("-preset") + 1] == "veryfast"
    assert render_cmd[render_cmd.index("-crf") + 1] == "26"
    assert render_cmd[render_cmd.index("-b:a") + 1] == "160k"
    assert "-cq" not in render_cmd


@pytest.mark.asyncio
async def test_overlay_render_logo_uses_current_video_label(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    logo_path = tmp_path / "logo.png"
    logo_path.write_bytes(b"logo")

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={
            "background_blur": True,
            "blur_regions": [{"x": 10, "y": 20, "w": 30, "h": 12, "sigma": 18}],
            "logo": {"enabled": True, "path": str(logo_path)},
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "[v_after_blur0][logo]overlay=" in filter_complex
    assert "[vbase][logo]overlay=" not in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_clamps_blur_radius_to_region_size(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={"background_blur": False, "blur_regions": [{"x": 0, "y": 95, "w": 500, "h": 10, "sigma": 14}]},
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "boxblur=2:2[blur0_tmp]" in filter_complex
    assert "boxblur=14:14[blur0_tmp]" not in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_splits_video_label_before_blur_region_reuse(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={"background_blur": False, "blur_regions": [{"x": 10, "y": 20, "w": 30, "h": 12, "sigma": 18}]},
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "[vbase]split=2[blur0_base][blur0_src]" in filter_complex
    assert "[blur0_src]drawbox=" in filter_complex
    assert "[blur0_base][blur0_ov]overlay=10:20[v_after_blur0]" in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_ignores_enabled_logo_with_missing_path(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    ok = await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {
                "abs_start_ms": 0,
                "abs_end_ms": 1000,
                "tts_path": "/tmp/tts.mp3",
                "tts_duration_ms": 500,
                "translated_text": "xin chào",
            }
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={"background_blur": False, "logo": {"enabled": True, "path": str(tmp_path / "missing.png")}},
        total_duration_ms=1000,
    )

    assert ok is True
    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "[logo]" not in filter_complex


def test_overlay_subtitle_builder_skips_missing_translated_text(tmp_path: Path) -> None:
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0,
                abs_start_ms=0,
                abs_end_ms=1000,
                tts_path="/tmp/tts.mp3",
                tts_duration_ms=1000,
                translated_text=None,  # type: ignore[arg-type]
                plan_start_ms=0,
                plan_duration_ms=1000,
            )
        ],
        total_duration_ms=1000,
    )

    assert service._build_ass_subtitle(plan, {}, str(ass_path)) is True
    assert "Dialogue:" not in ass_path.read_text(encoding="utf-8")


def test_create_ass_file_uses_subtitle_outline_shadow_and_margins(tmp_path: Path) -> None:
    service = RenderService()
    ass_path = tmp_path / "subtitle.ass"

    service._create_ass_file(
        "Xin chào",
        3.0,
        str(ass_path),
        {
            "subtitle": {
                "font_family": "Arial",
                "font_size": 56,
                "font_color": "#FFFFFF",
                "outline_color": "#000000",
                "outline_width": 5,
                "shadow": 2,
                "margin_l": 30,
                "margin_r": 30,
                "margin_v": 90,
                "bold": True,
                "position": "bottom",
                "alignment": "center",
            }
        },
    )

    content = ass_path.read_text(encoding="utf-8")

    assert "Style: Main,Arial,56,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,30,30,90,1" in content


def test_create_ass_file_uses_manual_subtitle_position(tmp_path: Path) -> None:
    service = RenderService()
    ass_path = tmp_path / "subtitle.ass"

    service._create_ass_file(
        "Xin chào",
        3.0,
        str(ass_path),
        {"subtitle": {"position": "manual", "x": 960, "y": 840}},
    )

    content = ass_path.read_text(encoding="utf-8")

    assert "{\\pos(960,840)}Xin chào" in content


@pytest.mark.asyncio
async def test_render_service_skips_subtitle_filter_when_disabled(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "subtitle": {"enabled": False},
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "ass='" not in filter_complex
    assert "null[v]" in filter_complex


@pytest.mark.asyncio
async def test_render_service_subtitle_only_uses_original_clip_audio(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg(video_duration=4.0, audio_duration=4.0))

    ok = await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path=None,
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={"workflow": {"mode": "subtitle_only"}, "encoder": {"use_gpu": False}, "background_audio": {"enabled": True}},
    )

    assert ok is True
    cmd = calls[0]
    assert cmd.count("-i") == 1
    assert cmd[cmd.index("-i") + 1] == "/tmp/video.mp4"
    assert "-map" in cmd
    assert "0:a?" in cmd
    filter_complex = cmd[cmd.index("-filter_complex") + 1]
    assert "ass='" in filter_complex
    assert "amix" not in filter_complex


@pytest.mark.asyncio
async def test_render_service_smart_mode_uses_detected_silence_for_speed(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(
        _FFmpeg(
            video_duration=4.0,
            audio_duration=4.0,
            video_silence=(1.0, 1.0),
            audio_silence=(0.0, 0.0),
        )
    )

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "sync": {"mode": "smart", "min_additional_speed": 0.85, "max_additional_speed": 1.15, "safe_margin_seconds": 0.1},
            "background_audio": {"enabled": False},
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "setpts=(PTS-STARTPTS)*1.1764705882352942" in filter_complex


@pytest.mark.asyncio
async def test_render_service_builds_single_pass_cpu_command(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    ok = await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False, "preset": "veryfast", "crf": 26},
            "sync": {"mode": "fast"},
            "background_audio": {"enabled": False},
        },
    )

    assert ok is True
    cmd = calls[0]
    assert cmd.count("-filter_complex") == 1
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-preset") + 1] == "veryfast"
    assert cmd[cmd.index("-crf") + 1] == "26"
    assert "-fps_mode" in cmd and cmd[cmd.index("-fps_mode") + 1] == "cfr"
    assert "-r" in cmd and cmd[cmd.index("-r") + 1] == "30"
    filter_complex = cmd[cmd.index("-filter_complex") + 1]
    assert "setpts=" in filter_complex
    assert "ass='" in filter_complex
    assert "amix" not in filter_complex


@pytest.mark.asyncio
async def test_render_service_uses_cpu_preset_when_gpu_profile_preset_is_disabled(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    ok = await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False, "preset": "p4", "crf": 26},
            "sync": {"mode": "fast"},
            "background_audio": {"enabled": False},
        },
    )

    assert ok is True
    cmd = calls[0]
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-preset") + 1] == "veryfast"


@pytest.mark.asyncio
async def test_render_service_omits_heavy_filters_when_disabled(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="line1\nline2",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "sync": {"mode": "fast"},
            "background_audio": {"enabled": False},
            "logo": {"enabled": False},
            "lip_sync": {"enabled": False},
            "subtitle": {"font_size": 36, "font_color": "#00FF00"},
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "movie=" not in filter_complex
    assert "amix" not in filter_complex
    ass_path = output_path.with_suffix(".ass")
    assert not ass_path.exists()


@pytest.mark.asyncio
async def test_render_service_rescales_after_zoom_crop(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "output_scale": 720,
            "orientation": "horizontal",
            "zoom": 1.3,
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "crop=iw/1.3:ih/1.3" in filter_complex
    assert filter_complex.count("scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720") == 2


@pytest.mark.asyncio
async def test_render_service_prefers_manual_crop_over_zoom_crop(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "output_scale": 720,
            "orientation": "vertical",
            "zoom": 1.8,
            "crop_w": 640,
            "crop_h": 960,
            "crop_x": 12,
            "crop_y": 34,
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "crop=640:960:12:34" in filter_complex
    assert "crop=iw/1.8" not in filter_complex


@pytest.mark.asyncio
async def test_render_service_applies_percent_blur_regions(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "output_scale": 1080,
            "orientation": "vertical",
            "background_blur": False,
            "blur_regions": [{"x": 10, "y": 20, "w": 30, "h": 12, "sigma": 18}],
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "crop=324:230:108:384" in filter_complex
    assert "gblur=sigma=18:steps=3" in filter_complex
    assert "overlay=108:384" in filter_complex


@pytest.mark.asyncio
async def test_render_service_applies_background_blur(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "output_scale": 720,
            "orientation": "horizontal",
            "background_blur": True,
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "gblur=sigma=24:steps=3" in filter_complex
    assert "overlay=(W-w)/2:(H-h)/2" in filter_complex


@pytest.mark.asyncio
async def test_render_service_clamps_oversized_blur_regions(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "output_scale": 720,
            "orientation": "horizontal",
            "blur_regions": [{"x": 0, "y": 0, "w": 500, "h": 10, "sigma": 10}],
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "crop=1280:72:0:0,gblur=sigma=10:steps=3" in filter_complex
    assert "crop=6400" not in filter_complex


@pytest.mark.asyncio
async def test_render_service_defaults_background_audio_to_minus_30db(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={"encoder": {"use_gpu": False}},
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "volume=-30dB" in filter_complex
    assert "amix=inputs=2:duration=first:dropout_transition=2[a]" in filter_complex


def test_render_service_uses_legacy_active_speech_ratio_for_smart_sync() -> None:
    service = RenderService()

    speed_ratio = service._smart_sync_speed_ratio(
        video_duration=10.0,
        tts_duration=4.0,
        video_silence_start=2.0,
        video_silence_end=2.0,
        tts_silence_start=0.5,
        tts_silence_end=0.5,
        sync_config={"min_additional_speed": 0.85, "max_additional_speed": 1.15, "safe_margin_seconds": 0.1},
    )

    assert speed_ratio == pytest.approx(1.15)


@pytest.mark.asyncio
async def test_render_service_escapes_ass_path_with_single_quote(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_dir = tmp_path / "title's folder"
    output_dir.mkdir()
    output_path = output_dir / "out.mp4"

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={"encoder": {"use_gpu": False}, "background_audio": {"enabled": False}},
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "title's folder" not in filter_complex
    assert "sever-subtitle-" in filter_complex


@pytest.mark.asyncio
async def test_render_service_overlays_enabled_logo(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    output_path = tmp_path / "out.mp4"
    logo_path = tmp_path / "logo.png"
    logo_path.write_bytes(b"logo")

    async def fake_exec(*cmd, stdout=None, stderr=None):
        calls.append(list(cmd))
        output_path.write_bytes(b"rendered")
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    service = RenderService(_FFmpeg())

    await service.render_segment(
        video_path="/tmp/video.mp4",
        audio_path="/tmp/audio.mp3",
        subtitle_text="xin chào",
        output_path=str(output_path),
        render_config={
            "encoder": {"use_gpu": False},
            "background_audio": {"enabled": False},
            "logo": {
                "enabled": True,
                "path": str(logo_path),
                "scale": 0.4,
                "opacity": 0.6,
                "position": "top-right",
                "margin_h": 20,
                "margin_v": 20,
            },
        },
    )

    filter_complex = calls[0][calls[0].index("-filter_complex") + 1]
    assert "movie='" in filter_complex
    assert "colorchannelmixer=aa=0.6" in filter_complex
    assert "overlay=W-w-20:20" in filter_complex
    assert filter_complex.index("[vbase]") < filter_complex.index("overlay=W-w-20:20")


def _single_entry_plan(start_ms: float, duration_ms: float, total_ms: float) -> OverlayPlan:
    return OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0,
                abs_start_ms=start_ms,
                abs_end_ms=start_ms + duration_ms,
                tts_path="/tmp/tts.mp3",
                tts_duration_ms=duration_ms,
                translated_text="xin chao",
                plan_start_ms=start_ms,
                plan_duration_ms=duration_ms,
            )
        ],
        total_duration_ms=total_ms,
    )


def test_build_mute_mask_default_pad_widens_region_by_300ms_each_side() -> None:
    service = OverlayRenderService(_FFmpeg())
    # Speech from 2.0s to 4.0s; default pad 0.3s widens duck to [1.7, 4.3].
    plan = _single_entry_plan(2000.0, 2000.0, 10000.0)

    expr = service._build_mute_mask(plan, volume=0.0316227766)

    assert "between(t,1.700,4.300)" in expr


def test_build_mute_mask_pad_and_fade_are_configurable() -> None:
    service = OverlayRenderService(_FFmpeg())
    plan = _single_entry_plan(2000.0, 2000.0, 10000.0)

    # Wider window: 0.6s pad each side -> duck region [1.4, 4.6]; 0.2s fade edges.
    expr = service._build_mute_mask(plan, volume=0.0316227766, pad_s=0.6, fade_s=0.2)

    assert "between(t,1.400,4.600)" in expr
    # Fade ramp ends 0.2s inside the padded start (1.4 + 0.2 = 1.6).
    assert "1.600" in expr


def test_build_mute_mask_volume_zero_fully_silences_speech_region() -> None:
    service = OverlayRenderService(_FFmpeg())
    plan = _single_entry_plan(2000.0, 2000.0, 10000.0)

    # volume=0.0 hard-silences the original under speech (no audible residual).
    expr = service._build_mute_mask(plan, volume=0.0)

    assert "0.0000000000" in expr
    # Outside the speech region the original still passes through at full volume.
    assert expr.rstrip("'").endswith(",1)")
