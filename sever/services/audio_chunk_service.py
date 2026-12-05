from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np

from sever.config.static import resolve_ffmpeg_path
from sever.core.audio_native import av_audio_duration, decode_audio, write_wav
from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState

logger = logging.getLogger(__name__)

_TARGET_CHUNK_DURATION = 300  # 5 minutes
_SPLIT_TOLERANCE = 30         # ±30 seconds
_MIN_SILENCE_LEN_MS = 500     # 500ms minimum silence
_SILENCE_THRESH_OFFSET = 16   # dB below average

# Full-file numpy decode costs ~4 bytes/sample (float32): an 8h source is
# ~1.8G RAM per job. Above this duration, skip silence detection and split
# on fixed intervals with streaming ffmpeg extraction (low, bounded RAM).
_MAX_FULL_DECODE_SECONDS = 7200  # 2h


class CachedAudioReviewRequired(RuntimeError):
    """Upstream replay must be parked without spending an automatic retry."""


class AudioChunkService:
    def __init__(self, blackboard: BlackboardClient | None = None):
        self._blackboard = blackboard

    async def assert_split_safe(self, job_id: str) -> None:
        """Fence upstream replay before overwriting durable chunk media/state.

        Legacy chunks have no source fingerprint proving that a fresh split is
        identical. Recovery must review/reuse that cache explicitly rather than
        reset STT, translations and overlays to pending.
        """
        if not self._blackboard:
            raise RuntimeError("BlackboardClient required for split replay guard")
        fields = await self._blackboard.get_job_fields(job_id)
        if not fields:
            raise CachedAudioReviewRequired("audio_chunk cached_downstream_review: parent missing")
        if str(fields.get("recovery_terminal", "")).strip().lower() == "true":
            raise CachedAudioReviewRequired("audio_chunk cached_downstream_review: job is held")
        try:
            count = int(fields.get("num_chunks") or "0")
        except (TypeError, ValueError):
            count = -1
        # persist_chunks records the count before writing the first chunk. Also
        # check chunk zero to protect legacy records missing the parent count.
        existing = count != 0 or bool(await self._blackboard.get_chunk_fields(job_id, 0))
        if not existing:
            return
        await self._blackboard.set_job_fields(job_id, {
            "recovery_terminal": "true",
            "recovery_terminal_reason": "operator_cached_downstream_review:audio_chunk_replay",
            "recovery_terminal_stage": "audio_chunk",
        })
        raise CachedAudioReviewRequired("audio_chunk cached_downstream_review: existing chunks preserved")

    async def split_into_chunks(
        self,
        job_id: str,
        video_path: Optional[str],
        vocals_path: Optional[str],
        output_dir: str,
        background_video_path: Optional[str] = None,
    ) -> dict:
        """Business logic for audio extraction and splitting."""
        if self._blackboard:
            await self.assert_split_safe(job_id)
        os.makedirs(output_dir, exist_ok=True)

        audio_path = await self._resolve_audio_source(video_path, vocals_path, output_dir)

        source_duration = await asyncio.to_thread(self._probe_duration, audio_path)
        if source_duration > _MAX_FULL_DECODE_SECONDS:
            # Long-file path: fixed-interval boundaries + streaming per-chunk
            # ffmpeg extraction. Never loads the whole audio into numpy.
            logger.warning(
                "audio_chunk_service: job_id=%s duration=%.1fs exceeds %ds; "
                "using low-RAM fixed-interval split (no silence detection)",
                job_id, source_duration, _MAX_FULL_DECODE_SECONDS,
            )
            split_points = self._fixed_split_points(source_duration)
            chunk_paths = await self._split_audio_chunks_ffmpeg(audio_path, split_points, output_dir)
            video_source_path = background_video_path if background_video_path and Path(background_video_path).exists() else video_path
            video_chunk_paths = await self._split_video_chunks(video_source_path, split_points, output_dir)
            return {
                "num_chunks": len(split_points) - 1,
                "chunk_paths": chunk_paths,
                "split_points": split_points,
                "video_chunk_paths": video_chunk_paths,
                "total_duration": source_duration,
            }

        audio, sample_rate = await asyncio.to_thread(decode_audio, audio_path)
        total_duration = audio.shape[0] / sample_rate

        logger.info(
            "audio_chunk_service: job_id=%s total_duration=%.1fs",
            job_id, total_duration
        )

        silence_points = await asyncio.to_thread(self._detect_silence_points, audio, sample_rate)
        split_points = self._find_best_split_points(silence_points, total_duration)
        num_chunks = len(split_points) - 1

        chunk_paths = await asyncio.to_thread(
            self._split_audio_chunks, audio, sample_rate, split_points, output_dir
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
        original_vocals_paths: list[str] | None = None,
    ) -> None:
        """Standardized persistence for chunk records."""
        if not self._blackboard:
            raise RuntimeError("BlackboardClient required for persist_chunks")

        if original_vocals_paths and len(original_vocals_paths) != len(chunk_paths):
            raise ValueError("Original vocals must cover every source chunk")
        await self.assert_split_safe(job_id)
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
            if original_vocals_paths:
                fields["source_audio_segment_path"] = chunk_path
                fields["original_vocals_path"] = original_vocals_paths[i]
            fields.update({
                f"overlay_chunk_state:{language}": StageState.PENDING.value
                for language in target_languages
                if language != "vi"
            })
            fields.update({
                f"translate_state:{language}": StageState.PENDING.value
                for language in target_languages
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
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)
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

        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {stderr.decode()}")

        return audio_path

    def _find_downloaded_audio(self, directory: Path) -> Path | None:
        candidates = [
            path
            for path in directory.iterdir()
            if path.is_file()
            and path.name != "audio_original.wav"
            and not path.name.startswith("audio_chunk_")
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

    def _detect_silence_points(self, audio: np.ndarray, sample_rate: int) -> list[dict]:
        window = max(1, int(_MIN_SILENCE_LEN_MS / 1000.0 * sample_rate))
        if audio.shape[0] == 0:
            return []
        mono = audio.mean(axis=1) if audio.ndim > 1 else audio

        # Threshold is fixed dB below the average level, mirroring the old
        # pydub path (silence_thresh = audio.dBFS - offset).
        rms = float(np.sqrt(np.mean(mono ** 2)))
        if rms <= 0:
            return []
        threshold_db = 20.0 * np.log10(max(rms, 1e-9)) - _SILENCE_THRESH_OFFSET
        threshold_lin = 10 ** (threshold_db / 20.0)

        # Mark non-silent windows (window RMS >= threshold), then derive the
        # silence gaps between them.
        nonsilent: list[tuple[int, int]] = []
        start: int | None = None
        n = mono.shape[0]
        pos = 0
        while pos < n:
            chunk = mono[pos : pos + window]
            chunk_rms = float(np.sqrt(np.mean(chunk ** 2))) if chunk.size else 0.0
            if chunk_rms >= threshold_lin:
                if start is None:
                    start = pos
            elif start is not None:
                nonsilent.append((start, pos))
                start = None
            pos += window
        if start is not None:
            nonsilent.append((start, n))

        silence_points = []
        for i in range(len(nonsilent) - 1):
            silence_start = nonsilent[i][1] / sample_rate
            silence_end = nonsilent[i + 1][0] / sample_rate
            if (silence_end - silence_start) > 0.5:
                silence_points.append({
                    "time": (silence_start + silence_end) / 2,
                    "duration": silence_end - silence_start,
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

    @staticmethod
    def _probe_duration(audio_path: str) -> float:
        """Best-effort source duration in seconds; 0.0 when unreadable."""
        try:
            return float(av_audio_duration(audio_path))
        except Exception:
            return 0.0

    @staticmethod
    def _fixed_split_points(total_duration: float) -> list[float]:
        """Even ~5-minute boundaries without silence detection (long files)."""
        points = [0.0]
        pos = 0.0
        while pos + _TARGET_CHUNK_DURATION < total_duration:
            pos += _TARGET_CHUNK_DURATION
            points.append(pos)
        if points[-1] < total_duration:
            points.append(total_duration)
        return points

    async def _split_audio_chunks_ffmpeg(
        self, audio_path: str, split_points: list[float], output_dir: str
    ) -> list[str]:
        """Extract wav chunks via ffmpeg seeking (streaming, bounded RAM)."""
        paths = []
        for i in range(len(split_points) - 1):
            start = split_points[i]
            duration = split_points[i + 1] - split_points[i]
            chunk_path = os.path.join(output_dir, f"audio_chunk_{i}.wav")
            cmd = [
                self._ffmpeg_command(), "-y",
                "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
                "-i", str(audio_path),
                "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                chunk_path,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)
            except BaseException:
                if proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                raise
            if proc.returncode != 0:
                raise RuntimeError(f"FFmpeg audio chunk error: chunk {i}: {stderr.decode(errors='replace')}")
            paths.append(chunk_path)
        return paths

    def _split_audio_chunks(self, audio: np.ndarray, sample_rate: int, split_points: list[float], output_dir: str) -> list[str]:
        paths = []
        for i in range(len(split_points) - 1):
            start = int(split_points[i] * sample_rate)
            end = int(split_points[i + 1] * sample_rate)
            chunk_path = os.path.join(output_dir, f"audio_chunk_{i}.wav")
            write_wav(chunk_path, audio[start:end], sample_rate)
            paths.append(chunk_path)
        return paths

    async def _split_video_chunks(self, video_path: Optional[str], split_points: list[float], output_dir: str) -> list[str]:
        if not video_path:
            raise ValueError("No video_path provided for video chunk split")

        # Frame-accurate re-encode cut: -c copy would snap each cut to the
        # preceding keyframe, so video chunks would start up to one GOP before
        # the matching audio chunk and drift out of order at every boundary.
        from sever.core.ffmpeg import FFmpegRunner

        ffmpeg = FFmpegRunner()
        geometry = await self._probe_video_geometry(video_path)
        paths = []
        for i in range(len(split_points) - 1):
            start = split_points[i]
            duration = split_points[i + 1] - split_points[i]
            chunk_path = os.path.join(output_dir, f"video_chunk_{i}.mp4")
            try:
                await ffmpeg.extract_segment(video_path, chunk_path, start, duration)
            except Exception as exc:
                raise RuntimeError(f"FFmpeg video chunk error: chunk {i}: {exc}") from exc
            if not await self._has_video_stream(ffmpeg.ffprobe_path, chunk_path):
                # Sources whose audio track outruns the video track (common for
                # re-uploaded drama recaps) yield audio-only chunks past the
                # video end. Every downstream stage needs a video stream, so
                # pad with black frames and keep the real audio.
                logger.warning(
                    "audio_chunk: video_chunk_%d has no video stream (past source video end) — padding with black frames",
                    i,
                )
                await self._pad_video_with_black(ffmpeg.ffmpeg_path, chunk_path, duration, geometry)
            paths.append(chunk_path)
        return paths

    async def _probe_video_geometry(self, video_path: str) -> tuple[int, int, float]:
        w, h, fps = 852, 480, 25.0
        try:
            from sever.core.ffmpeg import FFmpegRunner

            ffprobe = FFmpegRunner().ffprobe_path
            proc = await asyncio.create_subprocess_exec(
                ffprobe, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,avg_frame_rate",
                "-of", "json", video_path,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await proc.communicate()
            stream = (json.loads(stdout or b"{}").get("streams") or [{}])[0]
            w = int(stream.get("width") or w)
            h = int(stream.get("height") or h)
            num, _, den = str(stream.get("avg_frame_rate") or "").partition("/")
            if num and den and float(den) > 0:
                fps = float(num) / float(den)
        except Exception:
            logger.debug("audio_chunk: video geometry probe failed for %s", video_path, exc_info=True)
        return w, h, fps if fps > 0 else 25.0

    @staticmethod
    async def _has_video_stream(ffprobe_path: str, path: str) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                ffprobe_path, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", path,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await proc.communicate()
            return bool((stdout or b"").strip())
        except Exception:
            return True

    @staticmethod
    async def _pad_video_with_black(ffmpeg_path: str, chunk_path: str, duration: float, geometry: tuple[int, int, float]) -> None:
        w, h, fps = geometry
        tmp_path = f"{chunk_path}.pad.mp4"
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_path, "-hide_banner", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps:.3f}:d={duration:.3f}",
            "-i", chunk_path,
            "-map", "0:v", "-map", "1:a?",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-shortest", "-movflags", "+faststart", tmp_path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"black-frame padding failed for {chunk_path}: {stderr.decode(errors='replace')[:300]}")
        os.replace(tmp_path, chunk_path)
