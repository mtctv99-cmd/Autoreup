"""SegmentRenderWorker — Render từng segment (ghép audio + sub vào clip).

Stage thứ 9 trong pipeline. Phạm vi SEGMENT.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from sever.core.enums import StageState
from sever.core.stage_worker_base import StageWorkerBase
from sever.config.runtime_settings import get_render_profile
from sever.services.render_service import RenderService

logger = logging.getLogger(__name__)

@dataclass
class RenderInput:
    job_id: str
    chunk_index: int
    segment_index: int
    video_path: str
    audio_path: str
    text: str
    output_path: str
    render_config: Dict[str, Any]

@dataclass
class RenderOutput:
    job_id: str
    chunk_index: int
    segment_index: int
    render_path: str

class SegmentRenderWorker(StageWorkerBase):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = RenderService()

    async def load_input(self, item: dict) -> RenderInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        segment_index = int(item["segment_index"])
        
        # Load data from Blackboard
        job_data = await self._blackboard.get_job_fields(job_id)
        seg_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        
        video_path = seg_data.get("video_clip_path", "")
        audio_path = seg_data.get("audio_path", "")
        text = seg_data.get("translated") or seg_data.get("text", "")
        
        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")

        render_profile_id = job_data.get("render_profile_id") or "0"
        render_config = await get_render_profile(str(render_profile_id))

        render_dir = Path(output_dir) / "rendered_segments" / f"chunk_{chunk_index}"
        render_dir.mkdir(parents=True, exist_ok=True)
        output_path = str(render_dir / f"seg_{segment_index}.mp4")

        return RenderInput(
            job_id=job_id,
            chunk_index=chunk_index,
            segment_index=segment_index,
            video_path=video_path,
            audio_path=audio_path,
            text=text,
            output_path=output_path,
            render_config=render_config,
        )

    async def validate_preconditions(self, stage_input: RenderInput) -> None:
        if not stage_input.video_path:
            raise ValueError(f"Missing video_clip_path for segment {stage_input.segment_index}")
        if not stage_input.audio_path:
            raise ValueError(f"Missing audio_path for segment {stage_input.segment_index}")
        if not Path(stage_input.video_path).exists():
            raise FileNotFoundError(f"Video clip file not found: {stage_input.video_path}")
        if not Path(stage_input.audio_path).exists():
            raise FileNotFoundError(f"Audio file not found: {stage_input.audio_path}")

    async def execute_stage(self, stage_input: RenderInput) -> RenderOutput:
        success = await self._service.render_segment(
            video_path=stage_input.video_path,
            audio_path=stage_input.audio_path,
            subtitle_text=stage_input.text,
            output_path=stage_input.output_path,
            render_config=stage_input.render_config
        )
        
        if not success:
            raise RuntimeError(f"Render failed for segment {stage_input.segment_index}")
            
        return RenderOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            segment_index=stage_input.segment_index,
            render_path=stage_input.output_path
        )

    async def persist_done(self, output: RenderOutput) -> None:
        await self._blackboard.set_segment_fields(
            output.job_id,
            output.chunk_index,
            output.segment_index,
            {"render_path": output.render_path}
        )
        logger.info("segment_render_worker: segment %d:%d rendered", 
                    output.chunk_index, output.segment_index)

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: RenderOutput) -> None:
        import json

        job_data = await self._blackboard.get_job_fields(output.job_id)
        total_chunks = int(job_data.get("total_chunks") or job_data.get("num_chunks") or 0)
        if total_chunks == 0:
            raise ValueError(f"Missing total_chunks for job {output.job_id}")

        done_count = 0
        total_segments = 0
        first_missing: str | None = None
        for chunk_index in range(total_chunks):
            chunk_data = await self._blackboard.get_chunk_fields(output.job_id, chunk_index)
            chunk_segments = int(chunk_data.get("total_segments", 0))
            if chunk_segments == 0:
                chunk_segments = len(json.loads(chunk_data.get("segments") or "[]"))
            total_segments += chunk_segments
            for segment_index in range(chunk_segments):
                state = await self._blackboard.get_stage_state(
                    output.job_id, "segment_render", chunk_index=chunk_index, segment_index=segment_index
                )
                if state == StageState.DONE:
                    done_count += 1
                elif first_missing is None:
                    first_missing = f"chunk:{chunk_index}:segment:{segment_index}"

        ready_for_merge = total_segments > 0 and done_count == total_segments
        await self._blackboard.set_job_fields(
            output.job_id,
            {
                "render_total_segments": str(total_segments),
                "render_done_segments": str(done_count),
                "render_missing_count": str(max(total_segments - done_count, 0)),
                "render_progress": f"{(done_count / total_segments * 100) if total_segments else 0:.2f}",
                "render_ready_for_merge": str(ready_for_merge).lower(),
                "render_first_missing": first_missing or "",
            },
        )

        if ready_for_merge:
            logger.info("segment_render_worker: all %d job segments done. Emitting final merge.", total_segments)
            await self._queue_consumer.enqueue(
                "queue:merge",
                {"job_id": output.job_id, "item_id": output.job_id},
            )
        else:
            logger.info("segment_render_worker: job %s render progress: %d/%d", output.job_id, done_count, total_segments)
