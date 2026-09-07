from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sever.core.stage_worker_base import StageWorkerBase
from sever.config.runtime_settings import get_render_config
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
        remove_sub, remove_watermark = await self._get_removal_flags(stage_input.job_data)
        if not remove_sub and not remove_watermark:
            logger.info(
                "watermark: job_id=%s has remove_sub=false and remove_watermark=false — skipping detection",
                stage_input.job_id,
            )
            return WatermarkOutput(job_id=stage_input.job_id, blur_regions=[])

        regions = await self._detector.detect_regions(
            video_path=stage_input.source_video,
            job_data=stage_input.job_data,
        )
        normalized = self._normalize_regions(regions)
        filtered: list[dict[str, Any]] = []
        for r in normalized:
            label = str(r.get("label", "")).lower()
            is_logo = label in ("logo", "ad_text", "watermark_logo")
            is_sub = label == "subtitle" or not label
            if is_sub and not remove_sub:
                continue
            if is_logo and not remove_watermark:
                continue
            filtered.append(r)

        return WatermarkOutput(
            job_id=stage_input.job_id,
            blur_regions=filtered,
        )

    @classmethod
    async def _remove_sub_enabled(cls, job_data: dict[str, str]) -> bool:
        sub, _ = await cls._get_removal_flags(job_data)
        return sub

    @staticmethod
    async def _get_removal_flags(job_data: dict[str, str]) -> tuple[bool, bool]:
        remove_sub: bool | None = None
        remove_watermark: bool | None = None

        # 1. Try target_channels first
        raw_targets = job_data.get("target_channels", "")
        if raw_targets:
            try:
                targets = json.loads(raw_targets) if isinstance(raw_targets, str) else raw_targets
                if isinstance(targets, list):
                    from sever.workers.publish_bridge import get_upload_target
                    for cid in targets:
                        target = await get_upload_target(cid)
                        if target:
                            if remove_sub is None and target.get("remove_sub") is not None:
                                remove_sub = bool(target["remove_sub"])
                            if remove_watermark is None and target.get("remove_watermark") is not None:
                                remove_watermark = bool(target["remove_watermark"])
            except Exception:
                pass

        # 2. Fallback to render profile
        profile_id = str(job_data.get("render_profile_id") or "0")
        try:
            profile = await get_render_config(profile_id)
        except Exception:
            logger.debug("watermark: failed to load render profile %s", profile_id, exc_info=True)
            profile = {}

        if remove_sub is None:
            remove_sub = bool(profile.get("remove_sub", True))
        if remove_watermark is None:
            if "remove_watermark" in profile:
                remove_watermark = bool(profile["remove_watermark"])
            else:
                remove_watermark = bool(profile.get("remove_sub", True))

        return remove_sub, remove_watermark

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
            # Telea is the only removal path (delogo is unused). Tag every
            # region explicitly so downstream tooling sees one consistent
            # type; overlay_render_service routes all regions to Telea.
            clean["inpaint_type"] = str(region.get("inpaint_type") or "telea")
            for key in ("start_s", "end_s"):
                value = region.get(key)
                if value is not None:
                    try:
                        clean[key] = float(value)
                    except (TypeError, ValueError):
                        pass
            polygons = region.get("polygons")
            if isinstance(polygons, list) and polygons:
                clean["polygons"] = polygons
            if region.get("segment_index") is not None:
                try:
                    clean["segment_index"] = int(region["segment_index"])
                except (TypeError, ValueError):
                    pass
            normalized.append(clean)
        return normalized

    async def persist_done(self, output: WatermarkOutput) -> None:
        await self._blackboard.set_job_fields(
            output.job_id,
            {"watermark_blur_regions": json.dumps(output.blur_regions, ensure_ascii=False)},
        )

    async def emit_next(self, output: WatermarkOutput) -> None:
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:audio_chunk", item)
        logger.info("watermark: job_id=%s pushed to queue:audio_chunk", output.job_id)
