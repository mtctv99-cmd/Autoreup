"""AudioChunkWorker — tách audio từ video thành các chunks.

Stage thứ 4 trong pipeline. Chuyển đổi phạm vi từ JOB sang CHUNK.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

from sever.adapters import AudioChunkAdapter
from sever.core.exceptions import NVENCCapacityError
from sever.core.keys import inflight_key
from sever.core.revisions import lease_context
from sever.core.stage_worker_base import StageWorkerBase

logger = logging.getLogger(__name__)

@dataclass
class AudioChunkInput:
    job_id: str
    video_path: Optional[str]
    vocals_path: Optional[str]
    output_dir: str
    background_video_path: Optional[str] = None
    audio_mode: str = "tts_dubbed"

@dataclass
class AudioChunkOutput:
    job_id: str
    num_chunks: int
    chunk_paths: list[str]
    split_points: list[float]
    video_chunk_paths: list[str]
    original_vocals_paths: list[str] = field(default_factory=list)

class AudioChunkWorker(StageWorkerBase):
    """Worker tách audio thành chunks."""

    def __init__(self, *args, chunker: AudioChunkAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._adapter = chunker or AudioChunkAdapter()

    async def _consume_next(self) -> None:
        token = uuid4().hex
        claimed_at = datetime.now(tz=timezone.utc).isoformat()
        item = await self._blackboard.claim_audio_queue_item(self.worker_id, token, self._inflight_ttl, claimed_at)
        if item is None:
            await asyncio.sleep(0.25)
            return
        job_id = item["job_id"]
        context = lease_context.set((inflight_key(self.stage, job_id), token))
        try:
            await self._process_claimed_item(item, job_id, job_id, claimed_at)
        finally:
            lease_context.reset(context)

    async def _mark_stage_running(self, item: dict) -> bool:
        if "_audio_queue_row" in item:
            started = await self._blackboard.start_claimed_audio_item(item)
            if started:
                item.pop("_audio_queue_row")
            return started
        return await super()._mark_stage_running(item)

    # ------------------------------------------------------------------
    # Interface methods
    # ------------------------------------------------------------------

    async def load_input(self, item: dict) -> AudioChunkInput:
        """Load job data từ Redis."""
        job_id: str = item.get("job_id") or item.get("item_id", "")
        if not job_id:
            raise ValueError(f"Missing job_id in queue item: {item}")

        job_data = await self._blackboard.get_job_fields(job_id)

        from sever.config.runtime_settings import resolve_job_workflow_mode
        mode = await resolve_job_workflow_mode(self._blackboard, job_id, job_data)

        return AudioChunkInput(
            job_id=job_id,
            video_path=job_data.get("video_path") or None,
            vocals_path=job_data.get("vocals_path") or None,
            output_dir=job_data.get("output_dir", ""),
            background_video_path=job_data.get("background_video_path") or None,
            audio_mode=mode,
        )

    async def validate_preconditions(self, stage_input: AudioChunkInput) -> None:
        if not stage_input.output_dir:
            raise ValueError(f"Job {stage_input.job_id} has no output_dir")
        if not stage_input.video_path and not stage_input.vocals_path:
            raise ValueError(f"Job {stage_input.job_id} has no audio source")

    async def execute_stage(self, stage_input: AudioChunkInput) -> AudioChunkOutput:
        """Delegate heavy lifting to Adapter -> Service."""
        from sever.services.audio_chunk_service import AudioChunkService

        await AudioChunkService(self._blackboard).assert_split_safe(stage_input.job_id)
        result = await self._adapter.split_into_chunks(stage_input)
        vocals_paths: list[str] = []
        if stage_input.audio_mode == "original_vocals":
            from sever.services.audio_separation_service import separate_vocals
            for index, source in enumerate(result.chunk_paths):
                source_path = Path(source)
                target_dir = source_path.parent if source_path.parent != Path(stage_input.output_dir) else Path(stage_input.output_dir)
                target = str(target_dir / f"audio_chunk_{index}_original_vocals.wav")
                separated = await separate_vocals(source, target)
                if not separated:
                    raise RuntimeError(f"Original vocals separation failed for chunk {index}; source audio was not substituted")
                vocals_paths.append(separated)
        return AudioChunkOutput(
            job_id=stage_input.job_id,
            num_chunks=result.num_chunks,
            chunk_paths=result.chunk_paths,
            split_points=result.split_points,
            video_chunk_paths=result.video_chunk_paths,
            original_vocals_paths=vocals_paths,
        )

    async def persist_done(self, output: AudioChunkOutput) -> None:
        """Delegate persistence to Service (No vượt quyền)."""
        from sever.services.audio_chunk_service import AudioChunkService
        
        service = AudioChunkService(blackboard=self._blackboard)
        await service.persist_chunks(
            job_id=output.job_id,
            num_chunks=output.num_chunks,
            chunk_paths=output.chunk_paths,
            split_points=output.split_points,
            video_chunk_paths=output.video_chunk_paths,
            original_vocals_paths=output.original_vocals_paths,
            enqueue_stt=True,
        )
        self._stt_committed_for = output.job_id

    def _transient_retry_delay(self, item: dict, error: Exception, attempt: int) -> int:
        return 60 if isinstance(error, NVENCCapacityError) else super()._transient_retry_delay(item, error, attempt)

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        from sever.services.audio_chunk_service import CachedAudioReviewRequired

        if not isinstance(error, CachedAudioReviewRequired):
            await super().handle_controlled_error(item, error)
            return
        # A review hold is not a transient processing failure. Park the owned
        # stage, retain the cache/counters/business status, and never requeue it.
        # Do not recreate a parent deleted after load_input.
        try:
            if await self._blackboard.get_job_fields(item["job_id"]):
                await self._mark_stage_failed(item)
                await self._write_error_fields(item, error)
        finally:
            await self._inflight.release(self.stage, item["item_id"])
        await self._emit_event(event_type="stage_failed", item=item,
                               error_code=type(error).__name__, error_message=str(error))
        await self._metrics.record_stage_error(self.stage, type(error).__name__)
        logger.warning("audio_chunk: preserved cached job %s for review", item["job_id"])

    async def emit_next(self, output: AudioChunkOutput) -> None:
        """Push chunks to queue:stt unless already committed atomically with chunks."""
        if getattr(self, "_stt_committed_for", None) == output.job_id:
            self._stt_committed_for = None
            logger.info("audio_chunk: job_id=%s committed %d chunks with queue:stt", output.job_id, output.num_chunks)
            return
        for i in range(output.num_chunks):
            item = {
                "job_id": output.job_id,
                "chunk_index": i,
                "item_id": f"{output.job_id}:chunk:{i}",
            }
            await self._queue_consumer.enqueue("queue:stt", item)
        logger.info("audio_chunk: job_id=%s pushed %d chunks to queue:stt", output.job_id, output.num_chunks)
