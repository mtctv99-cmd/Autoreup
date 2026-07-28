from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sever.core.exceptions import FFmpegError, FFmpegTimeoutError

logger = logging.getLogger(__name__)

class FFmpegRunner:
    """Core FFmpeg operations wrapper with GPU support."""

    def __init__(self, ffmpeg_path: str | None = None, ffprobe_path: str | None = None):
        self.ffmpeg_path = ffmpeg_path or self._default_binary("ffmpeg")
        self.ffprobe_path = ffprobe_path or self._default_binary("ffprobe")
        self.encoder, self.use_gpu = self._detect_gpu_encoder()

    @staticmethod
    def _default_binary(name: str) -> str:
        local_path = Path("data/tools") / name
        if local_path.exists():
            return str(local_path.resolve())
        return name

    def _detect_gpu_encoder(self) -> Tuple[str, bool]:
        """Detect available GPU encoder."""
        encoders = [
            ("h264_nvenc", "cuda"),
            ("h264_amf", None),
            ("h264_qsv", None),
        ]
        for enc, hwaccel in encoders:
            try:
                cmd = [self.ffmpeg_path, "-hide_banner", "-y", "-f", "lavfi", "-i", "color=black:s=64x64:d=0.1", "-c:v", enc, "-f", "null", "-"]
                if hwaccel:
                    cmd.insert(1, "-hwaccel")
                    cmd.insert(2, hwaccel)
                if subprocess.run(cmd, capture_output=True, timeout=5).returncode == 0:
                    return enc, True
            except Exception:
                logger.debug("ffmpeg: encoder %s not available", enc)
                continue
        return "libx264", False

    async def _run_command(self, cmd: List[str], timeout: Optional[float] = None) -> Tuple[bytes, bytes]:
        """Run an FFmpeg/FFprobe command and capture output, raising FFmpegError on failure."""
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            cmd_str = " ".join(str(c) for c in cmd)
            logger.error("FFmpeg command timed out: %s", cmd_str)
            raise FFmpegTimeoutError(f"FFmpeg timed out after {timeout}s")
        except Exception as e:
            proc.kill()
            await proc.wait()
            cmd_str = " ".join(str(c) for c in cmd)
            logger.exception("FFmpeg execution error: %s", cmd_str)
            raise FFmpegError(f"FFmpeg execution error: {e}")

        if proc.returncode != 0:
            cmd_str = " ".join(str(c) for c in cmd)
            err_msg = stderr.decode(errors="replace").strip()
            logger.error("FFmpeg command failed: %s\nstderr: %s", cmd_str, err_msg)
            raise FFmpegError(f"FFmpeg failed with exit code {proc.returncode}: {err_msg}")
        return stdout, stderr

    async def get_duration(self, path: str) -> float:
        """Get media duration."""
        cmd = [self.ffprobe_path, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            return float(stdout.decode().strip())
        except Exception as e:
            logger.warning("Failed to get duration with ffprobe for %s: %s", path, e)
            return await self._get_duration_with_ffmpeg(path)

    async def get_video_stream_duration(self, path: str) -> float:
        """Get video stream duration (excludes audio-only tail)."""
        cmd = [
            self.ffprobe_path, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
        ]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            value = stdout.decode(errors="replace").strip()
            return float(value) if value else 0.0
        except Exception as e:
            logger.warning("Failed to get video stream duration for %s: %s", path, e)
            return await self.get_duration(path)

    async def get_dimensions(self, path: str) -> Tuple[int, int]:
        """Return ``(width, height)`` of the first video stream, or ``(0, 0)``."""
        cmd = [
            self.ffprobe_path, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            path,
        ]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            value = stdout.decode(errors="replace").strip()
            width_str, height_str = value.split("x", 1)
            return int(width_str), int(height_str)
        except Exception as e:
            logger.warning("Failed to get dimensions for %s: %s", path, e)
            return 0, 0

    async def _get_duration_with_ffmpeg(self, path: str) -> float:
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg_path,
            "-i",
            path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("FFmpeg duration probe timed out for %s", path)
            return 0.0
        except Exception as e:
            proc.kill()
            await proc.wait()
            logger.warning("Failed to get duration with ffmpeg for %s: %s", path, e)
            return 0.0

        match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", stderr.decode(errors="replace"))
        if not match:
            return 0.0
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    async def has_stream(self, path: str, stream_selector: str) -> bool:
        """Return whether a media file contains the requested stream."""
        if not path or not Path(path).exists():
            return False
        cmd = [
            self.ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            stream_selector,
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            path,
        ]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            return bool(stdout.decode(errors="replace").strip())
        except Exception as e:
            logger.warning("Failed to probe stream %s for %s: %s", stream_selector, path, e)
            return False

    async def has_video_stream(self, path: str) -> bool:
        return await self.has_stream(path, "v:0")

    async def has_audio_stream(self, path: str) -> bool:
        return await self.has_stream(path, "a:0")

    async def detect_edge_silence(
        self,
        path: str,
        *,
        noise_threshold: int = -30,
        min_duration: float = 0.2,
    ) -> tuple[float, float]:
        try:
            from pydub import AudioSegment
            from pydub.silence import detect_silence
        except ImportError:
            return 0.0, 0.0

        temp_audio = ""
        try:
            source_path = path
            if Path(path).suffix.lower() == ".mp4":
                temp_audio = str(Path(tempfile.gettempdir()) / f"sever-silence-{uuid.uuid4().hex}.wav")
                cmd = [self.ffmpeg_path, "-y", "-i", path, "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", temp_audio]
                await self._run_command(cmd, timeout=60)
                source_path = temp_audio

            audio = AudioSegment.from_file(source_path)
            silences = detect_silence(
                audio,
                min_silence_len=int(min_duration * 1000),
                silence_thresh=noise_threshold,
            )
            if not silences:
                return 0.0, 0.0

            start = silences[0][1] / 1000.0 if silences[0][0] == 0 else 0.0
            end = (silences[-1][1] - silences[-1][0]) / 1000.0 if silences[-1][1] >= len(audio) - 100 else 0.0
            return start, end
        except Exception as e:
            logger.warning("Failed to detect edge silence for %s: %s", path, e)
            return 0.0, 0.0
        finally:
            if temp_audio and Path(temp_audio).exists():
                Path(temp_audio).unlink()

    async def convert_to_cfr(self, input_path: str, output_path: str, fps: int = 30) -> bool:
        """Convert variable frame rate to constant frame rate."""
        cmd = [self.ffmpeg_path, "-y"]
        if self.use_gpu and "nvenc" in self.encoder:
            cmd.extend(["-hwaccel", "cuda"])
        cmd.extend([
            "-i", input_path,
            "-vsync", "cfr", "-r", str(fps),
            "-c:v", self.encoder,
            "-c:a", "copy",
            output_path
        ])
        await self._run_command(cmd)
        return True

    async def apply_speed(self, input_path: str, speed: float, output_path: str) -> bool:
        """Apply speed factor to both video and audio."""
        cmd = [self.ffmpeg_path, "-y", "-i", input_path]

        # Video filter
        cmd.extend(["-filter:v", f"setpts=(PTS-STARTPTS)*{1/speed}"])

        # Audio filter (handle nesting for speeds > 2.0 or < 0.5)
        # Standard atempo is [0.5, 2.0]
        a_filter = []
        curr_s = speed
        while curr_s > 2.0:
            a_filter.append("atempo=2.0")
            curr_s /= 2.0
        while curr_s < 0.5:
            a_filter.append("atempo=0.5")
            curr_s /= 0.5
        a_filter.append(f"atempo={curr_s}")

        cmd.extend(["-filter:a", ",".join(a_filter)])
        cmd.extend(["-c:v", self.encoder, "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", output_path])

        await self._run_command(cmd)
        return True

    async def apply_video_speed(self, input_path: str, output_path: str, speed: float) -> bool:
        """Apply speed factor to both video and audio (alias for apply_speed with different arg order)."""
        return await self.apply_speed(input_path, speed, output_path)

    async def concat_videos(self, paths: List[str], output_path: str, reencode: bool = False) -> bool:
        if reencode:
            cmd = [self.ffmpeg_path, "-y"]
            for path in paths:
                cmd.extend(["-i", path])

            filter_parts = []
            concat_inputs = []
            for index in range(len(paths)):
                filter_parts.append(f"[{index}:v]setpts=PTS-STARTPTS,fps=30[v{index}]")
                filter_parts.append(f"[{index}:a]asetpts=PTS-STARTPTS[a{index}]")
                concat_inputs.append(f"[v{index}][a{index}]")
            filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(paths)}:v=1:a=1[v][a]")

            filter_parts.append("[a]loudnorm=I=-16:LRA=11:TP=-1.5[anorm]")

            cmd.extend([
                "-filter_complex", ";".join(filter_parts),
                "-map", "[v]",
                "-map", "[anorm]",
                "-c:v", self.encoder,
                "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
                "-pix_fmt", "yuv420p",
                "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-max_muxing_queue_size", "9999",
            ])
            if self.use_gpu and "nvenc" in self.encoder:
                cmd.extend(["-preset", "p4", "-cq", "26"])
            else:
                cmd.extend(["-preset", "veryfast", "-crf", "26"])
            cmd.append(output_path)
            await self._run_command(cmd)
            # Run faststart separately to avoid "Unable to re-open" bug with
            # static FFmpeg builds when the output path contains non-ASCII
            # characters (Vietnamese, CJK).  The in-band -movflags +faststart
            # flag fails because it needs to re-open the file after encoding.
            await self._faststart(output_path)
            return True

        list_file = Path(tempfile.gettempdir()) / f"sever-concat-{uuid.uuid4().hex}.txt"
        with list_file.open("w") as f:
            for p in paths:
                f.write(f"file '{self._escape_concat_path(str(Path(p).resolve()))}'\n")

        try:
            cmd = [
                self.ffmpeg_path, "-y", "-f", "concat", "-safe", "0",
                "-i", str(list_file),
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
                output_path,
            ]
            await self._run_command(cmd)
        finally:
            if list_file.exists():
                list_file.unlink()

        return True

    async def _faststart(self, path: str) -> None:
        """Move moov atom to file head so it can be streamed.

        The in-band ``-movflags +faststart`` re-opens the output after encoding,
        which fails on static FFmpeg builds when the path contains non-ASCII
        characters (e.g. Vietnamese / CJK titles).  We work around by encoding
        without +faststart then moving moov with ``qt-faststart`` (bundled with
        static FFmpeg builds) or FFmpeg's own stream-copy loopback.
        """
        # Try qt-faststart first (ships with static FFmpeg builds).
        qt_fs = Path(self.ffmpeg_path).parent / "qt-faststart"
        if qt_fs.exists():
            proc = await asyncio.create_subprocess_exec(
                str(qt_fs), path, path + ".tmp",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            rc = await proc.wait()
            if rc == 0:
                shutil.move(path + ".tmp", path)
                return
            # qt-faststart failed — remove residue
            Path(path + ".tmp").unlink(missing_ok=True)

        # Fallback: ffmpeg -i out -c copy -movflags +faststart via temp file.
        tmp = path + ".faststart.mp4"
        cmd = [self.ffmpeg_path, "-y", "-i", path, "-c", "copy", "-movflags", "+faststart", tmp]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await proc.wait()
        if rc == 0:
            shutil.move(tmp, path)
        else:
            Path(tmp).unlink(missing_ok=True)

    @staticmethod
    def _escape_concat_path(path: str) -> str:
        return path.replace("'", "'\\''")
