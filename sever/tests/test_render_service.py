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
    # Delogo is applied on the untouched source ([0:v]) BEFORE the reframe, so
    # the detector coordinates stay aligned with the watermark.
    assert "[0:v]delogo=x=10:y=20:w=30:h=12[vsrcdelogo0]" in filter_complex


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
    # Region delogo happens on the source first and chains sequentially.
    assert "[0:v]delogo=x=10:y=20:w=30:h=12[vsrcdelogo0]" in filter_complex
    assert "[vsrcdelogo0]delogo=x=40:y=50:w=60:h=14[vsrcdelogo1]" in filter_complex
    # The delogoed source then feeds the scale/crop transform and ass overlay.
    assert "ass=" in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_applies_blur_to_source_frame_before_transform(tmp_path: Path) -> None:
    """Wide subtitle boxes are delogoed on the source, not dropped.

    Regression: the watermark detector reports coordinates in source space.
    With a portrait render profile (target 1080×1920 from a 1920×1080 source)
    a wide region like ``x=576,w=1344`` overflowed the *target* width, so the
    old code dropped it and the burned-in subtitle stayed visible. Applying the
    delogo on the source frame first (where the region fits) keeps it covered.
    """
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def get_dimensions(self, path: str) -> tuple[int, int]:
            return 1920, 1080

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
            "orientation": "vertical",
            "output_scale": 1080,
            "zoom": 1.3,
            "flip": True,
            "background_blur": True,
            "blur_regions": [
                {"x": 576, "y": 747, "w": 1344, "h": 63, "sigma": 12, "label": "subtitle"},
            ],
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]

    # The wide region fits the 1920-wide source, so it IS delogoed — on [0:v]
    # before the portrait reframe — and clamped to fit the source frame with band=1 border margin.
    # rx=576, ry=747 -> rw=min(1344, 1920-1-576)=1343->1342, rh=min(63, 1080-1-747)=63->62
    assert "[0:v]delogo=x=576:y=747:w=1342:h=62[vsrcdelogo0]" in filter_complex
    # Reframe + subtitles still run afterwards.
    assert "[vbase]" in filter_complex
    assert "ass=" in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_keeps_blur_when_region_fits_target_frame(tmp_path: Path) -> None:
    """Regions inside the target frame still get the blur overlay."""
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
            "blur_regions": [{"x": 10, "y": 20, "w": 30, "h": 12, "sigma": 18}],
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "[0:v]delogo=x=10:y=20:w=30:h=12[vsrcdelogo0]" in filter_complex



@pytest.mark.asyncio
async def test_overlay_render_standardizes_output_and_maps_nvenc_preset_on_cpu(tmp_path: Path) -> None:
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
    # Standardized chunk output: AAC 44.1kHz stereo, yuv420p, 30fps CFR.
    assert render_cmd[render_cmd.index("-ar") + 1] == "44100"
    assert render_cmd[render_cmd.index("-ac") + 1] == "2"
    assert render_cmd[render_cmd.index("-r") + 1] == "30"
    assert render_cmd[render_cmd.index("-pix_fmt") + 1] == "yuv420p"


@pytest.mark.asyncio
async def test_overlay_render_uses_nvenc_when_runner_detects_it(tmp_path: Path) -> None:
    from sever.core.hwaccel import HWAccelConfig

    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"
        hwaccel = HWAccelConfig.for_encoder("h264_nvenc")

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
            "encoder": {"preset": "p4", "crf": 26, "audio_bitrate": "160k", "fps": 30},
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    assert render_cmd[render_cmd.index("-c:v") + 1] == "h264_nvenc"
    assert render_cmd[render_cmd.index("-preset") + 1] == "p4"
    assert render_cmd[render_cmd.index("-cq") + 1] == "26"
    assert "-crf" not in render_cmd
    assert render_cmd[render_cmd.index("-pix_fmt") + 1] == "yuv420p"


