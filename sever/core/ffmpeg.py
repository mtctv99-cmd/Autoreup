from __future__ import annotations

import asyncio
import logging
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sever.core.exceptions import FFmpegError, FFmpegTimeoutError

logger = logging.getLogger(__name__)

class FFmpegRunner:
    """Core FFmpeg operations wrapper with GPU support."""

    def __init__(self, ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe"):
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.encoder, self.use_gpu = self._detect_gpu_encoder()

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
                continue
        return "libx264", False

    async def _run_command(self, cmd: List[str], timeout: Optional[float] = None) -> Tuple[bytes, bytes]:
        """Run an FFmpeg/FFprobe command and capture output, raising FFmpegError on failure."""
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                timeout=timeout
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                cmd_str = " ".join(str(c) for c in cmd)
                err_msg = stderr.decode(errors="replace").strip()
                logger.error("FFmpeg command failed: %s\nstderr: %s", cmd_str, err_msg)
                raise FFmpegError(f"FFmpeg failed with exit code {proc.returncode}: {err_msg}")
            return stdout, stderr
        except asyncio.TimeoutError:
            cmd_str = " ".join(str(c) for c in cmd)
            logger.error("FFmpeg command timed out: %s", cmd_str)
            raise FFmpegTimeoutError(f"FFmpeg timed out after {timeout}s")
        except Exception as e:
            if not isinstance(e, (FFmpegError, FFmpegTimeoutError)):
                cmd_str = " ".join(str(c) for c in cmd)
                logger.exception("FFmpeg execution error: %s", cmd_str)
                raise FFmpegError(f"FFmpeg execution error: {e}")
            raise

    async def get_duration(self, path: str) -> float:
        """Get media duration."""
        cmd = [self.ffprobe_path, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            return float(stdout.decode().strip())
        except Exception as e:
            logger.warning("Failed to get duration for %s: %s", path, e)
            return 0.0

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
        cmd.extend(["-filter:v", f"setpts={1/speed}*PTS"])
        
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
        cmd.extend(["-c:v", self.encoder, "-c:a", "aac", output_path])
        
        await self._run_command(cmd)
        return True

    async def concat_videos(self, paths: List[str], output_path: str) -> bool:
        """Concatenate videos using demuxer (requires same resolution/codec)."""
        list_file = Path(output_path).with_suffix(".txt")
        with list_file.open("w") as f:
            for p in paths:
                f.write(f"file '{Path(p).absolute()}'\n")
        
        try:
            cmd = [self.ffmpeg_path, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", output_path]
            await self._run_command(cmd)
        finally:
            if list_file.exists():
                list_file.unlink()
            
        return True
