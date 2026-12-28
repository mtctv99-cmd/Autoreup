from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.workers.overlay_chunk_worker import OverlayChunkInput, OverlayChunkWorker


@pytest.fixture(autouse=True)
def explicit_render_profile_zoom(monkeypatch):
    """These frame-policy fixtures select native scale independently of app defaults."""
    from sever.workers import overlay_chunk_worker

    get_config = overlay_chunk_worker.get_render_config
    async def native_scale_config(profile_id):
        config = dict(await get_config(profile_id))
        config["zoom"] = 1.0
        return config
    monkeypatch.setattr(overlay_chunk_worker, "get_render_config", native_scale_config)


def test_overlay_chunk_merges_detected_blur_regions_with_profile_regions() -> None:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    render_config = {"blur_regions": [{"x": 1, "y": 2, "w": 3, "h": 4, "sigma": 5}], "zoom": 1.0}
    job_data = {
        "watermark_blur_regions": json.dumps([
            {"x": 10, "y": 20, "w": 30, "h": 40, "sigma": 12},
        ])
    }

    merged = worker._merge_detected_blur_regions(render_config, job_data)

    assert merged["blur_regions"] == [
        {"x": 1, "y": 2, "w": 3, "h": 4, "sigma": 5},
        {"x": 10, "y": 20, "w": 30, "h": 40, "sigma": 12},
    ]
    assert render_config["blur_regions"] == [{"x": 1, "y": 2, "w": 3, "h": 4, "sigma": 5}]
    assert merged["_subtitle_auto_box"] == {"x": 10, "y": 20, "w": 30, "h": 40}


def test_overlay_chunk_no_detected_regions_skips_auto_box() -> None:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    render_config = {"zoom": 1.0}
    job_data = {}
    merged = worker._merge_detected_blur_regions(render_config, job_data)
    assert "_subtitle_auto_box" not in merged
    assert merged["blur_regions"] == []


@pytest.mark.asyncio
async def test_overlay_chunk_accepts_speechless_chunk(tmp_path: Path) -> None:
    from sever.services.overlay_render_service import OverlayRenderService

    source_video = tmp_path / "source.mp4"
    output_path = tmp_path / "overlay" / "chunk_0040.mp4"
    source_video.write_bytes(b"speechless-video")

    mock_service = OverlayRenderService.__new__(OverlayRenderService)

    async def _fake_render(source, segments, output, config, duration):
        Path(output).write_bytes(b"RENDERED_PASSTHROUGH")
        return True

    mock_service._render_single_pass = _fake_render

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = mock_service
    stage_input = OverlayChunkInput(
        job_id="job-1",
        chunk_index=40,
        source_video=str(source_video),
        segments=[],
        output_path=str(output_path),
        render_config={},
        duration_ms=2360.0,
    )

    await worker.validate_preconditions(stage_input)
    output = await worker.execute_stage(stage_input)

    assert output.output_path == str(output_path)
    assert output_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_zoom", [1.0, 1.3])
async def test_overlay_chunk_preserves_profile_zoom_when_target_has_no_zoom(tmp_path: Path, monkeypatch, profile_zoom) -> None:
    from unittest.mock import AsyncMock

    fake_video = tmp_path / "c.mp4"
    fake_video.write_bytes(b"video")

    async def fake_get_upload_target(cid):
        return {"channel_name": "Test", "zoom": None}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)
    monkeypatch.setattr(
        "sever.workers.overlay_chunk_worker.get_render_config",
        AsyncMock(return_value={"zoom": profile_zoom}),
    )
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = AsyncMock()
    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "target_channels": json.dumps(["cid1"]),
        "render_profile_id": "zoom_720p",
        "output_dir": str(tmp_path),
    })
    worker._blackboard.get_chunk_fields = AsyncMock(return_value={
        "video_chunk_path": str(fake_video),
        "duration_ms": "1000",
    })
    worker._blackboard.get_segment_fields = AsyncMock(return_value={})

    inp = await worker.load_input({"job_id": "j1", "chunk_index": 0})
    assert inp.render_config["zoom"] == profile_zoom


