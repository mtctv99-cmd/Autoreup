from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sever.config.runtime_settings import get_render_profile
from sever.core.stage_readiness import check_stage_readiness
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.overlay_render_service import OverlayRenderService

logger = logging.getLogger(__name__)


@dataclass
class OverlayChunkInput:
    job_id: str
    chunk_index: int
    source_video: str
    segments: list[dict[str, Any]]
    output_path: str
    render_config: dict[str, Any]
    duration_ms: float


@dataclass
class OverlayChunkOutput:
    job_id: str
    chunk_index: int
    output_path: str
    duration_ms: float


class OverlayChunkWorker(StageWorkerBase):
    def __init__(self, *args, service: OverlayRenderService | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = service or OverlayRenderService()

    async def load_input(self, item: dict) -> OverlayChunkInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        job_data = await self._blackboard.get_job_fields(job_id)
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)

        video_chunk_path = chunk_data.get("video_chunk_path", "")
        if not video_chunk_path or not Path(video_chunk_path).exists():
            raise FileNotFoundError(f"Missing video_chunk_path for job {job_id} chunk {chunk_index}: {video_chunk_path}")

        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")

        chunk_start_ms = float(chunk_data.get("chunk_start_ms") or float(chunk_data.get("start_time", 0.0)) * 1000.0)
        chunk_duration_ms = float(chunk_data.get("chunk_duration_ms") or float(chunk_data.get("duration", 0.0)) * 1000.0)
        total_segments = int(chunk_data.get("total_segments", 0))
        if total_segments == 0:
            total_segments = len(json.loads(chunk_data.get("segments") or "[]"))

        segments: list[dict[str, Any]] = []
        for segment_index in range(total_segments):
            segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
            tts_path = segment_data.get("audio_path", "")
            tts_duration_ms = float(segment_data.get("tts_duration_ms", 0.0))
            if not tts_path or not Path(tts_path).exists() or tts_duration_ms <= 0:
                raise FileNotFoundError(
                    f"Missing TTS for job {job_id} chunk {chunk_index} segment {segment_index}: {tts_path}"
                )

            if "start_ms" in segment_data:
                start_ms = float(segment_data["start_ms"])
                end_ms = float(segment_data["end_ms"])
                abs_start_ms = max(0.0, start_ms - chunk_start_ms)
                abs_end_ms = max(0.0, end_ms - chunk_start_ms)
            else:
                start_ms = float(segment_data.get("start", 0.0)) * 1000.0
                end_ms = float(segment_data.get("end", 0.0)) * 1000.0
                abs_start_ms = max(0.0, start_ms)
                abs_end_ms = max(0.0, end_ms)

            segments.append(
                {
                    "abs_start_ms": abs_start_ms,
                    "abs_end_ms": abs_end_ms,
                    "tts_path": tts_path,
                    "tts_duration_ms": tts_duration_ms,
                    "translated_text": segment_data.get("translated") or segment_data.get("text", ""),
                    "chunk_index": chunk_index,
                    "segment_index": segment_index,
                }
            )

        render_profile_id = job_data.get("render_profile_id") or "0"
        render_config = await get_render_profile(str(render_profile_id))
        render_config = self._merge_detected_blur_regions(render_config, job_data)
        output_path = str(Path(output_dir) / "overlay_chunks" / f"chunk_{chunk_index:04d}.mp4")

        return OverlayChunkInput(
            job_id=job_id,
            chunk_index=chunk_index,
            source_video=video_chunk_path,
            segments=sorted(segments, key=lambda seg: seg["abs_start_ms"]),
            output_path=output_path,
            render_config=render_config,
            duration_ms=chunk_duration_ms,
        )

    async def validate_preconditions(self, stage_input: OverlayChunkInput) -> None:
        if not stage_input.segments:
            logger.info(
                "overlay_chunk: no TTS segments for job %s chunk %d; copying source chunk",
                stage_input.job_id,
                stage_input.chunk_index,
            )

    async def execute_stage(self, stage_input: OverlayChunkInput) -> OverlayChunkOutput:
        Path(stage_input.output_path).parent.mkdir(parents=True, exist_ok=True)
        source_video = stage_input.source_video
        output_path = Path(stage_input.output_path)
        temp_output_path = str(output_path.with_name(f".{output_path.stem}.{uuid.uuid4().hex}.tmp{output_path.suffix}"))
        if not stage_input.segments:
            shutil.copy2(source_video, temp_output_path)
            os.replace(temp_output_path, stage_input.output_path)
            return OverlayChunkOutput(
                job_id=stage_input.job_id,
                chunk_index=stage_input.chunk_index,
                output_path=stage_input.output_path,
                duration_ms=stage_input.duration_ms,
            )
        success = await self._service._render_single_pass(
            source_video,
            stage_input.segments,
            temp_output_path,
            stage_input.render_config,
            stage_input.duration_ms,
        )
        if not success:
            if Path(temp_output_path).exists():
                Path(temp_output_path).unlink()
            raise RuntimeError(f"Overlay chunk render failed for job {stage_input.job_id} chunk {stage_input.chunk_index}")
        os.replace(temp_output_path, stage_input.output_path)
        return OverlayChunkOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            output_path=stage_input.output_path,
            duration_ms=stage_input.duration_ms,
        )

    async def persist_done(self, output: OverlayChunkOutput) -> None:
        await self._blackboard.set_chunk_fields(
            output.job_id,
            output.chunk_index,
            {
                "overlay_chunk_path": output.output_path,
                "overlay_chunk_duration_ms": f"{output.duration_ms:.1f}",
            },
        )

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: OverlayChunkOutput) -> None:
        readiness = await check_stage_readiness(self._blackboard, output.job_id, "final_concat")
        if not readiness.ready:
            logger.info("overlay_chunk: final_concat barrier waiting: %s", readiness.reason)
            return
        await self._queue_consumer.enqueue(
            "queue:final_concat",
            {"job_id": output.job_id, "item_id": output.job_id},
        )

    def _merge_detected_blur_regions(self, render_config: dict[str, Any], job_data: dict[str, str]) -> dict[str, Any]:
        config = dict(render_config)
        profile_regions = config.get("blur_regions", [])
        if not isinstance(profile_regions, list):
            profile_regions = []
        detected_regions = self._parse_blur_regions(job_data.get("watermark_blur_regions") or "[]")
        config["blur_regions"] = [*profile_regions, *detected_regions]
        if detected_regions:
            bottom = max(detected_regions, key=lambda r: int(r.get("y", 0)) + int(r.get("h", 0)))
            config["_subtitle_auto_box"] = {"y": int(bottom.get("y", 0)), "h": int(bottom.get("h", 0))}
        return config

    def _parse_blur_regions(self, raw: str) -> list[dict[str, Any]]:
        try:
            regions = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return []
        return regions if isinstance(regions, list) else []
