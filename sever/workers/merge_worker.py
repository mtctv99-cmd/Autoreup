"""MergeWorker — Ghép tất cả segment đã render thành final video."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List

from sever.core.ffmpeg import FFmpegRunner
from sever.core.stage_worker_base import StageWorkerBase

logger = logging.getLogger(__name__)

@dataclass
class MergeInput:
    job_id: str
    segment_paths: List[str]
    output_path: str

@dataclass
class MergeOutput:
    job_id: str
    final_video_path: str

class MergeWorker(StageWorkerBase):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._ffmpeg = FFmpegRunner()

    async def load_input(self, item: dict) -> MergeInput:
        job_id = item["job_id"]
        job_data = await self._blackboard.get_job_fields(job_id)
        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")

        total_chunks = self._total_chunks(job_data)
        segment_paths: list[str] = []
        for chunk_index in range(total_chunks):
            segment_paths.extend(await self._chunk_segment_paths(job_id, chunk_index))

        output_path = str(Path(output_dir) / "final.mp4")
        return MergeInput(job_id=job_id, segment_paths=segment_paths, output_path=output_path)

    async def validate_preconditions(self, stage_input: MergeInput) -> None:
        if not stage_input.segment_paths:
            raise ValueError(f"No rendered segments to merge for job {stage_input.job_id}")

    async def execute_stage(self, stage_input: MergeInput) -> MergeOutput:
        logger.info("merge_worker: merging %d rendered segments for job %s", len(stage_input.segment_paths), stage_input.job_id)
        success = await self._ffmpeg.concat_videos(stage_input.segment_paths, stage_input.output_path)
        if not success:
            raise RuntimeError(f"Merge failed for job {stage_input.job_id}")
        return MergeOutput(job_id=stage_input.job_id, final_video_path=stage_input.output_path)

    async def persist_done(self, output: MergeOutput) -> None:
        await self._blackboard.set_job_fields(output.job_id, {"final_video_path": output.final_video_path})
        logger.info("merge_worker: job %s merged successfully", output.job_id)

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: MergeOutput) -> None:
        await self._queue_consumer.enqueue(
            "queue:publish",
            {"job_id": output.job_id, "item_id": output.job_id},
        )

    def _total_chunks(self, job_data: dict[str, str]) -> int:
        for field in ("total_chunks", "num_chunks"):
            value = job_data.get(field)
            if value:
                return int(value)
        raise ValueError("Missing total_chunks for merge job")

    async def _chunk_segment_paths(self, job_id: str, chunk_index: int) -> list[str]:
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
        total_segments = int(chunk_data.get("total_segments", 0))
        if total_segments == 0:
            total_segments = len(json.loads(chunk_data.get("segments") or "[]"))

        paths: list[str] = []
        for segment_index in range(total_segments):
            segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
            path = segment_data.get("render_path")
            if not path or not Path(path).exists():
                raise ValueError(
                    f"Segment {chunk_index}:{segment_index} render_path missing or invalid: {path}"
                )
            paths.append(path)
        return paths