def _make_worker(tmp_path):
    from unittest.mock import AsyncMock
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = AsyncMock()
    return worker


@pytest.mark.asyncio
async def test_overlay_chunk_keeps_youtube_native_frame_and_audio_policy(tmp_path, monkeypatch):
    worker = _make_worker(tmp_path)
    fake_video = tmp_path / "chunk_0.mp4"
    fake_video.write_bytes(b"video")

    async def fake_get_target(cid):
        return {
            "id": cid,
            "platform": "youtube",
            "channel_name": "YT Channel",
            "language": "vi",
            "zoom": None,  # unset -> base render config zoom 1.0
        }

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_target)

    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "profile_id": "0",
        "target_channels": json.dumps(["yt-channel-1"]),
        "output_dir": str(tmp_path),
    })
    worker._blackboard.get_chunk_fields = AsyncMock(return_value={
        "video_chunk_path": str(fake_video),
        "duration_ms": "1000",
    })
    worker._blackboard.get_segment_fields = AsyncMock(return_value={})

    inp = await worker.load_input({"job_id": "j1", "chunk_index": 0, "language": "vi"})
    assert inp.render_config["zoom"] == 1.0
    assert inp.render_config["target_aspect_ratio"] == "original"
    assert inp.render_config["background_audio"]["enabled"] is False
    assert inp.render_config["background_audio"]["volume"] == "0"
    assert inp.render_config["flip"] is True


@pytest.mark.asyncio
async def test_overlay_chunk_keeps_tiktok_native_frame_and_audio(tmp_path, monkeypatch):
    worker = _make_worker(tmp_path)
    fake_video = tmp_path / "chunk_0.mp4"
    fake_video.write_bytes(b"video")

    async def fake_get_target(cid):
        return {
            "id": cid,
            "platform": "tiktok",
            "channel_name": "TikTok Channel",
            "language": "vi",
            "zoom": None,
        }

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_target)

    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "profile_id": "0",
        "target_channels": json.dumps(["tt-channel-1"]),
        "output_dir": str(tmp_path),
    })
    worker._blackboard.get_chunk_fields = AsyncMock(return_value={
        "video_chunk_path": str(fake_video),
        "duration_ms": "1000",
    })
    worker._blackboard.get_segment_fields = AsyncMock(return_value={})

    inp = await worker.load_input({"job_id": "j1", "chunk_index": 0, "language": "vi"})
    assert inp.render_config["zoom"] == 1.0
    assert inp.render_config["target_aspect_ratio"] == "original"
    assert inp.render_config["background_audio"]["enabled"] is True
    assert inp.render_config["background_audio"]["volume"] == "-20dB"
    assert inp.render_config["flip"] is False


def test_target_dimensions_keep_native_frame():
    from sever.services.overlay_render_service import OverlayRenderService

    # Aspect-ratio overrides are ignored: every source keeps its native frame.
    config_vert = {"_source_w": 1080, "_source_h": 1920, "target_aspect_ratio": "3:4"}
    assert OverlayRenderService._target_dimensions(config_vert) == (1080, 1920)

    config_horiz = {"_source_w": 852, "_source_h": 480, "target_aspect_ratio": "3:4"}
    assert OverlayRenderService._target_dimensions(config_horiz) == (852, 480)

    config_yt = {"_source_w": 852, "_source_h": 480, "target_aspect_ratio": "16:9"}
    assert OverlayRenderService._target_dimensions(config_yt) == (852, 480)


