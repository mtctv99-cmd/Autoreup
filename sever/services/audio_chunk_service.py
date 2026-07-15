from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.config.static import resolve_ffmpeg_path

from pydub import AudioSegment  # type: ignore
AudioSegment.converter = resolve_ffmpeg_path()

logger = logging.getLogger(__name__)

_TARGET_CHUNK_DURATION = 300  # 5 minutes
_SPLIT_TOLERANCE = 30         # ±30 seconds
_MIN_SILENCE_LEN_MS = 500     # 500ms minimum silence
_SILENCE_THRESH_OFFSET = 16   # dB below average

class AudioChunkService:
    def __init__(self, blackboard: BlackboardClient | None = None):
        self._blackboard = blackboard

    async def split_into_chunks(
        self,
        job_id: str,
        video_path: Optional[str],
        vocals_path: Optional[str],
        output_dir: str,
        background_video_path: Optional[str] = None,
    ) -> dict:
        """Business logic for audio extraction and splitting."""
        os.makedirs(output_dir, exist_ok=True)

        audio_path = await self._resolve_audio_source(video_path, vocals_path, output_dir)

        audio = await asyncio.to_thread(AudioSegment.from_wav, audio_path)
        total_duration = len(audio) / 1000.0
        
        logger.info(
            "audio_chunk_service: job_id=%s total_duration=%.1fs",
            job_id, total_duration
        )

        silence_points = await asyncio.to_thread(self._detect_silence_points, audio)
        split_points = self._find_best_split_points(silence_points, total_duration)
        num_chunks = len(split_points) - 1
        
        chunk_paths = await asyncio.to_thread(
            self._split_audio_chunks, audio, split_points, output_dir
        )
        video_source_path = background_video_path if background_video_path and Path(background_video_path).exists() else video_path
        video_chunk_paths = await self._split_video_chunks(video_source_path, split_points, output_dir)

        return {
            "num_chunks": num_chunks,
            "chunk_paths": chunk_paths,
            "split_points": split_points,
            "video_chunk_paths": video_chunk_paths,
            "total_duration": total_duration
        }

    async def persist_chunks(
        self,
        job_id: str,
        num_chunks: int,
        chunk_paths: list[str],
        split_points: list[float],
        video_chunk_paths: list[str],
    ) -> None:
        """Standardized persistence for chunk records."""
        if not self._blackboard:
            raise RuntimeError("BlackboardClient required for persist_chunks")

        now = datetime.now(tz=timezone.utc).isoformat()

        await self._blackboard.set_job_fields(
            job_id,
            {
                "num_chunks": str(num_chunks),
                "updated_at": now,
            },
        )

        job_fields = await self._blackboard.get_job_fields(job_id)
        try:
            target_languages = json.loads(job_fields.get("target_languages") or '["vi"]')
        except (TypeError, ValueError):
            target_languages = ["vi"]

        for i, chunk_path in enumerate(chunk_paths):
            start_ms = split_points[i] * 1000.0
            end_ms = split_points[i + 1] * 1000.0
            duration_ms = end_ms - start_ms
            fields = {
                "audio_segment_path": chunk_path,
                "video_chunk_path": video_chunk_paths[i],
                "start_time": str(split_points[i]),
                "end_time": str(split_points[i + 1]),
                "duration": f"{duration_ms / 1000.0:.2f}",
                "chunk_start_ms": f"{start_ms:.1f}",
                "chunk_end_ms": f"{end_ms:.1f}",
                "chunk_duration_ms": f"{duration_ms:.1f}",
                "stt_state": StageState.PENDING.value,
                "translate_state": StageState.PENDING.value,
                "overlay_chunk_state": StageState.PENDING.value,
            }
            fields.update({
                f"overlay_chunk_state:{language}": StageState.PENDING.value
                for language in target_languages
                if language != "vi"
            })
            await self._blackboard.set_chunk_fields(job_id, i, fields)
        
        logger.info("audio_chunk_service: job_id=%s persisted %d chunks", job_id, num_chunks)

    async def _resolve_audio_source(self, video_path: Optional[str], vocals_path: Optional[str], output_dir: str) -> str:
        if vocals_path and Path(vocals_path).exists():
            return vocals_path

        if not video_path:
            raise ValueError("No video_path or vocals_path provided")

        source_dir = Path(video_path) if Path(video_path).is_dir() else Path(output_dir)
        audio_source = self._find_downloaded_audio(source_dir)

        actual_video = video_path
        if not audio_source and Path(video_path).is_dir():
            for f in os.listdir(video_path):
                if f.lower().endswith((".mp4", ".mkv", ".avi", ".mov")):
                    actual_video = os.path.join(video_path, f)
                    break
            else:
                raise RuntimeError(f"No video file found in directory: {video_path}")

        audio_path = os.path.join(output_dir, "audio_original.wav")
        cmd = [
            self._ffmpeg_command(), "-i", str(audio_source or actual_video), "-vn", "-acodec", "pcm_s16le",
            "-ar", "16000", "-ac", "1", "-y", audio_path
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)
        
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {stderr.decode()}")
            
        return audio_path

    def _find_downloaded_audio(self, directory: Path) -> Path | None:
        candidates = [
            path
            for path in directory.iterdir()
            if path.is_file()
            and path.name != "audio_original.wav"
            and path.suffix.lower() in {".wav", ".m4a", ".aac", ".mp3"}
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda path: path.stat().st_mtime)

    def _ffmpeg_command(self) -> str:
        from sever.config.static import get_tools_dir

        local_ffmpeg = get_tools_dir() / "ffmpeg"
        if local_ffmpeg.exists():
            return str(local_ffmpeg)
        return "ffmpeg"

    def _detect_silence_points(self, audio: Any) -> list[dict]:
        from pydub.silence import detect_nonsilent  # type: ignore
        silence_thresh = audio.dBFS - _SILENCE_THRESH_OFFSET
        nonsilent_ranges = detect_nonsilent(
            audio, min_silence_len=_MIN_SILENCE_LEN_MS, silence_thresh=silence_thresh
        )

        silence_points = []
        for i in range(len(nonsilent_ranges) - 1):
            silence_start = nonsilent_ranges[i][1] / 1000.0
            silence_end = nonsilent_ranges[i + 1][0] / 1000.0
            if (silence_end - silence_start) > 0.5:
                silence_points.append({
                    "time": (silence_start + silence_end) / 2,
                    "duration": silence_end - silence_start
                })
        return silence_points

    def _find_best_split_points(self, silence_points: list[dict], total_duration: float) -> list[float]:
        split_points = [0.0]
        current_pos = 0.0
        while current_pos + _TARGET_CHUNK_DURATION < total_duration:
            target = current_pos + _TARGET_CHUNK_DURATION
            best = None
            min_dist = float("inf")
            for sp in silence_points:
                if current_pos < sp["time"] < total_duration:
                    dist = abs(sp["time"] - target)
                    if dist < min_dist and dist <= _SPLIT_TOLERANCE:
                        min_dist = dist
                        best = sp["time"]
            
            p = best if best else target
            split_points.append(p)
            current_pos = p
            
        if split_points[-1] < total_duration:
            split_points.append(total_duration)
        return split_points

    def _split_audio_chunks(self, audio: Any, split_points: list[float], output_dir: str) -> list[str]:
        paths = []
        for i in range(len(split_points) - 1):
            start, end = int(split_points[i] * 1000), int(split_points[i + 1] * 1000)
            chunk_path = os.path.join(output_dir, f"audio_chunk_{i}.wav")
            audio[start:end].export(chunk_path, format="wav")
            paths.append(chunk_path)
        return paths

    async def _split_video_chunks(self, video_path: Optional[str], split_points: list[float], output_dir: str) -> list[str]:
        if not video_path:
            raise ValueError("No video_path provided for video chunk split")

        paths = []
        for i in range(len(split_points) - 1):
            start = split_points[i]
            duration = split_points[i + 1] - split_points[i]
            chunk_path = os.path.join(output_dir, f"video_chunk_{i}.mp4")
            cmd = [
                self._ffmpeg_command(),
                "-hide_banner",
                "-y",
                "-ss",
                f"{start:.3f}",
                "-i",
                video_path,
                "-t",
                f"{duration:.3f}",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                chunk_path,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)
            if proc.returncode != 0:
                raise RuntimeError(f"FFmpeg video chunk error: {stderr.decode()}")
            paths.append(chunk_path)
        return paths
