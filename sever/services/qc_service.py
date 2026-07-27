from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sever.config.static import ensure_tools_on_path, resolve_ffmpeg_path

from pydub import AudioSegment  # type: ignore
AudioSegment.converter = resolve_ffmpeg_path()

ensure_tools_on_path()

logger = logging.getLogger(__name__)

class QCService:
    """Quality Control service for TTS audio validation and post-processing."""

    def __init__(self, ffmpeg_path: str | None = None):
        self.ffmpeg_path = ffmpeg_path or resolve_ffmpeg_path()

    async def validate_audio(self, audio_path: str) -> Tuple[bool, str]:
        """Check if audio file is valid (exists, size, duration)."""
        if not os.path.exists(audio_path):
            return False, "file_not_found"
            
        size = os.path.getsize(audio_path)
        if size < 1000: # 1KB
            return False, "file_too_small"
            
        try:
            # We use a thread for pydub to avoid blocking
            def _get_duration():
                audio_segment = self._audio_segment()
                audio = audio_segment.from_file(audio_path)
                return len(audio) / 1000.0
                
            duration = await asyncio.to_thread(_get_duration)
            if duration < 0.1:
                return False, "duration_too_short"
                
            return True, "ok"
        except FileNotFoundError as e:
            if "ffprobe" not in str(e):
                logger.error("qc_service: validation error for %s: %s", audio_path, e)
                return False, "corrupt_file"
            duration = await self._duration_with_ffmpeg(audio_path)
            if duration < 0.1:
                return False, "duration_too_short"
            return True, "ok"
        except Exception as e:
            logger.error("qc_service: validation error for %s: %s", audio_path, e)
            return False, "corrupt_file"

    async def _duration_with_ffmpeg(self, audio_path: str) -> float:
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg_path,
            "-i",
            audio_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", stderr.decode(errors="replace"))
        if not match:
            raise RuntimeError(f"Could not read duration for audio {audio_path}")
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    async def detect_silence(self, audio_path: str, threshold: int = -30, min_silence_len: int = 200) -> Tuple[float, float]:
        """Detect silence at start and end of audio file."""
        from pydub.silence import detect_silence

        def _process():
            audio_segment = self._audio_segment()
            audio = audio_segment.from_file(audio_path)
            ranges = detect_silence(audio, min_silence_len=min_silence_len, silence_thresh=threshold)

            start_silence = 0.0
            if ranges and ranges[0][0] == 0:
                start_silence = ranges[0][1] / 1000.0

            end_silence = 0.0
            if ranges and ranges[-1][1] >= len(audio) - 50:
                end_silence = (len(audio) - ranges[-1][0]) / 1000.0

            return start_silence, end_silence

        try:
            return await asyncio.to_thread(_process)
        except FileNotFoundError as e:
            if "ffprobe" not in str(e):
                raise
            logger.warning("qc_service: ffprobe missing; skipping silence detection for %s", audio_path)
            return 0.0, 0.0

    async def trim_silence(self, input_path: str, output_path: str, start: float, end: float) -> bool:
        """Trim silence using FFmpeg for better performance/quality."""
        # Padding: keep 50ms
        trim_start = max(0, start - 0.05)
        
        # Get duration first
        def _get_dur():
            audio_segment = self._audio_segment()
            return len(audio_segment.from_file(input_path)) / 1000.0
        
        total_dur = await asyncio.to_thread(_get_dur)
        trim_duration = total_dur - trim_start - max(0, end - 0.05)
        
        if trim_duration <= 0.2:
            logger.warning("qc_service: trimmed duration too short (%.2fs), skipping trim", trim_duration)
            return False
            
        fade_out_start = max(0, trim_duration - 0.05)
        
        cmd = [
            self.ffmpeg_path, "-y",
            "-ss", str(trim_start),
            "-t", str(trim_duration),
            "-i", input_path,
            "-af", f"afade=t=out:st={fade_out_start}:d=0.05",
            "-c:a", "libmp3lame", "-b:a", "192k",
            output_path
        ]
        
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise

            if proc.returncode == 0:
                return os.path.exists(output_path)
            else:
                logger.error("qc_service: ffmpeg trim failed: %s", stderr.decode())
        except (asyncio.TimeoutError, Exception) as e:
            logger.error("qc_service: trim error: %s", e)

        return False

    def _audio_segment(self):
        from pydub import AudioSegment

        return AudioSegment