@pytest.mark.asyncio
async def test_prepare_dynamic_subtitle_regions_binds_speech_timestamps(tmp_path: Path):
    from unittest.mock import AsyncMock
    from sever.services.watermark_vision_service import WatermarkVisionService

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    mock_watermark = AsyncMock(spec=WatermarkVisionService)
    mock_watermark.detect_segment_subtitles = AsyncMock(return_value=[
        {
            "segment_index": 0,
            "start_s": 0.5,
            "end_s": 2.5,
            "x": 100,
            "y": 600,
            "w": 800,
            "h": 50,
            "label": "subtitle",
        },
        {
            "segment_index": 1,
            "start_s": 5.0,
            "end_s": 8.0,
            "x": 100,
            "y": 600,
            "w": 800,
            "h": 50,
            "label": "subtitle",
        },
    ])
    worker._watermark_service = mock_watermark

    stage_input = OverlayChunkInput(
        job_id="job_dyn_test",
        chunk_index=0,
        source_video=str(tmp_path / "chunk.mp4"),
        segments=[
            {"abs_start_ms": 1000, "abs_end_ms": 2000, "text": "hello"},
            {"abs_start_ms": 5500, "abs_end_ms": 7500, "text": "world"},
        ],
        output_path=str(tmp_path / "out.mp4"),
        render_config={
            "remove_sub": True,
            "remove_watermark": True,
            "blur_regions": [
                {"x": 10, "y": 10, "w": 100, "h": 50, "label": "logo"},
                {"x": 100, "y": 600, "w": 800, "h": 50, "label": "subtitle"},
            ],
            "_subtitle_auto_box": {"x": 100, "y": 600, "w": 800, "h": 50},
        },
        duration_ms=10000.0,
    )

    new_config = await worker._prepare_dynamic_subtitle_regions(stage_input)

    # Subtitle region replaced with dynamic speech spans, logo region preserved untouched
    assert len(new_config["blur_regions"]) == 3
    logo_reg = [r for r in new_config["blur_regions"] if r["label"] == "logo"][0]
    assert logo_reg["x"] == 10 and logo_reg["y"] == 10
    sub_regs = [r for r in new_config["blur_regions"] if r["label"] == "subtitle"]
    assert len(sub_regs) == 2
    assert sub_regs[0]["start_s"] == 0.5 and sub_regs[0]["end_s"] == 2.5
    assert sub_regs[1]["start_s"] == 5.0 and sub_regs[1]["end_s"] == 8.0
    mock_watermark.detect_segment_subtitles.assert_awaited_once_with(
        video_path=stage_input.source_video,
        segments=stage_input.detection_segments or stage_input.segments,
        base_box={"x": 100, "y": 600, "w": 800, "h": 50, "label": "subtitle"},
        max_samples=16,
        fallback_bottom_strip=True,
    )


@pytest.mark.asyncio
async def test_prepare_dynamic_subtitle_regions_disabled_when_remove_sub_false(tmp_path: Path):
    from unittest.mock import AsyncMock

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    mock_watermark = AsyncMock()
    worker._watermark_service = mock_watermark

    stage_input = OverlayChunkInput(
        job_id="job_dyn_test2",
        chunk_index=0,
        source_video=str(tmp_path / "chunk.mp4"),
        segments=[{"abs_start_ms": 1000, "abs_end_ms": 2000}],
        output_path=str(tmp_path / "out.mp4"),
        render_config={
            "remove_sub": False,
            "blur_regions": [{"x": 10, "y": 10, "w": 100, "h": 50, "label": "logo"}],
        },
        duration_ms=5000.0,
    )

    new_config = await worker._prepare_dynamic_subtitle_regions(stage_input)
    assert new_config["blur_regions"] == [{"x": 10, "y": 10, "w": 100, "h": 50, "label": "logo"}]
    mock_watermark.detect_segment_subtitles.assert_not_called()


def test_per_chunk_subtitle_erase_skip_requires_success_or_explicit_opt_out() -> None:
    should_skip = OverlayChunkWorker._should_skip_per_chunk_subtitle_erase

    assert should_skip({"subtitle_erase_done": "true"})
    assert should_skip({
        "subtitle_erase_skipped": "true",
        "subtitle_erase_reason": "remove_sub_disabled",
    })
    assert not should_skip({
        "subtitle_erase_skipped": "true",
        "subtitle_erase_reason": "inpaint_error:inpaint produced no usable file",
    })
    assert not should_skip({
        "subtitle_erase_skipped": "true",
        "subtitle_erase_reason": "band_not_stable",
    })
    assert not should_skip({
        "subtitle_erase_skipped": "true",
        "subtitle_erase_reason": "erase_once_disabled",
    })


