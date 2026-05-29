from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sever.core.stage_worker_base import StageWorkerBase
from sever.services.watermark_vision_service import detect_video_blur_regions

logger = logging.getLogger(__name__)


class WatermarkRegionDetector(Protocol):
    async def detect_regions(self, *, video_path: str, job_data: dict[str, str]) -> list[dict[str, Any]]:
        ...


class StaticWatermarkRegionDetector:
    """Fallback detector: use regions already persisted on the job.

    The AI-backed detector can replace this through dependency injection without
    changing the stage contract. This worker must only produce coordinates; the
    overlay stage owns applying the blur boxes.
    """

    async def detect_regions(self, *, video_path: str, job_data: dict[str, str]) -> list[dict[str, Any]]:
        raw = job_data.get("blur_regions") or job_data.get("watermark_blur_regions") or "[]"
        try:
            regions = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return []
        return regions if isinstance(regions, list) else []


class SharedTierWatermarkRegionDetector:
    async def detect_regions(self, *, video_path: str, job_data: dict[str, str]) -> list[dict[str, Any]]:
        regions = await detect_video_blur_regions(video_path, job_data)
        if regions:
            return regions
        return await StaticWatermarkRegionDetector().detect_regions(video_path=video_path, job_data=job_data)


@dataclass
class WatermarkInput:
    job_id: str
    source_video: str
    job_data: dict[str, str]


@dataclass
class WatermarkOutput:
    job_id: str
    blur_regions: list[dict[str, Any]]


class WatermarkWorker(StageWorkerBase):
    """Detect logo/old-subtitle regions for overlay-time blur.

    Runs after *download* and before *audio_chunk*. It does not modify video
    files; it only stores blur coordinates for OverlayChunkWorker.
    """

    def __init__(self, *args, detector: WatermarkRegionDetector | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._detector = detector or SharedTierWatermarkRegionDetector()

    async def load_input(self, item: dict) -> WatermarkInput:
        job_id = item["job_id"]
        job_data = await self._blackboard.get_job_fields(job_id)

        source_video = job_data.get("video_path", "")
        if not source_video or not Path(source_video).exists():
            raise FileNotFoundError(f"Source video not found for job {job_id}: {source_video}")

        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")

        return WatermarkInput(
            job_id=job_id,
            source_video=source_video,
            job_data=job_data,
        )

    async def validate_preconditions(self, stage_input: WatermarkInput) -> None:
        if not stage_input.source_video:
            raise ValueError(f"No source video for job {stage_input.job_id}")

    async def execute_stage(self, stage_input: WatermarkInput) -> WatermarkOutput:
        regions = await self._detector.detect_regions(
            video_path=stage_input.source_video,
            job_data=stage_input.job_data,
        )
        return WatermarkOutput(
            job_id=stage_input.job_id,
            blur_regions=self._normalize_regions(regions),
        )

    def _normalize_regions(self, regions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for region in regions:
            if not isinstance(region, dict):
                continue
            try:
                x = max(0, int(region.get("x", 0)))
                y = max(0, int(region.get("y", 0)))
                w = int(region.get("w", region.get("width", 0)))
                h = int(region.get("h", region.get("height", 0)))
                sigma = max(0, int(region.get("sigma", 10)))
            except (TypeError, ValueError):
                continue
            if w < 2 or h < 2:
                continue
            clean = {"x": x, "y": y, "w": w, "h": h, "sigma": sigma}
            if region.get("label"):
                clean["label"] = str(region["label"])
            normalized.append(clean)
        return normalized

    async def persist_done(self, output: WatermarkOutput) -> None:
        await self._blackboard.set_job_fields(
            output.job_id,
            {"watermark_blur_regions": json.dumps(output.blur_regions, ensure_ascii=False)},
        )

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: WatermarkOutput) -> None:
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:audio_chunk", item)
        logger.info("watermark: job_id=%s pushed to queue:audio_chunk", output.job_id)
