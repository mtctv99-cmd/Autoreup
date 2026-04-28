"""PublishWorker — Đưa final video vào hệ thống đăng tải (drop folder)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List

from sever.core.stage_worker_base import StageWorkerBase
from sever.services.publish_service import PublishService
from sever.workers.publish_bridge import get_upload_target

logger = logging.getLogger(__name__)

@dataclass
class PublishInput:
    job_id: str
    video_path: str
    title: str
    target_channels: List[str]
    platform: str
    description: str
    tags: List[str]
    source_url: str
    thumbnail_path: str
    upload_immediately: bool

@dataclass
class PublishOutput:
    job_id: str
    published_dirs: List[str]

class PublishWorker(StageWorkerBase):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = PublishService()

    async def load_input(self, item: dict) -> PublishInput:
        job_id = item["job_id"]
        job_data = await self._blackboard.get_job_fields(job_id)

        video_path = job_data.get("final_video_path", "")
        if not video_path:
            raise ValueError(f"Missing final_video_path for job {job_id}")

        return PublishInput(
            job_id=job_id,
            video_path=video_path,
            title=job_data.get("translated_title") or job_data.get("title", "Untitled"),
            target_channels=self._parse_list(job_data.get("target_channels") or "[]"),
            platform=job_data.get("platform", "youtube"),
            description=job_data.get("description", ""),
            tags=self._parse_list(job_data.get("tags") or "[]"),
            source_url=job_data.get("source_url", ""),
            thumbnail_path=self._thumbnail_path(job_data),
            upload_immediately=self._parse_bool(job_data.get("upload_immediately")),
        )

    async def validate_preconditions(self, stage_input: PublishInput) -> None:
        if not Path(stage_input.video_path).exists():
            raise FileNotFoundError(f"Final video file not found: {stage_input.video_path}")
        if not stage_input.target_channels:
            raise ValueError(f"No target_channels for job {stage_input.job_id}")

    async def execute_stage(self, stage_input: PublishInput) -> PublishOutput:
        published_dirs = []

        for channel_id in stage_input.target_channels:
            target = get_upload_target(channel_id)
            if target is None:
                raise ValueError(f"Upload target not found: {channel_id}")

            platform = str(target.get("platform") or stage_input.platform).lower()
            logger.info("publish_worker: queueing final video for channel %s", channel_id)
            pub_dir = self._service.write_manifest(
                job_id=stage_input.job_id,
                video_path=stage_input.video_path,
                channel_id=channel_id,
                channel_name=str(target.get("channel_name") or channel_id),
                platform=platform,
                profile_path=str(target.get("profile_path") or f"{platform}/{channel_id}"),
                title=stage_input.title,
                description=stage_input.description,
                tags=stage_input.tags,
                source_url=stage_input.source_url,
                thumbnail_path=stage_input.thumbnail_path,
                artifact_kind="final",
                privacy=str(target.get("privacy") or "public"),
                upload_window={} if stage_input.upload_immediately else self._target_mapping(target.get("upload_window")),
                upload_immediately=stage_input.upload_immediately,
                tiktok_mode=str(target.get("tiktok_mode") or ""),
                facebook_mode=str(target.get("facebook_mode") or "placeholder"),
            )
            published_dirs.append(pub_dir)

        return PublishOutput(job_id=stage_input.job_id, published_dirs=published_dirs)

    async def persist_done(self, output: PublishOutput) -> None:
        await self._blackboard.set_job_fields(
            output.job_id,
            {
                "published_dirs": json.dumps(output.published_dirs),
                "queued_for_upload": "true",
            },
        )
        logger.info("publish_worker: job %s queued for %d channels", output.job_id, len(output.published_dirs))

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: PublishOutput) -> None:
        pass

    def _parse_list(self, raw: str) -> list[str]:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return [raw] if raw else []
        if isinstance(value, list):
            return [str(item) for item in value if str(item)]
        return [str(value)] if value else []

    def _target_mapping(self, value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    def _parse_bool(self, raw: str | None) -> bool:
        return str(raw or '').lower() in {'1', 'true', 'yes', 'on'}

    def _thumbnail_path(self, job_data: dict[str, str]) -> str:
        thumbnail_path = job_data.get("thumbnail_path") or job_data.get("cover_path")
        if thumbnail_path:
            return thumbnail_path

        output_dir = job_data.get("output_dir")
        if not output_dir:
            return ""

        for filename in ("cover.jpg", "thumbnail.jpg", "thumb.jpg"):
            candidate = Path(output_dir) / filename
            if candidate.exists():
                return str(candidate)
        return ""
