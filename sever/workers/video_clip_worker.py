"""VideoClipWorker — Chia nhỏ video gốc thành các clips theo từng segment.

Stage thứ 8 (song song với TTS/QC) trong pipeline. Phạm vi CHUNK.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

from sever.core.enums import StageState
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.video_clip_service import VideoClipService

logger = logging.getLogger(__name__)

@dataclass
class VideoClipInput:
    job_id: str
    chunk_index: int
    video_path: str
    segments: List[Dict[str, Any]]
    output_dir: str

@dataclass
class VideoClipOutput:
    job_id: str
    chunk_index: int
    clip_results: List[Dict[str, Any]] # List of {index: i, path: str}

class VideoClipWorker(StageWorkerBase):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = VideoClipService()

    async def load_input(self, item: dict) -> VideoClipInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        
        # 1. Load job and chunk data
        job_data = await self._blackboard.get_job_fields(job_id)
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
        
        video_path = job_data.get("video_path")
        output_dir = job_data.get("output_dir")
        
        segments_json = chunk_data.get("segments") or "[]"
        segments = json.loads(segments_json)
        
        if not video_path:
            raise ValueError(f"Missing video_path for job {job_id}")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")

        return VideoClipInput(
            job_id=job_id,
            chunk_index=chunk_index,
            video_path=video_path,
            segments=segments,
            output_dir=output_dir
        )

    async def validate_preconditions(self, stage_input: VideoClipInput) -> None:
        if not Path(stage_input.video_path).exists():
            raise FileNotFoundError(f"Video file not found: {stage_input.video_path}")
        if not stage_input.segments:
            logger.warning("video_clip_worker: no segments for chunk %d", stage_input.chunk_index)

    async def execute_stage(self, stage_input: VideoClipInput) -> VideoClipOutput:
        # Create output directory for clips
        clips_dir = Path(stage_input.output_dir) / "video_clips" / f"chunk_{stage_input.chunk_index}"
        clips_dir.mkdir(parents=True, exist_ok=True)
        
        # Determine target dimensions (portrait vs landscape)
        # For simplicity, we assume landscape 480p as per legacy
        target_w, target_h = 854, 480
        w, h = await self._service.get_video_dimensions(stage_input.video_path)
        if w < h: # Portrait detection
            target_w, target_h = 480, 854
            
        clip_results = []
        
        # Sequentially process clips in the chunk (efficient for ffmpeg)
        for i, seg in enumerate(stage_input.segments):
            start = float(seg.get("start", 0))
            end = float(seg.get("end", start + 1))
            duration = end - start
            
            output_path = clips_dir / f"seg_{i}.mp4"
            
            logger.info("video_clip_worker: splitting seg %d [%.2f -> %.2f]", i, start, end)
            
            success = await self._service.split_clip(
                stage_input.video_path, start, duration, str(output_path),
                target_w=target_w, target_h=target_h
            )
            
            if not success:
                raise RuntimeError(f"failed to split segment {i}")
            clip_results.append({"index": i, "path": str(output_path)})

        return VideoClipOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            clip_results=clip_results
        )

    async def persist_done(self, output: VideoClipOutput) -> None:
        # Update each segment's video status in Blackboard
        for res in output.clip_results:
            idx = res["index"]
            path = res["path"]
            
            await self._blackboard.set_segment_fields(
                output.job_id,
                output.chunk_index,
                idx,
                {
                    "video_clip_path": path,
                    "video_clip_state": StageState.DONE.value
                }
            )
            
        logger.info("video_clip_worker: chunk %d processed %d clips", 
                    output.chunk_index, len(output.clip_results))

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: VideoClipOutput) -> None:
        # --- BARRIER CHECK for each segment ---
        for res in output.clip_results:
            idx = res["index"]
            
            qc_state = await self._blackboard.get_stage_state(
                output.job_id, "qc", chunk_index=output.chunk_index, segment_index=idx
            )
            
            if qc_state == StageState.DONE:
                logger.info("video_clip_worker: seg %d barrier passed (VideoClip + QC DONE). Emitting segment_render.", idx)
                item = {
                    "job_id": output.job_id,
                    "chunk_index": output.chunk_index,
                    "segment_index": idx,
                    "item_id": f"{output.job_id}:chunk:{output.chunk_index}:segment:{idx}",
                }
                await self._queue_consumer.enqueue("queue:segment_render", item)
            else:
                logger.info("video_clip_worker: seg %d barrier waiting. QC state is %s", idx, qc_state)