@pytest.mark.asyncio
async def test_overlay_render_qsv_injects_device_flags_and_hwupload(tmp_path: Path) -> None:
    from sever.core.hwaccel import HWAccelConfig

    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"
        hwaccel = HWAccelConfig.for_encoder("h264_qsv")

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
            "encoder": {"preset": "p4", "crf": 26, "audio_bitrate": "160k", "fps": 30},
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    assert render_cmd[render_cmd.index("-init_hw_device") + 1] == "qsv=hw"
    assert render_cmd[render_cmd.index("-c:v") + 1] == "h264_qsv"
    assert render_cmd[render_cmd.index("-global_quality") + 1] == "26"
    assert "-pix_fmt" not in render_cmd
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert filter_complex.endswith(",format=nv12,hwupload[video_out]")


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
    # Region delogo runs on the source first; the reframe output is [vbase] and
    # the logo overlays on that post-transform label.
    assert "[vbase][logo]overlay=" in filter_complex
    assert "[0:v]delogo=x=10:y=20:w=30:h=12[vsrcdelogo0]" in filter_complex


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
    # Clamped with band=1 border margin (rx=0 -> 1)
    assert "[0:v]delogo=x=1:y=95:w=500:h=10[vsrcdelogo0]" in filter_complex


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
    # Delogo consumes and produces linear stream without split/overlay nodes.
    assert "[0:v]delogo=x=10:y=20:w=30:h=12[vsrcdelogo0]" in filter_complex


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


def test_build_mute_mask_volume_zero_fully_silences_speech_region() -> None:
    service = OverlayRenderService(_FFmpeg())
    plan = _single_entry_plan(2000.0, 2000.0, 10000.0)

    # volume=0.0 hard-silences the original under speech (no audible residual).
    expr = service._build_mute_mask(plan, volume=0.0)

    assert "0.0000000000" in expr


def test_escape_ass_dialogue_neutralizes_braces_and_backslash() -> None:
    raw = "a {b} c \\d e\nf"
    escaped = OverlayRenderService._escape_ass_dialogue(raw)
    assert escaped == "a \\{b\\} c \\\\d e\\Nf"


