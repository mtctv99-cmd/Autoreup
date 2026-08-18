from __future__ import annotations

import json
import asyncio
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
from sever.services.watermark_vision_service import WatermarkVisionService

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
    language: str = "vi"


@dataclass
class OverlayChunkOutput:
    job_id: str
    chunk_index: int
    output_path: str
    duration_ms: float
    language: str = "vi"


class OverlayChunkWorker(StageWorkerBase):
    def __init__(self, *args, service: OverlayRenderService | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = service or OverlayRenderService()

    async def load_input(self, item: dict) -> OverlayChunkInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        language = item.get("language", "vi")
        audio_path_field = f"audio_path:{language}" if language != "vi" else "audio_path"
        duration_field = f"tts_duration_ms:{language}" if language != "vi" else "tts_duration_ms"
        translated_field = f"translated_{language}" if language != "vi" else "translated"

        job_data = await self._blackboard.get_job_fields(job_id)
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)

        video_chunk_path = chunk_data.get("video_chunk_path", "")
        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            logger.warning("overlay_chunk: missing output_dir for job %s, using /tmp fallback", job_id)
            output_dir = str(Path("/tmp/sever_overlay") / job_id)
            Path(output_dir).mkdir(parents=True, exist_ok=True)

        if not video_chunk_path or not Path(video_chunk_path).exists():
            source_video = job_data.get("video_path", "")
            if source_video and Path(source_video).exists():
                start_sec = float(chunk_data.get("chunk_start_ms") or (float(chunk_data.get("start_time", 0.0)) * 1000.0)) / 1000.0
                dur_sec = float(chunk_data.get("chunk_duration_ms") or (float(chunk_data.get("duration", 0.0)) * 1000.0)) / 1000.0
                target_chunk_file = video_chunk_path or str(Path(output_dir or "/tmp") / f"video_chunk_{chunk_index}.mp4")
                logger.warning(
                    "overlay_chunk: video_chunk_path %s missing — recreating from source_video %s (start=%.2f, dur=%.2f)",
                    target_chunk_file, source_video, start_sec, dur_sec
                )
                from sever.config.static import resolve_ffmpeg_path
                ffmpeg_bin = resolve_ffmpeg_path()
                Path(target_chunk_file).parent.mkdir(parents=True, exist_ok=True)
                cmd = [
                    ffmpeg_bin, "-y", "-ss", str(start_sec), "-i", source_video,
                    "-t", str(dur_sec), "-c", "copy", target_chunk_file
                ]
                proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                await asyncio.wait_for(proc.communicate(), timeout=120)
                video_chunk_path = target_chunk_file

        if not video_chunk_path or not Path(video_chunk_path).exists():
            raise FileNotFoundError(f"Missing video_chunk_path for job {job_id} chunk {chunk_index}: {video_chunk_path}")

        chunk_start_ms = float(chunk_data.get("chunk_start_ms") or float(chunk_data.get("start_time", 0.0)) * 1000.0)
        chunk_duration_ms = float(chunk_data.get("chunk_duration_ms") or float(chunk_data.get("duration", 0.0)) * 1000.0)
        total_segments = int(chunk_data.get("total_segments", 0))
        if total_segments == 0:
            total_segments = len(json.loads(chunk_data.get("segments") or "[]"))

        segments: list[dict[str, Any]] = []
        for segment_index in range(total_segments):
            segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
            tts_path = segment_data.get(audio_path_field, "")
            tts_duration_ms = float(segment_data.get(duration_field, 0.0))
            if tts_path and not Path(tts_path).exists():
                tts_path = ""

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

            if not tts_path or tts_duration_ms <= 0:
                logger.debug(
                    "overlay_chunk: skipping segment %d chunk %d (no TTS audio for lang=%s)",
                    segment_index, chunk_index, language,
                )
                continue

            segments.append(
                {
                    "abs_start_ms": abs_start_ms,
                    "abs_end_ms": abs_end_ms,
                    "tts_path": tts_path,
                    "tts_duration_ms": tts_duration_ms,
                    "translated_text": segment_data.get(translated_field) or segment_data.get("translated") or segment_data.get("text", ""),
                    "chunk_index": chunk_index,
                    "segment_index": segment_index,
                }
            )

        render_profile_id = job_data.get("render_profile_id") or "0"
        render_config = await get_render_profile(str(render_profile_id))
        render_config = self._merge_detected_blur_regions(render_config, job_data)
        output_path = str(Path(output_dir) / "overlay_chunks" / f"chunk_{chunk_index:04d}_{language}.mp4")

        return OverlayChunkInput(
            job_id=job_id,
            chunk_index=chunk_index,
            source_video=video_chunk_path,
            segments=sorted(segments, key=lambda seg: seg["abs_start_ms"]),
            output_path=output_path,
            render_config=render_config,
            duration_ms=chunk_duration_ms,
            language=language,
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
                language=stage_input.language,
            )

        # Dynamic per-segment subtitle envelope OCR (0%, 30%, 75% frame sampling)
        render_config = dict(stage_input.render_config)
        remove_sub = bool(render_config.get("remove_sub", True))
        if remove_sub and stage_input.segments:
            try:
                detector = WatermarkVisionService()
                seg_sub_regions = await detector.detect_segment_subtitles(
                    video_path=source_video,
                    segments=stage_input.segments,
                )
                if seg_sub_regions:
                    # Keep static non-subtitle blur regions (e.g. logos) and add dynamic subtitle regions
                    static_regions = [
                        r for r in render_config.get("blur_regions", [])
                        if r.get("label") != "subtitle"
                    ]
                    render_config["blur_regions"] = [*static_regions, *seg_sub_regions]
                    first_sub = seg_sub_regions[0]
                    render_config["_subtitle_auto_box"] = {
                        "x": int(first_sub.get("x", 0)),
                        "y": int(first_sub.get("y", 0)),
                        "w": int(first_sub.get("w", 0)),
                        "h": int(first_sub.get("h", 0)),
                    }
            except Exception as exc:  # noqa: BLE001
                logger.warning("overlay_chunk: segment subtitle detection failed, using fallback: %s", exc)

        try:
            success = await self._service._render_single_pass(
                source_video,
                stage_input.segments,
                temp_output_path,
                render_config,
                stage_input.duration_ms,
            )
            if not success:
                raise RuntimeError(f"Overlay chunk render failed for job {stage_input.job_id} chunk {stage_input.chunk_index}")
            os.replace(temp_output_path, stage_input.output_path)
        finally:
            Path(temp_output_path).unlink(missing_ok=True)
        return OverlayChunkOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            output_path=stage_input.output_path,
            duration_ms=stage_input.duration_ms,
            language=stage_input.language,
        )

    async def persist_done(self, output: OverlayChunkOutput) -> None:
        lang = output.language
        path_field = f"overlay_chunk_path:{lang}" if lang != "vi" else "overlay_chunk_path"
        duration_field = f"overlay_chunk_duration_ms:{lang}" if lang != "vi" else "overlay_chunk_duration_ms"

        await self._blackboard.set_chunk_fields(
            output.job_id,
            output.chunk_index,
            {
                path_field: output.output_path,
                duration_field: f"{output.duration_ms:.1f}",
            },
        )

    async def emit_next(self, output: OverlayChunkOutput) -> None:
        lang = output.language
        readiness = await check_stage_readiness(self._blackboard, output.job_id, f"final_concat:{lang}" if lang != "vi" else "final_concat")
        if not readiness.ready:
            logger.info("overlay_chunk: final_concat barrier waiting for lang=%s: %s", lang, readiness.reason)
            return
        await self._queue_consumer.enqueue(
            "queue:final_concat",
            {"job_id": output.job_id, "item_id": f"{output.job_id}:{lang}", "language": lang},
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
            config["_subtitle_auto_box"] = {
                "x": int(bottom.get("x", 0)),
                "y": int(bottom.get("y", 0)),
                "w": int(bottom.get("w", bottom.get("width", 0))),
                "h": int(bottom.get("h", 0)),
            }
        return config

    def _parse_blur_regions(self, raw: str) -> list[dict[str, Any]]:
        try:
            regions = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return []
        return regions if isinstance(regions, list) else []
