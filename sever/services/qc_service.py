"""Quality Control service for TTS audio validation and post-processing."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import List, Tuple

import numpy as np

from sever.config.static import ensure_tools_on_path, resolve_ffmpeg_path
from sever.core.audio_native import av_audio_duration, decode_audio

ensure_tools_on_path()

logger = logging.getLogger(__name__)


class AudioQualityError(ValueError, RuntimeError):
    """Machine-readable quality stop, retaining raw capture provenance."""
    quality_state = "failed_quality"

    def __init__(self, message, *, error_code="audio_quality", audio_path=None):
        super().__init__(message)
        self.error_code = error_code
        self.raw_path = ""
        self.raw_sha256 = ""
        if audio_path:
            import json
            from pathlib import Path
            try:
                provenance = json.loads(Path(audio_path).with_suffix(".provenance.json").read_text(encoding="utf-8"))
                self.raw_path = provenance.get("raw_path", "")
                self.raw_sha256 = provenance.get("raw_sha256", "")
                if self.raw_path:
                    from sever.services.raw_audio_store import retain_failed_audio
                    retain_failed_audio(self.raw_path, error_code)
            except (OSError, ValueError):
                pass


class QCService:
    """Quality Control service for TTS audio validation and post-processing."""

    def __init__(self, ffmpeg_path: str | None = None):
        self.ffmpeg_path = ffmpeg_path or resolve_ffmpeg_path()

    async def validate_audio(self, audio_path: str) -> Tuple[bool, str]:
        """Check if audio file is valid (exists, size, duration)."""
        if not os.path.exists(audio_path):
            return False, "file_not_found"

        size = os.path.getsize(audio_path)
        if size < 1000:  # 1KB
            return False, "file_too_small"

        try:
            # PyAV container reads happen in a thread to avoid blocking.
            duration = await asyncio.to_thread(av_audio_duration, audio_path)
        except Exception as e:
            logger.error("qc_service: validation error for %s: %s", audio_path, e)
            return False, "corrupt_file"
        if duration < 0.1:
            return False, "duration_too_short"

        return True, "ok"

    async def detect_silence(self, audio_path: str, threshold: int = -30, min_silence_len: int = 200) -> Tuple[float, float]:
        """Detect silence at start and end of audio file."""
        def _process() -> Tuple[float, float]:
            samples, sample_rate = decode_audio(audio_path)
            mono = samples.mean(axis=1) if samples.ndim > 1 else samples
            window = max(1, int(min_silence_len / 1000.0 * sample_rate))
            threshold_lin = 10 ** (threshold / 20.0)
            n = mono.shape[0]

            silence_ranges: list[Tuple[int, int]] = []
            pos = 0
            while pos < n:
                chunk = mono[pos : pos + window]
                if chunk.size and float(np.sqrt(np.mean(chunk ** 2))) < threshold_lin:
                    if silence_ranges and silence_ranges[-1][1] == pos:
                        silence_ranges[-1] = (silence_ranges[-1][0], pos + chunk.size)
                    else:
                        silence_ranges.append((pos, pos + chunk.size))
                pos += window

            start_silence = 0.0
            if silence_ranges and silence_ranges[0][0] == 0:
                start_silence = silence_ranges[0][1] / sample_rate

            end_silence = 0.0
            end_margin = max(1, int(0.05 * sample_rate))
            if silence_ranges and silence_ranges[-1][1] >= n - end_margin:
                end_silence = (n - silence_ranges[-1][0]) / sample_rate

            return start_silence, end_silence

        try:
            return await asyncio.to_thread(_process)
        except Exception as e:
            logger.warning("qc_service: silence detection failed for %s: %s", audio_path, e)
            return 0.0, 0.0

    async def trim_silence(self, input_path: str, output_path: str, start: float, end: float) -> bool:
        """Trim silence using FFmpeg for better performance/quality."""
        # Padding: keep 50ms
        trim_start = max(0, start - 0.05)

        # Get duration first
        def _get_dur() -> float:
            return av_audio_duration(input_path)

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
            except Exception:
                if proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                raise
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass

            if proc.returncode == 0:
                return os.path.exists(output_path)
            else:
                logger.error("qc_service: ffmpeg trim failed: %s", stderr.decode())
        except Exception as e:
            logger.error("qc_service: trim error: %s", e)

        return False
