"""TTSWorker — Tạo âm thanh (Text-to-Speech) cho từng segment.

Stage thứ 7 trong pipeline. Phạm vi SEGMENT.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sever.adapters_tts import TTSAdapter
from sever.config.runtime_settings import get_engine_for_voice, get_render_profile, get_runtime_settings
from sever.config.static import resolve_ffprobe_path
from sever.core.enums import StageState
from sever.core.stage_readiness import check_stage_readiness
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.qc_service import QCService

logger = logging.getLogger(__name__)

# TTS engines that load a multi-GB model into GPU VRAM. A single GPU only fits
# one resident copy, so at most one worker may run these at a time.
_GPU_TTS_ENGINES = {"omnivoice"}
# Single-owner lease: the worker holding this key is the one allowed to run GPU
# engines. It renews while working; if it stops touching GPU items the lease
# expires and another worker can take over.
_GPU_OWNER_KEY = "tts:gpu_owner"
_GPU_OWNER_TTL_SECONDS = 60
# How long a non-owner waits after deferring a GPU item, so the owner wins the
# next dequeue instead of the deferring worker hot-spinning on the same item.
_GPU_DEFER_SLEEP_SECONDS = 1.5


class TTSGpuBusy(Exception):
    """A GPU-engine segment was dequeued by a worker that is not the GPU owner.

    The item is deferred back to the queue (no retry increment) so the single
    GPU owner processes it, keeping exactly one worker resident on the GPU while
    the others stay free for CPU/cloud engines (tiktok/edge/gtts).
    """

@dataclass
class TTSInput:
    job_id: str
    chunk_index: int
    segment_index: int
    text: str
    voice_id: str
    engine: str
    output_path: str

@dataclass
class TTSOutput:
    job_id: str
    chunk_index: int
    segment_index: int
    audio_path: str
    audio_check_mode: str = "validated"
    trimmed: bool = False
    tts_duration_ms: float = 0.0

class TTSWorker(StageWorkerBase):
    _ENGINE_DEFAULT_VOICE = {
        "f5": "ngoc_huyen",
        "tiktok": "BV074_streaming",
        "edge": "vi-VN-HoaiMyNeural",
        "gtts": "gtts:vi",
    }

    def __init__(self, *args, adapter: TTSAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._redis: Any = kwargs.get("redis")
        self._adapter = adapter or TTSAdapter(redis=kwargs.get("redis"))
        self._audio_qc_service = QCService()
        self._gpu_defer_sleep_seconds = _GPU_DEFER_SLEEP_SECONDS
        self._gpu_lease_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        """Pre-load OmniVoice model on GPU if this worker owns the GPU lease.

        Non-owner workers (for CPU/cloud engines like tiktok/edge/gtts) skip
        preloading so they never touch GPU memory.
        """
        if await self._holds_gpu_ownership():
            logger.info("tts_worker: GPU owner — pre-loading OmniVoice model onto GPU...")
            await self._adapter.warmup_gpu()
            logger.info("tts_worker: OmniVoice model loaded and warm on GPU")
        else:
            logger.info("tts_worker: not GPU owner — skipping GPU model preload")

    async def _holds_gpu_ownership(self) -> bool:
        """Return True when this worker holds (or just won) the GPU-owner lease.

        Acquires the lease if free, renews it if already ours. Returns False when
        another worker owns it, signalling that this worker must defer GPU items.
        """
        redis = getattr(self, "_redis", None)
        if redis is None:
            return True
        acquired = await redis.set(
            _GPU_OWNER_KEY, self.worker_id, nx=True, ex=_GPU_OWNER_TTL_SECONDS
        )
        if acquired:
            logger.info("tts_worker: acquired GPU owner lease (worker=%s)", self.worker_id)
            return True
        current = await redis.get(_GPU_OWNER_KEY)
        if isinstance(current, bytes):
            current = current.decode()
        if current == self.worker_id:
            await redis.expire(_GPU_OWNER_KEY, _GPU_OWNER_TTL_SECONDS)
            return True
        return False

    async def _gpu_lease_renewal_loop(self) -> None:
        """Background task that renews the GPU lease while processing GPU items.

        Runs every TTL/3 seconds (20s for 60s TTL) to prevent the lease from
        expiring during long-running GPU TTS generation.
        """
        renew_interval = _GPU_OWNER_TTL_SECONDS // 3
        while True:
            try:
                await asyncio.sleep(renew_interval)
                redis = getattr(self, "_redis", None)
                if redis is None:
                    break
                current = await redis.get(_GPU_OWNER_KEY)
                if isinstance(current, bytes):
                    current = current.decode()
                if current == self.worker_id:
                    await redis.expire(_GPU_OWNER_KEY, _GPU_OWNER_TTL_SECONDS)
                    logger.debug("tts_worker: renewed GPU lease")
                else:
                    logger.debug("tts_worker: lost GPU lease, stopping renewal")
                    break
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("tts_worker: GPU lease renewal error")

    def _start_gpu_lease_renewal(self) -> None:
        """Start background GPU lease renewal if not already running."""
        if self._gpu_lease_task is None or self._gpu_lease_task.done():
            self._gpu_lease_task = asyncio.create_task(self._gpu_lease_renewal_loop())

    def _stop_gpu_lease_renewal(self) -> None:
        """Stop background GPU lease renewal."""
        if self._gpu_lease_task and not self._gpu_lease_task.done():
            self._gpu_lease_task.cancel()
            self._gpu_lease_task = None

    async def _measure_audio_duration_ms(self, audio_path: str, *, text: str = "") -> float:
        """Measure exact audio duration in milliseconds using ffprobe.

        Falls back to text-length estimation (~150 ms per character) so
        a transient ffprobe failure never sets tts_duration_ms=0, which
        would permanently block overlay_chunk readiness.
        """
        ffprobe_bin = resolve_ffprobe_path()
        cmd = [
            ffprobe_bin, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            audio_path,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            duration_s = float(stdout.decode().strip())
            return duration_s * 1000.0
        except Exception as exc:
            logger.warning(
                "tts_worker: ffprobe duration measurement failed for %s: %s",
                audio_path, exc,
            )
            if text and text.strip():
                estimated = max(len(text.strip()) * 150.0, 500.0)
                logger.info("tts_worker: estimated duration %.0f ms from %d chars", estimated, len(text.strip()))
                return estimated
            return 500.0

    async def _resolve_tts_config(self, job_data: dict[str, Any]) -> dict[str, str]:
        profile_id = job_data.get("profile_id", "0")
        tts_cfg = await self._adapter._get_profile_tts_config(profile_id)
        job_voice_id = (job_data.get("voice_id") or "").strip()
        if job_voice_id and job_voice_id != "auto":
            engine = await get_engine_for_voice(job_voice_id) or tts_cfg["engine"]
            return {**tts_cfg, "voice_id": job_voice_id, "engine": engine}

        render_profile_id = (job_data.get("render_profile_id") or "").strip()
        if render_profile_id:
            render_profile = await get_render_profile(render_profile_id)
            render_tts = render_profile.get("tts", {}) if isinstance(render_profile.get("tts"), dict) else {}
            render_voice_id = (render_tts.get("voice_id") or "").strip()
            render_engine = (render_tts.get("engine") or "").strip()
            if render_voice_id and render_voice_id != "auto":
                engine = (
                    await get_engine_for_voice(render_voice_id)
                    or render_engine
                    or tts_cfg["engine"]
                )
                return {
                    **tts_cfg,
                    "voice_id": render_voice_id,
                    "engine": engine,
                }
            if render_engine:
                return {
                    **tts_cfg,
                    "voice_id": self._ENGINE_DEFAULT_VOICE.get(render_engine, tts_cfg["voice_id"]),
                    "engine": render_engine,
                }

        # No job voice_id and no render_profile_id (or render profile has no voice).
        # Check settings defaults before falling back to hardcoded BV074_streaming.
        settings = await get_runtime_settings()
        defaults = settings.get("defaults") if isinstance(settings.get("defaults"), dict) else {}
        default_voice_id = (defaults.get("voice_id") or "").strip()
        if default_voice_id:
            engine = await get_engine_for_voice(default_voice_id) or tts_cfg["engine"]
            return {**tts_cfg, "voice_id": default_voice_id, "engine": engine}

        return tts_cfg

    async def load_input(self, item: dict) -> TTSInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        segment_index = int(item["segment_index"])

        segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not segment_data:
            raise ValueError(
                f"No translated segment found for job {job_id} chunk {chunk_index} segment {segment_index}"
            )

        text = segment_data.get("translated") or segment_data.get("text", "")

        job_data = await self._blackboard.get_job_fields(job_id)
        tts_cfg = await self._resolve_tts_config(job_data)

        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")
            
        tts_dir = Path(output_dir) / "tts" / f"chunk_{chunk_index}"
        try:
            tts_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # output_dir may be a stale path from a renamed data volume
            # (PermissionError or FileNotFoundError when parent is missing).
            # Fall back to /tmp so the worker can continue processing.
            logger.warning(
                "tts_worker: output_dir %s not usable — falling back to /tmp",
                output_dir,
            )
            tts_dir = Path("/tmp/sever_tts") / job_id / "tts" / f"chunk_{chunk_index}"
            tts_dir.mkdir(parents=True, exist_ok=True)
        output_path = str(tts_dir / f"seg_{segment_index}.mp3")
        
        return TTSInput(
            job_id=job_id,
            chunk_index=chunk_index,
            segment_index=segment_index,
            text=text,
            voice_id=tts_cfg["voice_id"],
            engine=tts_cfg["engine"],
            output_path=output_path,
        )

    async def validate_preconditions(self, stage_input: TTSInput) -> None:
        # We allow empty text now, but we'll handle it in execute_stage by generating silence
        pass

    async def execute_stage(self, stage_input: TTSInput) -> TTSOutput:
        if not stage_input.text.strip():
            logger.info("tts_worker: empty text for segment %d:%d, generating silence", 
                        stage_input.chunk_index, stage_input.segment_index)
            from sever.config.static import resolve_ffmpeg_path
            ffmpeg_bin = resolve_ffmpeg_path()
            cmd = [
                ffmpeg_bin, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", 
                "-t", "0.5", "-c:a", "libmp3lame", stage_input.output_path
            ]
            try:
                proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                await asyncio.wait_for(proc.communicate(), timeout=30)
            except Exception as e:
                raise RuntimeError("failed to create silent audio") from e
            if getattr(proc, "returncode", 0) != 0 or not Path(stage_input.output_path).exists():
                raise RuntimeError("failed to create silent audio")

            return TTSOutput(
                job_id=stage_input.job_id,
                chunk_index=stage_input.chunk_index,
                segment_index=stage_input.segment_index,
                audio_path=stage_input.output_path,
                audio_check_mode="silent_empty_text",
                tts_duration_ms=500.0,
            )

        # GPU engines (omnivoice/f5) load a multi-GB model that only fits once on
        # the GPU. Gate them behind a single-owner lease: non-owners defer the
        # item back to the queue (via TTSGpuBusy) so they never load the model,
        # staying free for CPU/cloud engines (tiktok/edge/gtts).
        is_gpu_engine = stage_input.engine in _GPU_TTS_ENGINES
        if is_gpu_engine and not await self._holds_gpu_ownership():
            raise TTSGpuBusy(
                f"GPU engine {stage_input.engine!r} busy with another worker; deferring"
            )

        if is_gpu_engine:
            self._start_gpu_lease_renewal()

        try:
            success = await self._adapter.generate_audio(
                text=stage_input.text,
                voice_id=stage_input.voice_id,
                engine=stage_input.engine,
                output_path=stage_input.output_path
            )
        finally:
            if is_gpu_engine:
                self._stop_gpu_lease_renewal()
        
        if not success:
            raise RuntimeError(f"TTS generation failed for segment {stage_input.segment_index}")

        audio_check_mode = "validated"
        trimmed = False
        valid, reason = await self._audio_qc_service.validate_audio(stage_input.output_path)
        if not valid:
            raise RuntimeError(f"TTS audio validation failed: {reason}")

        start_silence, end_silence = await self._audio_qc_service.detect_silence(stage_input.output_path)
        if start_silence + end_silence > 0.15:
            trimmed_path = stage_input.output_path.replace(".mp3", "_trimmed.mp3")
            trim_success = await self._audio_qc_service.trim_silence(
                stage_input.output_path,
                trimmed_path,
                start_silence,
                end_silence,
            )
            if trim_success and Path(trimmed_path).exists():
                shutil.move(trimmed_path, stage_input.output_path)
                valid, reason = await self._audio_qc_service.validate_audio(stage_input.output_path)
                if not valid:
                    raise RuntimeError(f"TTS audio validation failed after trim: {reason}")
                audio_check_mode = "trim_silence"
                trimmed = True

        return TTSOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            segment_index=stage_input.segment_index,
            audio_path=stage_input.output_path,
            audio_check_mode=audio_check_mode,
            trimmed=trimmed,
            tts_duration_ms=await self._measure_audio_duration_ms(stage_input.output_path, text=stage_input.text),
        )

    async def persist_done(self, output: TTSOutput) -> None:
        await self._blackboard.set_segment_fields(
            output.job_id,
            output.chunk_index,
            output.segment_index,
            {
                "audio_path": output.audio_path,
                "tts_audio_check_mode": output.audio_check_mode,
                "tts_trimmed": str(output.trimmed).lower(),
                "tts_duration_ms": str(output.tts_duration_ms),
            },
        )
        logger.info("tts_worker: segment %d:%d audio generated (%.1fms)", 
                    output.chunk_index, output.segment_index, output.tts_duration_ms)

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        if isinstance(error, TTSGpuBusy):
            item_id = item.get("item_id", "unknown")
            # Release the claim, roll RUNNING → RETRY_SCHEDULED (no retry_count
            # bump, no error fields, no stage_failed event), and requeue so the
            # GPU owner drains it. Then back off briefly to avoid hot-spinning.
            try:
                await self._inflight.release(self.stage, item_id)
            except Exception:
                logger.exception("tts_worker: failed to release inflight on GPU defer for %s", item_id)
            await self._blackboard.cas_stage_state_for_item(
                item, self.stage, StageState.RUNNING, StageState.RETRY_SCHEDULED
            )
            await self._queue_consumer.enqueue(self.queue_name, item)
            logger.debug(
                "tts_worker: GPU busy — deferred %s for the GPU owner (worker=%s)",
                item_id, self.worker_id,
            )
            await asyncio.sleep(self._gpu_defer_sleep_seconds)
            return
        job_id = item.get("job_id", "unknown")
        chunk_index = int(item["chunk_index"])
        segment_index = int(item["segment_index"])
        
        # 1. Get current retry count
        segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        retry_count = int(segment_data.get("retry_count", 0))

        # 2. If retries exceeded, fallback to silent audio
        if retry_count >= 5:
            logger.warning(
                "tts_worker: retry limit (5) exceeded for %s segment %d:%d. Falling back to silent audio.",
                job_id, chunk_index, segment_index,
            )

            # Wrap whole fallback so a bad output_dir (stale path in Redis) or
            # missing parent does NOT crash the worker — just fall through to
            # the base retry logic below.
            try:
                job_data = await self._blackboard.get_job_fields(job_id)
                output_dir = job_data.get("output_dir", "")
                tts_dir = Path(output_dir) / "tts" / f"chunk_{chunk_index}"
                # Safety: if output_dir points to a path whose root parent does
                # not exist (e.g. stale path from a renamed data volume), use
                # /tmp so the silent fallback still succeeds instead of
                # PermissionError-crashing the worker.
                try:
                    tts_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    logger.warning(
                        "tts_worker: output_dir %s not usable — falling back to /tmp for silent audio",
                        output_dir,
                    )
                    tts_dir = Path("/tmp/sever_fallback") / job_id / "tts" / f"chunk_{chunk_index}"
                    tts_dir.mkdir(parents=True, exist_ok=True)
                fallback_path = str(tts_dir / f"seg_{segment_index}_silent.mp3")

                from sever.config.static import resolve_ffmpeg_path
                ffmpeg_bin = resolve_ffmpeg_path()
                cmd = [
                    ffmpeg_bin, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                    "-t", "0.5", "-c:a", "libmp3lame", fallback_path,
                ]
                try:
                    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    await asyncio.wait_for(proc.communicate(), timeout=30)
                except Exception as e:
                    raise RuntimeError("failed to create fallback silent audio") from e
                if getattr(proc, "returncode", 0) != 0 or not Path(fallback_path).exists():
                    raise RuntimeError("failed to create fallback silent audio")

                output = TTSOutput(
                    job_id=job_id,
                    chunk_index=chunk_index,
                    segment_index=segment_index,
                    audio_path=fallback_path,
                    audio_check_mode="fallback_silent",
                    tts_duration_ms=500.0,
                )
                await self.persist_done(output)
                await self._mark_stage_done(item)
                await self.emit_next(output)

                item_id = item.get("item_id", "unknown")
                await self._inflight.release(self.stage, item_id)
                await self._heartbeat.mark_idle(processed=True)
                return
            except Exception as silent_error:
                logger.exception(
                    "tts_worker: silent audio fallback failed for %s segment %d:%d — "
                    "falling through to base retry logic: %s",
                    job_id, chunk_index, segment_index, silent_error,
                )
                # Fall through to base handle_controlled_error retry

        # 3. Otherwise use base retry logic
        await super().handle_controlled_error(item, error)

    async def emit_next(self, output: TTSOutput) -> None:
        readiness = await check_stage_readiness(
            self._blackboard,
            output.job_id,
            "overlay_chunk",
            chunk_index=output.chunk_index,
        )
        if not readiness.ready:
            logger.info("tts_worker: overlay_chunk barrier waiting: %s", readiness.reason)
            return

        await self._queue_consumer.enqueue(
            "queue:overlay_chunk",
            {
                "job_id": output.job_id,
                "chunk_index": output.chunk_index,
                "item_id": f"{output.job_id}:chunk:{output.chunk_index}",
            },
        )
