"""TTSWorker — Tạo âm thanh (Text-to-Speech) cho từng segment.

Stage thứ 7 trong pipeline. Phạm vi SEGMENT.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sever.adapters_tts import TTSAdapter
from sever.config.runtime_settings import get_render_profile
from sever.core.stage_worker_base import StageWorkerBase

logger = logging.getLogger(__name__)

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

class TTSWorker(StageWorkerBase):
    def __init__(self, *args, adapter: TTSAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._adapter = adapter or TTSAdapter(redis=kwargs.get("redis"))

    async def _resolve_tts_config(self, job_data: dict[str, Any]) -> dict[str, str]:
        profile_id = job_data.get("profile_id", "0")
        tts_cfg = await self._adapter._get_profile_tts_config(profile_id)
        job_voice_id = (job_data.get("voice_id") or "").strip()
        if job_voice_id and job_voice_id != "auto":
            return {**tts_cfg, "voice_id": job_voice_id}

        render_profile_id = (job_data.get("render_profile_id") or "").strip()
        if render_profile_id:
            render_profile = await get_render_profile(render_profile_id)
            render_tts = render_profile.get("tts", {}) if isinstance(render_profile.get("tts"), dict) else {}
            render_voice_id = (render_tts.get("voice_id") or "").strip()
            if render_voice_id and render_voice_id != "auto":
                return {
                    **tts_cfg,
                    "voice_id": render_voice_id,
                    "engine": render_tts.get("engine") or tts_cfg["engine"],
                }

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
        if not stage_input.text.strip():
            raise ValueError(
                f"Empty translated text for job {stage_input.job_id} "
                f"segment {stage_input.chunk_index}:{stage_input.segment_index}"
            )

    async def execute_stage(self, stage_input: TTSInput) -> TTSOutput:
        success = await self._adapter.generate_audio(
            text=stage_input.text,
            voice_id=stage_input.voice_id,
            engine=stage_input.engine,
            output_path=stage_input.output_path
        )
        
        if not success:
            raise RuntimeError(f"TTS generation failed for segment {stage_input.segment_index}")
            
        return TTSOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            segment_index=stage_input.segment_index,
            audio_path=stage_input.output_path
        )

    async def persist_done(self, output: TTSOutput) -> None:
        await self._blackboard.set_segment_fields(
            output.job_id,
            output.chunk_index,
            output.segment_index,
            {"audio_path": output.audio_path}
        )
        logger.info("tts_worker: segment %d:%d audio generated", 
                    output.chunk_index, output.segment_index)

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: TTSOutput) -> None:
        item = {
            "job_id": output.job_id,
            "chunk_index": output.chunk_index,
            "segment_index": output.segment_index,
            "item_id": f"{output.job_id}:chunk:{output.chunk_index}:segment:{output.segment_index}",
        }
        await self._queue_consumer.enqueue("queue:qc", item)
