from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from sever.core.ffmpeg import FFmpegError, FFmpegRunner
from sever.core.hwaccel import HWAccelConfig
from sever.core.exceptions import FFmpegTimeoutError


@pytest.fixture(params=["overlay_ai_ticker", "overlay_sprite_trucks"])
def overlay_run(request, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    monkeypatch.setattr(runner, "get_duration", AsyncMock(return_value=400.0))
    monkeypatch.setattr(runner, "get_dimensions", AsyncMock(return_value=(1920, 1080)))
    monkeypatch.setattr("sever.core.ffmpeg.get_scratch_dir", lambda: str(tmp_path))
    badge = tmp_path / "badge.png"
    badge.write_bytes(b"badge")
    monkeypatch.setattr(runner, "_build_ai_badge_asset", lambda *args, **kwargs: (str(badge), 34, 18, 18))
    output = tmp_path / "output.mp4"
    partial = Path(f"{output}.part.mp4")

    async def run():
        if request.param == "overlay_ai_ticker":
            return await runner.overlay_ai_ticker("input.mp4", str(output), text="AI")
        return await runner.overlay_sprite_trucks("input.mp4", "sprite.png", str(output))

    return runner, run, output, partial


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_cpu", [False, True])
async def test_overlay_cpu_retry_obeys_policy(overlay_run, monkeypatch: pytest.MonkeyPatch, allow_cpu: bool):
    runner, run, output, partial = overlay_run
    calls = []
    monkeypatch.setattr("sever.core.ffmpeg.get_allow_ffmpeg_cpu_fallback", lambda: allow_cpu)

    async def execute(cmd, timeout=None):
        calls.append((cmd, timeout))
        if len(calls) == 1:
            Path(cmd[-1]).write_bytes(b"incomplete")
            raise FFmpegError("Hardware encoder failed. CPU fallback disabled; deferring for GPU retry.")
        assert not Path(cmd[-1]).exists()
        Path(cmd[-1]).write_bytes(b"complete")
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", execute)
    assert await run() is allow_cpu
    sprite = "-an" in calls[0][0]
    assert len(calls) == ((3 if sprite else 2) if allow_cpu else 1)
    assert calls[0][1] == 800
    assert calls[0][0][calls[0][0].index("-c:v") + 1] == "h264_nvenc"
    if allow_cpu:
        assert calls[1][0][calls[1][0].index("-c:v") + 1] == "libx264"
        assert output.read_bytes() == b"complete"
    else:
        assert not output.exists()
    assert not partial.exists()
    assert not Path(calls[0][0][-1]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [asyncio.CancelledError, FFmpegTimeoutError])
@pytest.mark.parametrize("failure_attempt", [1, 2])
async def test_overlay_terminal_errors_propagate_without_retry(
    overlay_run, monkeypatch: pytest.MonkeyPatch, error_type, failure_attempt: int,
):
    runner, run, output, partial = overlay_run
    calls = []
    monkeypatch.setattr("sever.core.ffmpeg.get_allow_ffmpeg_cpu_fallback", lambda: True)

    async def execute(cmd, timeout=None):
        calls.append(cmd)
        partial.write_bytes(b"incomplete")
        if len(calls) == failure_attempt:
            raise error_type("stopped")
        raise FFmpegError("hardware unavailable")

    monkeypatch.setattr(runner, "_run_command", execute)
    with pytest.raises(error_type, match="stopped"):
        await run()
    assert len(calls) == failure_attempt
    assert not partial.exists()
    assert not output.exists()


def _runner_with(hwaccel: HWAccelConfig) -> FFmpegRunner:
    runner = FFmpegRunner.__new__(FFmpegRunner)
    runner.hwaccel = hwaccel
    runner.encoder = hwaccel.encoder
    runner.use_gpu = hwaccel.use_gpu
    runner.ffmpeg_path = "ffmpeg"
    runner.ffprobe_path = "ffprobe"
    return runner


@pytest.mark.asyncio
async def test_sprite_renders_video_before_copying_all_audio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    monkeypatch.setattr(runner, "get_duration", AsyncMock(return_value=1787.174))
    output = tmp_path / "final.mp4"
    output.write_bytes(b"existing-final")
    commands = []

    async def execute(command, timeout=None):
        commands.append(command)
        assert output.read_bytes() == b"existing-final"
        if len(commands) == 1:
            assert "0:a?" not in command
            assert "-an" in command
            assert command[command.index("-c:v") + 1] == "h264_nvenc"
            Path(command[-1]).write_bytes(b"silent-render")
        else:
            assert "-filter_complex" not in command
            assert command[command.index("-c") + 1] == "copy"
            assert command[command.index("-map") + 1] == "0:v:0"
            assert "1:a?" in command and "-shortest" not in command
            assert command[command.index("-t") + 1] == "1787.174"
            Path(command[-1]).write_bytes(b"complete-all-audio")
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", execute)
    assert await runner.overlay_sprite_trucks("input.mp4", "sprite.png", str(output))
    assert len(commands) == 2
    assert output.read_bytes() == b"complete-all-audio"
    assert not Path(commands[0][-1]).exists()
    assert not Path(commands[1][-1]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [FFmpegError("mux failed"), FFmpegTimeoutError("mux stalled"), asyncio.CancelledError()])
async def test_sprite_remux_failure_preserves_final_and_cleans_every_temporary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure,
):
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    monkeypatch.setattr(runner, "get_duration", AsyncMock(return_value=12.0))
    monkeypatch.setattr("sever.core.ffmpeg.get_allow_ffmpeg_cpu_fallback", lambda: True)
    output = tmp_path / "final.mp4"
    output.write_bytes(b"existing")
    commands = []

    async def execute(command, timeout=None):
        commands.append(command)
        Path(command[-1]).write_bytes(b"partial")
        if len(commands) == 2:
            raise failure
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", execute)
    if isinstance(failure, (asyncio.CancelledError, FFmpegTimeoutError)):
        with pytest.raises(type(failure)):
            await runner.overlay_sprite_trucks("input.mp4", "sprite.png", str(output))
    else:
        assert not await runner.overlay_sprite_trucks("input.mp4", "sprite.png", str(output))
    assert len(commands) == 2  # A mux error must never restart video encoding.
    assert output.read_bytes() == b"existing"
    assert all(not Path(command[-1]).exists() for command in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("audio_durations", [[], [3.0], [3.0, 0.6]], ids=["silent", "single-audio", "unequal-audio"])
async def test_sprite_real_media_retains_audio_packet_payloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, audio_durations: list[float],
):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and FFprobe required for media regression")
    source, output = tmp_path / "source.mp4", tmp_path / "result.mp4"
    command = [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=3"]
    for index, duration in enumerate(audio_durations):
        command.extend(["-f", "lavfi", "-i", f"sine=frequency={440+index*220}:duration={duration}"])
    command.extend(["-map", "0:v:0"])
    for index in range(len(audio_durations)):
        command.extend(["-map", f"{index+1}:a:0"])
    command.extend(["-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)])
    subprocess.run(command, check=True, capture_output=True, timeout=20)
    runner = _runner_with(HWAccelConfig.for_encoder("libx264"))
    runner.ffmpeg_path, runner.ffprobe_path = ffmpeg, ffprobe
    monkeypatch.setattr(runner, "_hw_encoder", lambda: "libx264")
    sprite = Path(__file__).resolve().parents[1] / "assets" / "truck_sprite.png"
    assert await runner.overlay_sprite_trucks(str(source), str(sprite), str(output), count=2, sprite_height=18, spacing_seconds=0.5, travel_seconds=1)

    def probe(path: Path):
        completed = subprocess.run([
            ffprobe, "-v", "error", "-show_streams", "-show_packets", "-show_data_hash", "sha256",
            "-show_entries", "stream=index,codec_type,duration,nb_frames:packet=stream_index,data_hash", "-of", "json", str(path),
        ], check=True, capture_output=True, timeout=10)
        return json.loads(completed.stdout)

    before, after = probe(source), probe(output)
    assert len(after["streams"]) == 1 + len(audio_durations)
    assert abs(float(after["streams"][0]["duration"]) - 3.0) < 0.11
    for index in range(1, len(audio_durations)+1):
        assert after["streams"][index]["codec_type"] == "audio"
        assert abs(float(after["streams"][index]["duration"]) - float(before["streams"][index]["duration"])) < 0.03
        assert [p["data_hash"] for p in after["packets"] if p["stream_index"] == index] == [
            p["data_hash"] for p in before["packets"] if p["stream_index"] == index
        ]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["result.mp4", "source.mp4"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    FFmpegTimeoutError("FFmpeg stalled after 90s without encode progress or file growth"),
    FFmpegTimeoutError("FFmpeg timed out after 600s"),
    FFmpegError("NVENC encoder session unavailable"),
], ids=["stall", "total-deadline", "ordinary-encoder-error"])
async def test_nvenc_failover_preserves_terminal_timeouts(monkeypatch: pytest.MonkeyPatch, failure):
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    held = set()

    async def claim(*, gpu_index, **kwargs):
        assert not held, "previous GPU slot was not released before retry"
        held.add(gpu_index)
        return gpu_index + 1, f"token-{gpu_index}"

    async def free(slot_id, token, *, gpu_index):
        held.remove(gpu_index)

    acquire = AsyncMock(side_effect=claim)
    release = AsyncMock(side_effect=free)
    execute = AsyncMock(side_effect=[failure, (b"ok", b"")])
    monkeypatch.setattr(runner, "_wait_nvenc_oom_cooldown", AsyncMock())
    monkeypatch.setattr(runner, "_acquire_nvenc_slot", acquire)
    monkeypatch.setattr(runner, "_release_nvenc_slot", release)
    monkeypatch.setattr(runner, "_execute_subprocess", execute)
    monkeypatch.setattr("sever.core.ffmpeg.get_render_gpu", lambda: "auto")
    monkeypatch.setattr("sever.core.ffmpeg.pick_best_nvenc_gpu", lambda: 0)
    monkeypatch.setattr("sever.core.ffmpeg.get_nvenc_candidate_gpus", lambda exclude=(): [gpu for gpu in (0, 1) if gpu not in exclude])
    command = ["ffmpeg", "-i", "in.mp4", "-c:v", "h264_nvenc", "out.mp4"]

    if isinstance(failure, FFmpegTimeoutError):
        with pytest.raises(FFmpegTimeoutError) as raised:
            await runner._run_command(command, timeout=600, stall_timeout=90)
        assert raised.value is failure
        assert execute.await_count == acquire.await_count == release.await_count == 1
        release.assert_awaited_once_with(1, "token-0", gpu_index=0)
    else:
        assert await runner._run_command(command, timeout=600, stall_timeout=90) == (b"ok", b"")
        assert execute.await_count == acquire.await_count == release.await_count == 2
        assert [call.kwargs["gpu_index"] for call in acquire.await_args_list] == [0, 1]
        assert {(call.args[0], call.args[1], call.kwargs["gpu_index"]) for call in release.await_args_list} == {(1, "token-0", 0), (2, "token-1", 1)}
    for call in execute.await_args_list:
        assert call.kwargs["timeout"] == 600
        assert call.kwargs["stall_timeout"] == 90
        assert "h264_nvenc" in call.args[0]


def test_ffmpeg_runner_defaults_to_repo_local_tools_when_present() -> None:
    runner = FFmpegRunner()

    ffmpeg_path = Path("data/tools/ffmpeg")
    ffprobe_path = Path("data/tools/ffprobe")
    if not ffmpeg_path.is_file() or not ffprobe_path.is_file():
        pytest.skip("repo-local FFmpeg binaries are absent in this environment")
    assert runner.ffmpeg_path == str(ffmpeg_path.resolve())
    assert runner.ffprobe_path == str(ffprobe_path.resolve())


@pytest.mark.asyncio
async def test_ffmpeg_runner_retries_other_eligible_gpu_before_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    calls: list[list[str]] = []
    slot_gpus: list[int | None] = []
    released: list[tuple[int | None, str | None, int | None]] = []

    async def fake_acquire(*, ttl: int, max_wait: float, gpu_index: int | None = None):
        slot_gpus.append(gpu_index)
        return (1, f"token-{gpu_index}")

    async def fake_release(slot_id, token, gpu_index=None):
        released.append((slot_id, token, gpu_index))

    async def fake_execute(cmd, timeout=None, stall_timeout=None, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            raise FFmpegError("NVENC out of memory")
        return b"ok", b""

    monkeypatch.setattr(runner, "_acquire_nvenc_slot", fake_acquire)
    monkeypatch.setattr(runner, "_release_nvenc_slot", fake_release)
    monkeypatch.setattr(runner, "_execute_subprocess", fake_execute)
    monkeypatch.setattr("sever.core.ffmpeg.get_nvenc_candidate_gpus", lambda **kwargs: [1])
    monkeypatch.setattr("sever.core.ffmpeg.pick_best_nvenc_gpu", lambda: 1)

    result = await runner._run_command(["ffmpeg", "-i", "in.mp4", "-c:v", "h264_nvenc", "out.mp4"])

    assert result == (b"ok", b"")
    assert slot_gpus == [1, 1]
    assert released == [(1, "token-1", 1), (1, "token-1", 1)]
    assert "-gpu" in calls[1]
    assert calls[1][calls[1].index("-gpu") + 1] == "1"


@pytest.mark.asyncio
async def test_ffmpeg_runner_concat_uses_safe_list_file_and_escapes_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    input_path = tmp_path / "title's folder" / "seg_0.mp4"
    output_path = tmp_path / "title's folder" / "final.mp4"
    input_path.parent.mkdir()
    input_path.write_bytes(b"segment")

    calls: list[list[str]] = []
    list_files: list[Path] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        list_file = Path(cmd[cmd.index("-i") + 1])
        list_files.append(list_file)
        assert "title's folder" not in str(list_file)
        escaped_path = str(input_path.resolve()).replace("'", "'\\''")
        assert list_file.read_text() == f"file '{escaped_path}'\n"
        output_path.write_bytes(b"merged")
        return b"", b""

    async def fake_duration(path: str) -> float:
        return 1.0

    monkeypatch.setattr(runner, "_run_command", fake_run_command)
    monkeypatch.setattr(runner, "get_duration", fake_duration)
    monkeypatch.setattr(runner, "_faststart", AsyncMock())

    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert calls[0][calls[0].index("-i") + 1] == str(list_files[0])
    assert calls[0][calls[0].index("-c:v") + 1] == "copy"
    assert calls[0][calls[0].index("-c:a") + 1] == "copy"
    assert not list_files[0].exists()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_ffmpeg_runner_get_duration_falls_back_to_ffmpeg_when_ffprobe_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="missing-ffprobe")

    calls: list[tuple[str, ...]] = []

    async def fake_create_subprocess_exec(*cmd, stdout, stderr):
        calls.append(cmd)
        if cmd[0] == "missing-ffprobe":
            raise FileNotFoundError("missing-ffprobe")
        return Mock(communicate=AsyncMock(return_value=(b"", b"Duration: 00:00:01.25, start: 0.000000")), returncode=1)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create_subprocess_exec)

    assert await runner.get_duration("/tmp/input.mp4") == 1.25
    assert calls == [
        ("missing-ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", "/tmp/input.mp4"),
        ("ffmpeg", "-i", "/tmp/input.mp4"),
    ]

@pytest.mark.asyncio
async def test_ffmpeg_runner_concat_falls_back_to_reencode_when_stream_copy_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    monkeypatch.setattr("sever.core.ffmpeg.detect_hwaccel", lambda *args, **kwargs: HWAccelConfig.cpu())
    runner.hwaccel = HWAccelConfig.cpu()
    runner.encoder = "libx264"
    runner.use_gpu = False
    input_path = tmp_path / "seg_0.mp4"
    output_path = tmp_path / "final.mp4"
    input_path.write_bytes(b"segment")

    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        if "-f" in cmd and "concat" in cmd:
            raise FFmpegError("concat copy failed")
        output_path.write_bytes(b"merged")
        return b"", b""

    async def fake_dimensions(path: str) -> tuple[int, int]:
        return 1920, 1080

    monkeypatch.setattr(runner, "_run_command", fake_run_command)
    monkeypatch.setattr(runner, "get_dimensions", fake_dimensions)
    monkeypatch.setattr(runner, "_faststart", AsyncMock())

    monkeypatch.setattr(runner, "get_duration", AsyncMock(return_value=1.0))
    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert "-filter_complex" in calls[-1]  # re-encode fallback ran
    assert len(calls) == 2

@pytest.mark.asyncio
async def test_ffmpeg_runner_concat_falls_back_when_duration_verification_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    input_path = tmp_path / "seg_0.mp4"
    output_path = tmp_path / "final.mp4"
    input_path.write_bytes(b"segment")

    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        if "-f" in cmd and "concat" in cmd:
            output_path.write_bytes(b"merged")
        return b"", b""

    async def fake_duration(path: str) -> float:
        # Input durations are known; the merged output looks truncated.
        return 1.0 if path == str(input_path) else 0.5

    async def fake_dimensions(path: str) -> tuple[int, int]:
        return 1920, 1080

    monkeypatch.setattr(runner, "_run_command", fake_run_command)
    monkeypatch.setattr(runner, "get_duration", fake_duration)
    monkeypatch.setattr(runner, "get_dimensions", fake_dimensions)
    monkeypatch.setattr(runner, "_faststart", AsyncMock())

    assert await runner.concat_videos([str(input_path)], str(output_path)) is True
    assert "-filter_complex" in calls[-1]
    filter_complex = calls[-1][calls[-1].index("-filter_complex") + 1]
    assert "scale=1920:1080:force_original_aspect_ratio=decrease" in filter_complex
    assert "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1" in filter_complex


def test_hw_encode_options_cpu_passthrough() -> None:
    runner = _runner_with(HWAccelConfig.cpu())
    assert runner._hw_encode_options("setpts=1.0") == ([], "setpts=1.0", "libx264")


def test_hw_encode_options_nvenc_passthrough() -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    assert runner._hw_encode_options("setpts=1.0") == ([], "setpts=1.0", "h264_nvenc")


def test_hw_encode_options_vaapi_wires_device_and_hwupload() -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    pre, fv, enc = runner._hw_encode_options("setpts=1.0")
    assert enc == "h264_vaapi"
    assert "-init_hw_device" in pre
    assert any("vaapi" in flag for flag in pre)
    assert fv == "setpts=1.0,format=nv12,hwupload"


def test_hw_encode_options_vaapi_without_filter_adds_vf() -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    pre, fv, enc = runner._hw_encode_options()
    assert fv == "format=nv12,hwupload"
    assert enc == "h264_vaapi"


def test_hw_encode_options_vaapi_label_suffix_has_no_leading_comma() -> None:
    # Regression: "[v]" + ",format=nv12,hwupload" used to produce
    # "[v],format=nv12,hwupload", which ffmpeg rejects as "No such filter: ''".
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    pre, fv, enc = runner._hw_encode_options("[v]")
    assert fv == "[v]format=nv12,hwupload"
    assert enc == "h264_vaapi"


def test_set_or_insert_nvenc_gpu_places_flag_after_encoder_never_before_input() -> None:
    runner = FFmpegRunner(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")
    cmd = ["ffmpeg", "-y", "-i", "input.mp4", "-filter:v", "setpts=1.0", "-c:v", "h264_nvenc", "-c:a", "aac", "output.mp4"]
    result = runner._set_or_insert_nvenc_gpu(cmd, 1)

    assert "-gpu" in result
    gpu_idx = result.index("-gpu")
    i_idx = result.index("-i")
    cv_idx = result.index("-c:v")

    assert gpu_idx > i_idx
    assert gpu_idx == cv_idx + 2
    assert result[gpu_idx + 1] == "1"

    # If -gpu was mistakenly placed before -i, it must be relocated after -c:v
    bad_cmd = ["ffmpeg", "-y", "-gpu", "0", "-i", "input.mp4", "-c:v", "h264_nvenc", "output.mp4"]
    fixed = runner._set_or_insert_nvenc_gpu(bad_cmd, 1)
    assert fixed.count("-gpu") == 1
    assert fixed.index("-gpu") > fixed.index("-i")
    assert fixed[fixed.index("-gpu") + 1] == "1"



@pytest.mark.asyncio
async def test_apply_speed_uses_vaapi_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    monkeypatch.setattr(runner, "get_duration", AsyncMock(return_value=60.0))
    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    await runner.apply_speed("in.mp4", 0.85, "out.mp4")
    cmd = calls[0]
    assert cmd[cmd.index("-c:v") + 1] == "h264_vaapi"
    assert cmd.index("-init_hw_device") < cmd.index("-i")
    assert cmd[cmd.index("-filter:v") + 1].endswith(",format=nv12,hwupload")


@pytest.mark.asyncio
async def test_convert_to_cfr_uses_vaapi_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_vaapi"))
    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    await runner.convert_to_cfr("in.mp4", "out.mp4", 30)
    cmd = calls[0]
    assert cmd[cmd.index("-c:v") + 1] == "h264_vaapi"
    assert cmd.index("-init_hw_device") < cmd.index("-i")
    assert cmd[cmd.index("-vf") + 1] == "format=nv12,hwupload"


@pytest.mark.asyncio
async def test_apply_speed_includes_start_time(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.cpu())
    monkeypatch.setattr(runner, "get_duration", AsyncMock(return_value=60.0))
    calls: list[list[str]] = []

    async def fake_run_command(cmd, timeout=None):
        calls.append(cmd)
        return b"", b""

    monkeypatch.setattr(runner, "_run_command", fake_run_command)

    await runner.apply_speed("in.mp4", 0.9, "out.mp4", start_time=35.5)
    cmd = calls[0]
    assert "-ss" in cmd
    ss_idx = cmd.index("-ss")
    assert cmd[ss_idx + 1] == "35.500"
    assert ss_idx < cmd.index("-i")



def test_sticker_filter_positions_and_white_keying():
    from sever.core.ffmpeg import FFmpegRunner

    filt, xy = FFmpegRunner.sticker_filter(180, "top-left", 0)
    assert xy == "0:0"
    assert "colorkey=0xFFFFFF" in filt
    assert "scale=180:-2" in filt
    assert "overlay=0:0" in filt

    _, xy_br = FFmpegRunner.sticker_filter(180, "bottom-right", 12)
    assert xy_br == "W-w-12:H-h-12"


@pytest.mark.asyncio
async def test_ffmpeg_runner_long_job_keeps_nvenc_slot_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _runner_with(HWAccelConfig.for_encoder("h264_nvenc"))
    captured: dict[str, int] = {}

    async def fake_acquire(*, ttl: int, max_wait: float, gpu_index: int | None = None):
        captured["ttl"] = ttl
        return (1, "token")

    async def fake_release(slot_id, token, gpu_index=None):
        return None

    async def fake_execute(cmd, timeout=None, stall_timeout=None, **kwargs):
        return b"", b""

    monkeypatch.setattr(runner, "_acquire_nvenc_slot", fake_acquire)
    monkeypatch.setattr(runner, "_release_nvenc_slot", fake_release)
    monkeypatch.setattr(runner, "_execute_subprocess", fake_execute)
    monkeypatch.setattr("sever.core.ffmpeg.get_nvenc_candidate_gpus", lambda **kwargs: [0])
    monkeypatch.setattr("sever.core.ffmpeg.pick_best_nvenc_gpu", lambda: 0)

    await runner._run_command(
        ["ffmpeg", "-i", "in.mp4", "-c:v", "h264_nvenc", "out.mp4"],
        timeout=7200,
    )

    assert captured["ttl"] >= 7200