@pytest.mark.asyncio
async def test_overlay_chunk_falls_back_to_per_chunk_subtitle_detection_after_erase_failure(tmp_path: Path) -> None:
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    watermark = AsyncMock()
    watermark.detect_segment_subtitles.return_value = [
        {"x": 10, "y": 80, "w": 100, "h": 20, "label": "subtitle"},
    ]
    worker._watermark_service = watermark
    stage_input = OverlayChunkInput(
        job_id="job-erase-fallback",
        chunk_index=0,
        source_video=str(tmp_path / "chunk.mp4"),
        segments=[{"abs_start_ms": 100, "abs_end_ms": 900}],
        detection_segments=[{"abs_start_ms": 100, "abs_end_ms": 900}],
        output_path=str(tmp_path / "out.mp4"),
        render_config={"remove_sub": True, "_once_subtitle_erase": False},
        duration_ms=1000.0,
    )

    result = await worker._prepare_dynamic_subtitle_regions(stage_input)

    watermark.detect_segment_subtitles.assert_awaited_once()
    assert result["blur_regions"] == [
        {"x": 10, "y": 80, "w": 100, "h": 20, "label": "subtitle"},
    ]


@pytest.mark.asyncio
async def test_inpaint_telea_returns_noop_when_all_regions_are_outside_visible_crop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import MagicMock, patch
    import cv2
    from sever.services.overlay_render_service import OverlayRenderService

    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    output = tmp_path / "inpainted.mp4"
    capture = MagicMock()
    capture.isOpened.return_value = True
    capture.get.side_effect = lambda prop: {
        cv2.CAP_PROP_FPS: 25.0,
        cv2.CAP_PROP_FRAME_WIDTH: 1920.0,
        cv2.CAP_PROP_FRAME_HEIGHT: 1080.0,
        cv2.CAP_PROP_FRAME_COUNT: 100.0,
    }.get(prop, 0.0)
    service = OverlayRenderService.__new__(OverlayRenderService)
    service._visible_source_rect = lambda width, height, config: (0, 140, width, 800)

    with patch("cv2.VideoCapture", return_value=capture):
        result = await service._inpaint_video_with_telea(
            source_video=str(source),
            regions=[{"x": 1352, "y": 0, "w": 554, "h": 66, "label": "logo"}],
            output_path=str(output),
            render_config={"zoom": 1.35},
        )

    assert result is None
    assert not output.exists()
    capture.release.assert_called_once()


