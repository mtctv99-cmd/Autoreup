from __future__ import annotations

import asyncio
import logging
import os
import warnings
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

warnings.warn(
    "video_clip_service.py is dead code — segment_render/merge/video_clip were removed from the pipeline. "
    "See ARCHITECTURE.md for details.",
    DeprecationWarning,
    stacklevel=2,
)

from sever.config.static import resolve_ffmpeg_path, resolve_ffprobe_path

logger = logging.getLogger(__name__)

class VideoClipService:
    """Service for splitting videos into clips with GPU acceleration support."""

    def __init__(self, ffmpeg_path: str | None = None, ffprobe_path: str | None = None):
        self.ffmpeg_path = ffmpeg_path or resolve_ffmpeg_path()
        self.ffprobe_path = ffprobe_path or resolve_ffprobe_path()
        self.encoder, self.use_gpu = self._detect_gpu_encoder()

    def _detect_gpu_encoder(self) -> Tuple[str, bool]:
        """Detect available GPU encoder and return (encoder_name, use_gpu)."""
        # Simplified detection based on legacy logic
        encoders = [
            ("h264_nvenc", "cuda"),
            ("h264_amf", None),
            ("h264_qsv", None),
        ]
        
        for enc, hwaccel in encoders:
            try:
                # Quick test
                test_cmd = [
                    self.ffmpeg_path, "-hide_banner", "-y",
                    "-f", "lavfi", "-i", "color=black:s=64x64:d=0.1",
                    "-c:v", enc, "-f", "null", "-"
                ]
                if hwaccel:
                    test_cmd.insert(1, "-hwaccel")
                    test_cmd.insert(2, hwaccel)
                
                res = subprocess.run(test_cmd, capture_output=True, timeout=5)
                if res.returncode == 0:
                    logger.info("video_clip: detected GPU encoder [%s]", enc)
                    return enc, True
            except Exception:
                continue
                
        logger.info("video_clip: using CPU encoder [libx264]")
        return "libx264", False

    async def get_video_dimensions(self, video_path: str) -> Tuple[int, int]:
        """Get width and height using ffprobe."""
        cmd = [
            self.ffprobe_path, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            video_path
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode == 0:
                parts = stdout.decode().strip().split("x")
                return int(parts[0]), int(parts[1])
        except Exception as e:
            logger.warning("video_clip: failed to probe %s: %s", video_path, e)
        return 0, 0

    async def get_video_duration(self, video_path: str) -> float:
        """Get the duration of the first video stream, excluding audio-only tail."""
        cmd = [
            self.ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_path,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode == 0:
                value = stdout.decode(errors="replace").strip()
                return float(value) if value else 0.0
        except Exception as e:
            logger.warning("video_clip: failed to probe video duration for %s: %s", video_path, e)
        return 0.0

    @staticmethod
    def _clamp_to_video_duration(start: float, duration: float, video_duration: float) -> tuple[float, float]:
        if video_duration <= 0 or duration <= 0:
            return start, duration
        if start + duration <= video_duration:
            return start, duration
        adjusted_start = max(0.0, video_duration - duration)
        adjusted_duration = min(duration, video_duration - adjusted_start)
        return adjusted_start, adjusted_duration

    async def split_clip(
        self, 
        video_path: str, 
        start: float, 
        duration: float, 
        output_path: str,
        target_w: int = 854,
        target_h: int = 480,
        video_filter: str | None = None,
        video_filter_complex: str | None = None,
    ) -> bool:
        """Split a clip from video with scaling and padding."""
        video_duration = await self.get_video_duration(video_path)
        adjusted_start, adjusted_duration = self._clamp_to_video_duration(start, duration, video_duration)
        if (adjusted_start, adjusted_duration) != (start, duration):
            logger.warning(
                "video_clip: clamped split range %.3f+%.3f to %.3f+%.3f for video duration %.3f",
                start,
                duration,
                adjusted_start,
                adjusted_duration,
                video_duration,
            )
            start, duration = adjusted_start, adjusted_duration
        if duration <= 0:
            logger.error("video_clip: invalid split duration %.3f for %s", duration, video_path)
            return False
        
        # Scaling logic: use profile transform when provided, otherwise keep legacy pad behavior.
        vf = video_filter or f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2"
        
        cmd = [self.ffmpeg_path, "-y", "-fflags", "+genpts"]

        if self.use_gpu and "nvenc" in self.encoder:
            cmd.extend(["-hwaccel", "cuda"])

        cmd.extend([
            "-i", video_path,
            "-ss", str(start),
            "-t", str(duration),
        ])
        if video_filter_complex:
            cmd.extend([
                "-filter_complex", video_filter_complex,
                "-map", "[v]", "-map", "0:a?",
            ])
        else:
            cmd.extend(["-vf", vf])
        cmd.extend([
            "-c:v", self.encoder,
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        ])
        
        # Add GPU specific flags
        if self.use_gpu:
            if "nvenc" in self.encoder:
                cmd.extend(["-preset", "p4", "-rc", "vbr", "-cq", "24"])
        else:
            cmd.extend(["-preset", "ultrafast", "-crf", "28"])
        cmd.append(output_path)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)

            if proc.returncode == 0:
                if not os.path.exists(output_path):
                    return False
                if not await self._has_video_stream(output_path):
                    logger.error("video_clip: split output has no video stream: %s", output_path)
                    return False
                return True
            else:
                logger.error("video_clip: ffmpeg split failed: %s", stderr.decode())
        except Exception as e:
            logger.error("video_clip: split error: %s", e)
            
        return False

    async def _has_video_stream(self, path: str) -> bool:
        cmd = [
            self.ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            path,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            return proc.returncode == 0 and bool(stdout.decode(errors="replace").strip())
        except Exception as e:
            logger.warning("video_clip: failed to validate video stream for %s: %s", path, e)
            return False
