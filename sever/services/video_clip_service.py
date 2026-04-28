from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

class VideoClipService:
    """Service for splitting videos into clips with GPU acceleration support."""

    def __init__(self, ffmpeg_path: str = "ffmpeg", ffprobe_path: str = "ffprobe"):
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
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
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                parts = stdout.decode().strip().split("x")
                return int(parts[0]), int(parts[1])
        except Exception as e:
            logger.warning("video_clip: failed to probe %s: %s", video_path, e)
        return 0, 0

    async def split_clip(
        self, 
        video_path: str, 
        start: float, 
        duration: float, 
        output_path: str,
        target_w: int = 854,
        target_h: int = 480
    ) -> bool:
        """Split a clip from video with scaling and padding."""
        
        # Scaling logic: force aspect ratio and pad to target dimensions
        vf = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2"
        
        cmd = [self.ffmpeg_path, "-y", "-fflags", "+genpts"]
        
        if self.use_gpu and "nvenc" in self.encoder:
            cmd.extend(["-hwaccel", "cuda"])
            
        cmd.extend([
            "-ss", str(start),
            "-i", video_path,
            "-t", str(duration),
            "-c:v", self.encoder,
            "-c:a", "aac", "-b:a", "128k",
            "-vf", vf,
            "-avoid_negative_ts", "make_zero",
            output_path
        ])
        
        # Add GPU specific flags
        if self.use_gpu:
            if "nvenc" in self.encoder:
                cmd.extend(["-preset", "p4", "-rc", "vbr", "-cq", "24"])
        else:
            cmd.extend(["-preset", "ultrafast", "-crf", "28"])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            
            if proc.returncode == 0:
                return os.path.exists(output_path)
            else:
                logger.error("video_clip: ffmpeg split failed: %s", stderr.decode())
        except Exception as e:
            logger.error("video_clip: split error: %s", e)
            
        return False
