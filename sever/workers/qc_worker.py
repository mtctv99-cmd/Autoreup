"""QCWorker — Kiểm tra chất lượng và xử lý hậu kỳ âm thanh TTS.

Stage thứ 8 trong pipeline. Phạm vi SEGMENT.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from sever.core.enums import StageState
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.qc_service import QCService

logger = logging.getLogger(__name__)

@dataclass
class QCInput:
    job_id: str
    chunk_index: int
    segment_index: int
    audio_path: str
    text: str

@dataclass
class QCOutput:
    job_id: str
    chunk_index: int
    segment_index: int
    final_audio_path: str
    qc_mode: str = "fast_check"
    trimmed: bool = False

class QCWorker(StageWorkerBase):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = QCService()

    async def load_input(self, item: dict) -> QCInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        segment_index = int(item["segment_index"])
        
        segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        audio_path = segment_data.get("audio_path", "")
        text = segment_data.get("translated") or segment_data.get("text", "")
        
        return QCInput(
            job_id=job_id,
            chunk_index=chunk_index,
            segment_index=segment_index,
            audio_path=audio_path,
            text=text
        )

    async def validate_preconditions(self, stage_input: QCInput) -> None:
        if not stage_input.audio_path:
            raise ValueError(f"Missing audio_path for segment {stage_input.segment_index}")

    async def execute_stage(self, stage_input: QCInput) -> QCOutput:
        valid, reason = await self._service.validate_audio(stage_input.audio_path)
        if not valid:
            raise RuntimeError(f"Audio validation failed: {reason}")

        qc_mode = "fast_check"
        trimmed = False
        start_sil, end_sil = await self._service.detect_silence(stage_input.audio_path)
        if start_sil + end_sil > 0.15:
            logger.info("qc_worker: trimming silence (start=%.2f, end=%.2f) for %s",
                        start_sil, end_sil, stage_input.audio_path)

            trimmed_path = stage_input.audio_path.replace(".mp3", "_trimmed.mp3")
            success = await self._service.trim_silence(stage_input.audio_path, trimmed_path, start_sil, end_sil)

            if success:
                if Path(trimmed_path).exists():
                    shutil.move(trimmed_path, stage_input.audio_path)
                qc_mode = "trim_silence"
                trimmed = True
                logger.info("qc_worker: silence trimmed successfully")

        return QCOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            segment_index=stage_input.segment_index,
            final_audio_path=stage_input.audio_path,
            qc_mode=qc_mode,
            trimmed=trimmed,
        )

    async def persist_done(self, output: QCOutput) -> None:
        await self._blackboard.set_segment_fields(
            output.job_id,
            output.chunk_index,
            output.segment_index,
            {
                "audio_path": output.final_audio_path,
                "qc_mode": output.qc_mode,
                "qc_trimmed": str(output.trimmed).lower(),
            },
        )
        logger.info("qc_worker: segment %d:%d quality check DONE",
                    output.chunk_index, output.segment_index)

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: QCOutput) -> None:
        segment_data = await self._blackboard.get_segment_fields(
            output.job_id, output.chunk_index, output.segment_index
        )
        video_state = segment_data.get("video_clip_state")

        if video_state == StageState.DONE.value:
            logger.info("qc_worker: barrier passed (QC + VideoClip DONE). Emitting segment_render.")
            item = {
                "job_id": output.job_id,
                "chunk_index": output.chunk_index,
                "segment_index": output.segment_index,
                "item_id": f"{output.job_id}:chunk:{output.chunk_index}:segment:{output.segment_index}",
            }
            await self._queue_consumer.enqueue("queue:segment_render", item)
        else:
            logger.info("qc_worker: barrier waiting. VideoClip state is %s", video_state)
