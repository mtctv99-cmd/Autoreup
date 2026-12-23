"""STTWorker — Chuyển audio chunk thành các segments văn bản.

Stage thứ 5 trong pipeline.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

from sever.adapters_stt import STTAdapter, get_stt_transcriber
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.stt_service import STTService

logger = logging.getLogger(__name__)

@dataclass
class STTInput:
    job_id: str
    chunk_index: int
    audio_path: str
    output_dir: str

@dataclass
class STTOutput:
    job_id: str
    chunk_index: int
    segments: List[Dict[str, Any]]
    output_dir: str
    fingerprint: str = ""

class STTWorker(StageWorkerBase):
    def __init__(self, *args, adapter: STTAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._adapter = adapter or STTAdapter()
        self._stt_service = STTService()

    async def on_start(self) -> None:
        logger.info("stt_worker: pre-loading STT model...")
        await asyncio.to_thread(get_stt_transcriber)
        logger.info("stt_worker: STT model loaded")

    async def load_input(self, item: dict) -> STTInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])

        # Load chunk data
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
        audio_path = chunk_data.get("audio_segment_path")

        # Load job data for output_dir
        job_data = await self._blackboard.get_job_fields(job_id)
        output_dir = job_data.get("output_dir", "")

        # Fallback to disk artifacts if Redis chunk fields are missing
        if not audio_path and output_dir:
            disk_wav = Path(output_dir) / f"audio_chunk_{chunk_index}.wav"
            if disk_wav.exists():
                audio_path = str(disk_wav)
                await self._blackboard.set_chunk_fields(job_id, chunk_index, {"audio_segment_path": audio_path})

        if not audio_path:
            raise ValueError(f"Missing audio_segment_path for job {job_id} chunk {chunk_index}")

        return STTInput(
            job_id=job_id,
            chunk_index=chunk_index,
            audio_path=audio_path,
            output_dir=output_dir,
        )

    async def validate_preconditions(self, stage_input: STTInput) -> None:
        if not Path(stage_input.audio_path).exists():
            raise FileNotFoundError(f"Audio file not found: {stage_input.audio_path}")

    async def execute_stage(self, stage_input: STTInput) -> STTOutput:
        from sever.core.content_identity import content_fingerprint
        from sever.adapters_stt import STTQualityError, _MODEL_IDS
        from sever.config.static import get_models_dir, get_stt_device
        model_root = get_models_dir() / "modelscope/hub/models/iic"
        # Include local model/config bytes, so replacing weights at the same path
        # cannot authorize reuse. Remote-only model IDs remain explicit inputs.
        model_files = sorted(path for model_id in _MODEL_IDS.values()
                             for path in (model_root / model_id.split("/", 1)[-1]).rglob("*")
                             if path.is_file() and path.suffix.lower() in {".pt", ".pth", ".bin", ".onnx", ".json", ".yaml", ".yml", ".txt"})
        identity = await asyncio.to_thread(
            content_fingerprint, "stt", inputs={"chunk": stage_input.chunk_index},
            config={"models": _MODEL_IDS, "model_root": str(get_models_dir()),
                    "device": str(get_stt_device()), "segmentation_policy": "token_islands_v2"},
            files=[stage_input.audio_path, *model_files],
        )
        stored = await self._blackboard.get_chunk_fields(stage_input.job_id, stage_input.chunk_index)
        if stored.get("stt_fingerprint") == identity and "segments" in stored:
            return STTOutput(stage_input.job_id, stage_input.chunk_index,
                             json.loads(stored["segments"]), stage_input.output_dir, identity)
        # Legacy disk artifacts are retained for diagnostics/manual recovery, never
        # accepted solely because their filename or segment count matches.
        try:
            result = await self._adapter.transcribe_chunk(stage_input.audio_path)
        except STTQualityError as exc:
            await self._blackboard.set_chunk_fields(stage_input.job_id, stage_input.chunk_index, {
                "stt_quality_state": exc.quality_state, "stt_quality_reason": exc.reason,
                "stt_quality_segments": json.dumps(exc.segment_indices),
                "stt_quality_attempts": str(exc.attempts),
            })
            raise
        if not result.segments:
            from pydub import AudioSegment
            samples = await asyncio.to_thread(AudioSegment.from_file, stage_input.audio_path)
            if not len(samples) or any(samples.get_array_of_samples()):
                from sever.core.quality import QualityReviewError
                raise QualityReviewError("empty transcript without verified digital silence")
            logger.warning(
                "stt_worker: transcription returned 0 segments for job %s chunk %d",
                stage_input.job_id,
                stage_input.chunk_index,
            )

        for segment in result.segments:
            index = int(segment.get("index", 0))
            existing = await self._blackboard.get_segment_fields(stage_input.job_id, stage_input.chunk_index, index)
            if isinstance(existing.get("manual_source_text"), str):
                if stored.get("segments") and len(json.loads(stored["segments"])) != len(result.segments):
                    from sever.core.quality import QualityReviewError
                    raise QualityReviewError("recognition boundaries changed around operator edits", [index])
                segment["text"] = existing["manual_source_text"]
        return STTOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            segments=result.segments,
            output_dir=stage_input.output_dir,
            fingerprint=identity,
        )

    async def persist_done(self, output: STTOutput) -> None:
        # 1. Save to Redis Blackboard
        segments_json = json.dumps(output.segments, ensure_ascii=False)
        await self._blackboard.set_chunk_fields(
            output.job_id,
            output.chunk_index,
            {
                "segments": segments_json,
                "stt_fingerprint": output.fingerprint,
                "stt_quality_state": "validated",
                "stt_segments_count": str(len(output.segments)),
                "total_segments": str(len(output.segments)),
            },
        )
        
        # 2. Save to file via service (delegate file I/O)
        if output.output_dir:
            from sever.core.revisions import revision_context
            context = revision_context.get()
            output_dir = (str(Path(output.output_dir) / "revisions" / f"stt_{context[2]}")
                          if context else output.output_dir)
            legacy = Path(output_dir) / "stt" / f"chunk_{output.chunk_index}_segments.jsonl"
            if legacy.exists():
                import shutil
                from sever.core.content_identity import file_digest
                backup = legacy.with_name(legacy.name + "." + file_digest(legacy) + ".bak")
                if not backup.exists():
                    shutil.copy2(legacy, backup)
            stt_file = await self._stt_service.save_segments_to_file(
                segments=output.segments,
                output_dir=output_dir,
                chunk_index=output.chunk_index,
            )
            logger.info("stt_worker: saved segments to %s", stt_file)

    async def emit_next(self, output: STTOutput) -> None:
        from sever.core.stage_readiness import check_stage_readiness
        readiness = await check_stage_readiness(
            self._blackboard,
            output.job_id,
            "translate"
        )
        if readiness.ready:
            # translate is a job-level stage handling all languages in one run
            # (it reads target_languages from the job hash itself): the queue
            # item must carry a single language token ("vi") so
            # cas_stage_state_for_item targets the unsuffixed translate_state
            # field. A JSON list here would be treated as one bogus language
            # name and the item would never match any real state field.
            item = {
                "job_id": output.job_id,
                "item_id": f"{output.job_id}:translate",
                "language": "vi",
            }
            logger.info("stt_worker: all chunks STT done for job %s, emitting to translate", output.job_id)
            await self._detect_global_subtitle_box_if_needed(output.job_id)
            await self._queue_consumer.enqueue("queue:translate", item)
            try:
                redis_client = getattr(self._blackboard, "redis", None) or getattr(self._blackboard, "_redis", None)
                if redis_client is not None:
                    should_enqueue = await redis_client.set(
                        f"thumbnail:enqueued:{output.job_id}", "1", nx=True, ex=86400
                    )
                    if should_enqueue:
                        await redis_client.rpush("queue:thumbnail", output.job_id)
            except Exception as exc:
                logger.warning("stt_worker: failed to enqueue thumbnail for %s: %s", output.job_id, exc)
        else:
            logger.info("stt_worker: waiting for other chunks STT for job %s (reason: %s)", output.job_id, readiness.reason)

    async def _detect_global_subtitle_box_if_needed(self, job_id: str) -> None:
        """Sau khi STT xong toàn bộ chunk, chụp frame ở giữa 8 segment dài nhất để lấy 1 hộp boxblur cố định toàn video."""
        try:
            job_data = await self._blackboard.get_job_fields(job_id)
            if not job_data:
                return
            if job_data.get("subtitle_global_blur_region"):
                return
            if job_data.get("subtitle_erase_done") == "true":
                return
            if (
                job_data.get("subtitle_erase_skipped") == "true"
                and job_data.get("subtitle_erase_reason") == "remove_sub_disabled"
            ):
                return
            video_path = str(job_data.get("video_path") or "").strip()
            if not video_path or not Path(video_path).exists():
                return

            redis_client = getattr(self._blackboard, "redis", None) or getattr(self._blackboard, "_redis", None)
            if redis_client is not None:
                claimed = await redis_client.set(f"subbox:computed:{job_id}", "1", nx=True, ex=86400)
                if not claimed:
                    return

            num_chunks = int(job_data.get("num_chunks") or 0)
            all_segments: list[dict[str, Any]] = []
            for idx in range(num_chunks):
                chunk_fields = await self._blackboard.get_chunk_fields(job_id, idx)
                if not chunk_fields:
                    continue
                raw_segs = chunk_fields.get("segments")
                if not raw_segs:
                    continue
                try:
                    segs = json.loads(raw_segs)
                except Exception:
                    continue
                try:
                    chunk_offset_ms = float(chunk_fields.get("start_ms") or 0.0)
                except (TypeError, ValueError):
                    chunk_offset_ms = 0.0
                for seg in segs if isinstance(segs, list) else []:
                    if not isinstance(seg, dict):
                        continue
                    item = dict(seg)
                    if item.get("abs_start_ms") is None and item.get("start_ms") is not None:
                        try:
                            item["abs_start_ms"] = chunk_offset_ms + float(item["start_ms"])
                        except (TypeError, ValueError):
                            pass
                    if item.get("abs_end_ms") is None and item.get("end_ms") is not None:
                        try:
                            item["abs_end_ms"] = chunk_offset_ms + float(item["end_ms"])
                        except (TypeError, ValueError):
                            pass
                    all_segments.append(item)

            if not all_segments:
                return

            from sever.services.watermark_vision_service import WatermarkVisionService

            box = await WatermarkVisionService().detect_global_subtitle_box_from_segments(
                video_path=video_path,
                segments=all_segments,
                sample_count=8,
            )
            if box:
                await self._blackboard.set_job_fields(
                    job_id,
                    {"subtitle_global_blur_region": json.dumps(box, ensure_ascii=False)},
                )
                logger.info(
                    "stt_worker: saved global longest-segment subtitle box for job %s: %s",
                    job_id, box,
                )
        except Exception as exc:
            logger.warning("stt_worker: global subtitle box detection skipped for %s: %s", job_id, exc)
