from __future__ import annotations

import asyncio
from hashlib import file_digest, sha256
import json
import logging
import math
import os
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4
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


def _video_digest(path: Path) -> str:
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _source_identity(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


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
        # Chunk zero also protects legacy records missing the parent count.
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
        from sever.core.keys import inflight_key
        from sever.core.revisions import lease_context

        lease = lease_context.get()
        if lease and lease[0] == inflight_key("audio_chunk", job_id):
            media_dir = os.path.join(output_dir, "revisions", f"audio-run-{lease[1]}")
            os.makedirs(media_dir, exist_ok=True)
        else:
            media_dir = output_dir

        video_source_path = background_video_path if background_video_path and Path(background_video_path).exists() else video_path
        audio_source = self._audio_input(video_path, vocals_path, output_dir)
        sources = {Path(path): _source_identity(Path(path)) for path in (audio_source, video_source_path) if path}

        def verify_sources():
            if any(_source_identity(path) != identity for path, identity in sources.items()):
                raise RuntimeError('Audio/video source changed during split')

        audio_path = await self._resolve_audio_source(video_path, vocals_path, media_dir, audio_source=audio_source)
        verify_sources()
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
            chunk_paths = await self._split_audio_chunks_ffmpeg(audio_path, split_points, media_dir)
            verify_sources()
            video_chunk_paths = await self._split_video_chunks(video_source_path, split_points, output_dir)
            verify_sources()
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
            self._split_audio_chunks, audio, sample_rate, split_points, media_dir
        )
        verify_sources()
        video_chunk_paths = await self._split_video_chunks(video_source_path, split_points, output_dir)
        verify_sources()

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
        *,
        enqueue_stt: bool = False,
    ) -> None:
        """Standardized persistence for chunk records."""
        if not self._blackboard:
            raise RuntimeError("BlackboardClient required for persist_chunks")

        if original_vocals_paths and len(original_vocals_paths) != len(chunk_paths):
            raise ValueError("Original vocals must cover every source chunk")
        if not 0 < num_chunks == len(chunk_paths) == len(video_chunk_paths) == len(split_points) - 1:
            raise ValueError('Audio metadata must cover every chunk and boundary')
        await self.assert_split_safe(job_id)
        now = datetime.now(tz=timezone.utc).isoformat()
        job_fields = await self._blackboard.get_job_fields(job_id)
        rows = []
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
            rows.append(fields)
        await self._blackboard.commit_audio_chunks(job_id, rows, now, job_fields, enqueue_stt=enqueue_stt)

        logger.info("audio_chunk_service: job_id=%s persisted %d chunks", job_id, num_chunks)

    def _audio_input(self, video_path: Optional[str], vocals_path: Optional[str], output_dir: str) -> str:
        if vocals_path and Path(vocals_path).is_file():
            return vocals_path
        if not video_path:
            raise ValueError("No video_path or vocals_path provided")
        source_dir = Path(video_path) if Path(video_path).is_dir() else Path(output_dir)
        downloaded = self._find_downloaded_audio(source_dir)
        if downloaded:
            return str(downloaded)
        if Path(video_path).is_dir():
            found = next((file for file in source_dir.iterdir() if file.is_file()
                          and file.suffix.lower() in {'.mp4', '.mkv', '.avi', '.mov'}), None)
            if found is None:
                raise RuntimeError(f"No video file found in directory: {video_path}")
            return str(found)
        return video_path

    async def _resolve_audio_source(self, video_path: Optional[str], vocals_path: Optional[str], output_dir: str,
                                    *, audio_source: str | None = None) -> str:
        source = audio_source or self._audio_input(video_path, vocals_path, output_dir)
        if source == vocals_path:
            return source
        audio_path = os.path.join(output_dir, "audio_original.wav")
        cmd = [
            self._ffmpeg_command(), "-i", source, "-vn", "-acodec", "pcm_s16le",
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
        from sever.core.exceptions import NVENCCapacityError
        from sever.core.ffmpeg import FFmpegRunner

        if any(not math.isfinite(point) or point < 0 for point in split_points) or any(
            start >= end for start, end in zip(split_points, split_points[1:])
        ):
            raise ValueError('Invalid video split boundaries')
        ffmpeg = FFmpegRunner()
        source = Path(video_path)
        source_stat = _source_identity(source)
        fingerprint = await asyncio.to_thread(_video_digest, source)
        geometry = await self._probe_video_geometry(video_path)
        # ponytail: namespace per input + trim + encoder recipe. Bump v1 when extract/padding flags change.
        binary = Path(shutil.which(ffmpeg.ffmpeg_path) or ffmpeg.ffmpeg_path).resolve()
        recipe = [1, fingerprint, split_points, str(binary), _source_identity(binary), ffmpeg._hw_encode_options(), geometry]
        directory = Path(output_dir) / '.audio-video-checkpoints' / sha256(json.dumps(recipe).encode()).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, (start, end) in enumerate(zip(split_points, split_points[1:])):
            duration = end - start
            record = directory / f'{i}.json'
            cached = None
            try:
                stamp = json.loads(record.read_text(encoding='utf-8'))
                if (isinstance(stamp, dict) and isinstance(stamp.get('file'), str)
                        and Path(stamp['file']).name == stamp['file'] and stamp['file'].endswith('.mp4')):
                    candidate = directory / stamp['file']
                    if not candidate.is_symlink() and await asyncio.to_thread(_video_digest, candidate) == stamp.get('sha256'):
                        cached = candidate
            except (OSError, UnicodeError, ValueError):
                pass
            if _source_identity(source) != source_stat:
                raise RuntimeError('Video source changed during checkpoint split')
            if cached is None:
                with TemporaryDirectory(prefix='part-', dir=directory) as temporary:
                    staged = Path(temporary) / 'video.mp4'
                    try:
                        await ffmpeg.extract_segment(video_path, str(staged), start, duration)
                    except NVENCCapacityError:
                        raise
                    except Exception as exc:
                        raise RuntimeError(f'FFmpeg video chunk error: chunk {i}: {exc}') from exc
                    if not await self._has_video_stream(ffmpeg.ffprobe_path, str(staged)):
                        await self._pad_video_with_black(ffmpeg.ffmpeg_path, str(staged), duration, geometry)
                    if not await self._has_video_stream(ffmpeg.ffprobe_path, str(staged)):
                        raise RuntimeError(f'Invalid video checkpoint chunk {i}')
                    if _source_identity(source) != source_stat:
                        raise RuntimeError('Video source changed during checkpoint split')
                    cached = directory / f'{i}-{uuid4().hex}.mp4'
                    with staged.open('rb+') as stream:
                        os.fsync(stream.fileno())
                    digest = await asyncio.to_thread(_video_digest, staged)
                    os.replace(staged, cached)  # unique immutable media; never overwrite a prior output
                    commit = Path(temporary) / 'commit.json'
                    with commit.open('w', encoding='utf-8') as stream:
                        json.dump({'file': cached.name, 'sha256': digest}, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(commit, record)  # incomplete/orphan media is never a valid checkpoint
            paths.append(str(cached))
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
            if proc.returncode != 0:
                raise RuntimeError(f'ffprobe failed for video checkpoint: {path}')
            return bool((stdout or b"").strip())
        except OSError as exc:
            raise RuntimeError('ffprobe unavailable for video checkpoint') from exc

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