def test_build_ass_subtitle_escapes_braces_in_translated_text(tmp_path: Path) -> None:
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    plan.entries[0].translated_text = "giá {khuyến mãi} 50%"

    assert service._build_ass_subtitle(plan, {}, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    assert "giá \\{khuyến mãi\\} 50%" in content
    assert "Dialogue:" in content


def test_build_ass_subtitle_playres_follows_vertical_target_dimensions(tmp_path: Path) -> None:
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    config = {"orientation": "vertical", "output_scale": 1080}

    assert service._build_ass_subtitle(plan, config, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in content
    assert "PlayResY: 1920" in content
    assert "PlayResX: 1920\nPlayResY: 1080" not in content


def test_build_overlay_plan_shared_gap_borrow_is_split_between_neighbors() -> None:
    service = OverlayRenderService(_FFmpeg())
    # Two 1s windows separated by a 1s gap [1000,2000]; both TTS overflow.
    # Each neighbour may claim at most half of the shared gap, so their combined
    # borrow into [1000,2000] can never exceed the gap (no double-counting).
    segments = [
        {"abs_start_ms": 0.0, "abs_end_ms": 1000.0, "tts_path": "/tmp/a.mp3",
         "tts_duration_ms": 2000.0, "translated_text": "a"},
        {"abs_start_ms": 2000.0, "abs_end_ms": 3000.0, "tts_path": "/tmp/b.mp3",
         "tts_duration_ms": 2000.0, "translated_text": "b"},
    ]
    gap_ms = 1000.0
    plan = service._build_overlay_plan(segments, 4000.0, {"overlay": {"max_atempo": 1.15, "min_gap_keep_ms": 0}})
    left, right = plan.entries[0], plan.entries[1]
    # Each side borrows at most half the shared gap...
    assert left.borrow_right_ms <= gap_ms / 2.0 + 1e-6
    assert right.borrow_left_ms <= gap_ms / 2.0 + 1e-6
    # ...so the two borrowed regions in the gap don't overlap each other.
    assert left.borrow_right_ms + right.borrow_left_ms <= gap_ms + 1e-6


def test_build_overlay_plan_boundary_gap_can_be_claimed_in_full() -> None:
    service = OverlayRenderService(_FFmpeg())
    # Single segment [1000,4000] (window 3000) ending exactly at the video end,
    # so the right gap is 0 and all overflow must come from the 1000ms lead-in
    # boundary gap. Because boundary gaps are not split, the segment can claim
    # the full 1000ms; a halved interior gap would cap this at 500ms.
    segments = [
        {"abs_start_ms": 1000.0, "abs_end_ms": 4000.0, "tts_path": "/tmp/a.mp3",
         "tts_duration_ms": 4800.0, "translated_text": "a"},
    ]
    plan = service._build_overlay_plan(segments, 4000.0, {"overlay": {"max_atempo": 1.0, "min_gap_keep_ms": 0}})
    entry = plan.entries[0]
    assert entry.borrow_left_ms == pytest.approx(1000.0)


def test_build_tts_track_batch_normalizes_rate_and_pads_by_duration(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    entries = [
        OverlayPlanEntry(
            segment_index=0, abs_start_ms=0, abs_end_ms=1000,
            tts_path="/tmp/a.mp3", tts_duration_ms=1000, translated_text="a",
            plan_start_ms=0, plan_duration_ms=1000,
        )
    ]
    asyncio.run(service._build_tts_track_batch(entries, 2000.0, str(tmp_path / "out.wav")))
    filter_complex = calls[-1][calls[-1].index("-filter_complex") + 1]
    assert "aresample=48000" in filter_complex
    assert "apad=whole_dur=2.000" in filter_complex
    assert "whole_len=" not in filter_complex
    assert "alimiter=limit=0.98[out]" in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_skips_ass_filter_when_subtitle_disabled(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class _Runner:
        ffmpeg_path = "ffmpeg"

        async def _run_command(self, cmd: list[str], timeout: int) -> None:
            calls.append(cmd)

    service = OverlayRenderService(_Runner())
    await service._render_single_pass(
        source_video="/tmp/source.mp4",
        segments=[
            {"abs_start_ms": 0, "abs_end_ms": 1000, "tts_path": "/tmp/tts.mp3",
             "tts_duration_ms": 500, "translated_text": "xin chào"}
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={"background_blur": False, "subtitle": {"enabled": False}},
        total_duration_ms=1000,
    )
    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "ass='" not in filter_complex
    assert "null[video_out]" in filter_complex


def test_build_mute_mask_covers_original_window_around_centered_tts() -> None:
    service = OverlayRenderService(_FFmpeg())
    # Original speech window [2.0,4.0]; short TTS (1s) centred at [2.5,3.5].
    plan = OverlayPlan(
        entries=[
            OverlayPlanEntry(
                segment_index=0, abs_start_ms=2000.0, abs_end_ms=4000.0,
                tts_path="/tmp/tts.mp3", tts_duration_ms=1000.0, translated_text="x",
                plan_start_ms=2500.0, plan_duration_ms=1000.0,
            )
        ],
        total_duration_ms=10000.0,
    )
    expr = service._build_mute_mask(plan, volume=0.0, pad_s=0.0, fade_s=0.0)
    # Duck should span the full original window [2.0,4.0], not just TTS [2.5,3.5].
    assert "between(t,2.000,4.000)" in expr


def test_build_ass_subtitle_horizontal_1080_is_byte_identical_to_legacy_canvas(tmp_path: Path) -> None:
    # 16:9 at 1080p -> target 1920x1080 -> both scale factors are 1.0, so font
    # size / margins / manual position are unchanged from the authored values.
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    config = {
        "orientation": "horizontal",
        "output_scale": 1080,
        "subtitle": {"font_size": 40, "margin_v": 50, "margin_l": 20, "margin_r": 20, "position": "bottom"},
    }
    assert service._build_ass_subtitle(plan, config, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1920" in content and "PlayResY: 1080" in content
    # Style fields keep authored values: Fontsize=40, MarginL=20, MarginR=20, MarginV=50.
    assert "Style: Main,Arial,40," in content
    assert ",20,20,50,1" in content


def test_build_ass_subtitle_scales_font_to_preserve_legacy_size_on_720(tmp_path: Path) -> None:
    # 16:9 at 720p -> target 1280x720 -> vertical scale 720/1080 = 0.667.
    # Authored font 30 on the legacy 1080 canvas rendered at 720 == 20px; the new
    # PlayRes=720 canvas must therefore carry Fontsize=20 to match.
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    config = {
        "orientation": "horizontal",
        "output_scale": 720,
        "subtitle": {"font_size": 30, "margin_v": 50, "position": "bottom"},
    }
    assert service._build_ass_subtitle(plan, config, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1280" in content and "PlayResY: 720" in content
    assert "Style: Main,Arial,20," in content  # 30 * 720/1080


def test_build_ass_subtitle_vertical_scales_font_and_manual_position(tmp_path: Path) -> None:
    # 9:16 at 1080 -> target 1080x1920 -> h scale 1080/1920=0.5625, v scale 1920/1080=1.778.
    # Font 24 -> 43; manual x default 960 -> 540 (centre of 1080); y 709 -> 1260.
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    config = {
        "orientation": "vertical",
        "output_scale": 1080,
        "subtitle": {"font_size": 24, "position": "manual", "x": None, "y": 709},
    }
    assert service._build_ass_subtitle(plan, config, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in content and "PlayResY: 1920" in content
    assert "Style: Main,Arial,43," in content
    assert "{\\pos(540,1260)}" in content


def test_build_ass_subtitle_auto_position_above_detected_blur_box(tmp_path: Path) -> None:
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    config = {
        "output_scale": 1080,
        "subtitle": {"font_size": 24, "margin_v": 50, "position": "bottom"},
        "_subtitle_auto_box": {"y": 980, "h": 80},
    }
    assert service._build_ass_subtitle(plan, config, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    assert "PlayResX: 1920" in content and "PlayResY: 1080" in content
    # With zoom=1.0 (default) + no crop → sub_inside_box=True.
    # Translated sub rendered INSIDE the blur box via \\an5\\pos() with Middle-Center.
    # box_x=0, box_w=1920 → center_x=960
    # box_y=980, box_h=80 → center_y = round(980 + 80/2) = 1020
    assert "{\\an5\\pos(960,1020)}" in content
    # Keep profile font size; the detected box height should not inflate subtitles.
    assert "Fontsize=24," in content or "Arial,24," in content


def test_build_ass_subtitle_auto_position_ignores_top_box(tmp_path: Path) -> None:
    service = OverlayRenderService(_FFmpeg())
    ass_path = tmp_path / "subtitles.ass"
    plan = _single_entry_plan(0.0, 1000.0, 1000.0)
    config = {
        "output_scale": 1080,
        "subtitle": {"font_size": 24, "margin_v": 50, "position": "bottom"},
        "_subtitle_auto_box": {"y": 100, "h": 60},
    }
    assert service._build_ass_subtitle(plan, config, str(ass_path)) is True
    content = ass_path.read_text(encoding="utf-8")
    # Still uses profile default (scaled): margin_v = 50 * 1080/1080 = 50
    assert ",50," in content
    # font_size = 24 * 1080/1080 = 24
    assert "Arial,24," in content


@pytest.mark.asyncio
async def test_overlay_render_applies_color_grading_eq_and_unsharp(tmp_path: Path) -> None:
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
            "color_grading": {
                "enabled": True,
                "eq": {
                    "enabled": True,
                    "contrast": 1.05,
                    "brightness": 0.02,
                    "saturation": 1.1,
                    "gamma": 1.0,
                },
                "unsharp": {
                    "enabled": True,
                    "luma_msize_x": 5,
                    "luma_msize_y": 5,
                    "luma_amount": 0.8,
                },
            },
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert "eq=contrast=1.050:brightness=0.020:saturation=1.100:gamma=1.000" in filter_complex
    assert "unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount=0.80" in filter_complex
    assert "[vcolor]" in filter_complex
    assert "alimiter=limit=0.98" in filter_complex


@pytest.mark.asyncio
async def test_overlay_render_color_grading_lut3d_applies_file(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    lut_file = tmp_path / "test.cube"
    lut_file.write_text("TITLE test\nLUT_3D_SIZE 2\n")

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
            "color_grading": {
                "enabled": True,
                "lut3d": {
                    "enabled": True,
                    "cube_path": str(lut_file),
                    "interp": "tetrahedral",
                },
            },
        },
        total_duration_ms=1000,
    )

    render_cmd = calls[-1]
    filter_complex = render_cmd[render_cmd.index("-filter_complex") + 1]
    assert f"lut3d=file='{str(lut_file)}':interp=tetrahedral" in filter_complex
    assert "[vcolor]" in filter_complex