@pytest.mark.asyncio
async def test_inpaint_telea_uses_tempfile_for_stderr_to_prevent_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify that _inpaint_video_with_telea sets -loglevel error and avoids PIPE on stderr."""
    monkeypatch.setenv("SEVER_ALLOW_FFMPEG_CPU_FALLBACK", "1")
    from unittest.mock import MagicMock, patch
    from sever.services.overlay_render_service import OverlayRenderService
    from sever.core.ffmpeg import FFmpegRunner

    service = OverlayRenderService(ffmpeg_runner=FFmpegRunner())

    # Create dummy source video file
    dummy_src = tmp_path / "dummy_src.mp4"
    dummy_src.write_bytes(b"dummy")
    dummy_out = tmp_path / "dummy_out.mp4"

    # Mock cv2.VideoCapture to return 1 frame then finish
    mock_cap = MagicMock()
    mock_cap.isOpened.side_effect = [True, True, True, False]
    import numpy as np
    dummy_frame = np.zeros((100, 100, 3), dtype=np.uint8)
    mock_cap.read.return_value = (True, dummy_frame)
    mock_cap.get.side_effect = lambda prop: 100 if prop in (3, 4) else (25.0 if prop == 5 else 1)

    captured_popen_kwargs = {}
    captured_pipe_cmd = []

    def fake_popen(cmd, **kwargs):
        nonlocal captured_popen_kwargs, captured_pipe_cmd
        captured_pipe_cmd = list(cmd)
        captured_popen_kwargs = dict(kwargs)
        # The service now deletes a stale output before every attempt, so the
        # fake encoder must produce the file itself.
        Path(cmd[-1]).write_bytes(b"rendered")
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdin.write = MagicMock()
        proc.returncode = 0
        proc.wait = MagicMock(return_value=0)
        return proc

    with patch("cv2.VideoCapture", return_value=mock_cap), \
         patch("subprocess.Popen", side_effect=fake_popen):
        # Create dummy out to simulate successful output
        dummy_out.write_bytes(b"rendered")
        res = await service._inpaint_video_with_telea(
            source_video=str(dummy_src),
            regions=[{"x": 10, "y": 80, "w": 50, "h": 15, "label": "subtitle"}],
            output_path=str(dummy_out),
        )
        assert res is True
        assert "-loglevel" in captured_pipe_cmd
        assert "error" in captured_pipe_cmd
        # stderr must NOT be subprocess.PIPE to prevent deadlocks
        import subprocess
        assert captured_popen_kwargs.get("stderr") is not subprocess.PIPE






@pytest.mark.asyncio
async def test_missing_translation_skips_line_instead_of_failing_chunk(tmp_path: Path, monkeypatch) -> None:
    """An empty translation used to fail the whole chunk 10 times.

    logs_worker_overlay_chunk_* showed 1.977 `Thiếu bản dịch` retries; the
    other lines in the chunk were silently blocked each time.
    """
    from unittest.mock import AsyncMock

    fake_video = tmp_path / "chunk.mp4"
    fake_video.write_bytes(b"video")
    audio = tmp_path / "seg.mp3"
    audio.write_bytes(b"audio")

    async def fake_get_upload_target(_cid):
        return None

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = AsyncMock()
    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "output_dir": str(tmp_path),
        "target_channels": json.dumps(["cid"]),
        "render_profile_id": "0",
    })
    worker._blackboard.get_chunk_fields = AsyncMock(return_value={
        "video_chunk_path": str(fake_video),
        "duration_ms": "10000",
        "total_segments": "2",
        "translated_segments": json.dumps([
            {"index": 0, "text": "a", "translated": "xin chào", "start": 1.0, "end": 2.0},
            {"index": 1, "text": "b", "translated": "", "start": 3.0, "end": 4.0},
        ]),
    })

    async def segment_fields(_job, _chunk, index):
        return {
            "translated": "xin chào" if index == 0 else "",
            "audio_path": str(audio) if index == 0 else "",
            "tts_duration_ms": "1000",
            "start_ms": "1000",
            "end_ms": "2000",
        }

    worker._blackboard.get_segment_fields = segment_fields

    from sever.core.quality import QualityReviewError
    with pytest.raises(QualityReviewError, match="missing translation"):
        await worker.load_input({"job_id": "job-missing-tr", "chunk_index": 0, "language": "vi"})

@pytest.mark.asyncio
async def test_overlay_chunk_facebook_keeps_original_frame(tmp_path, monkeypatch):
    """Facebook dùng khung hình gốc, không reframe 3:4; TikTok vẫn 3:4."""
    worker = _make_worker(tmp_path)
    fake_video = tmp_path / "chunk_0.mp4"
    fake_video.write_bytes(b"video")

    async def fake_get_target(cid):
        return {"id": cid, "platform": "facebook", "channel_name": "FB", "language": "vi", "zoom": None}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_target)
    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "profile_id": "0",
        "target_channels": json.dumps(["fb-channel-1"]),
        "output_dir": str(tmp_path),
    })
    worker._blackboard.get_chunk_fields = AsyncMock(return_value={
        "video_chunk_path": str(fake_video),
        "duration_ms": "1000",
    })
    worker._blackboard.get_segment_fields = AsyncMock(return_value={})

    inp = await worker.load_input({"job_id": "j1", "chunk_index": 0, "language": "vi"})
    assert inp.render_config["target_aspect_ratio"] == "original"
    assert inp.render_config["zoom"] == 1.0
    assert inp.render_config["background_audio"]["volume"] == "-20dB"


def test_classify_overlay_error_nvenc_session_with_atempo_command():
    from sever.services.overlay_render_service import _classify_overlay_error

    err = RuntimeError("Hardware encoder failed (ffmpeg -filter_complex '[0:a]atempo=1.17' ... OpenEncodeSessionEx failed: incompatible client key)")
    assert _classify_overlay_error(err) == "nvenc_session"
