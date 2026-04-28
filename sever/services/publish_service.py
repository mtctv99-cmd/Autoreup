from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

class PublishService:
    """Service for publishing rendered videos to the drop folder system."""

    def __init__(self, upload_queue_base: str = "data/upload_queue"):
        self.base_dir = Path(upload_queue_base)

    def write_manifest(
        self,
        job_id: str,
        video_path: str,
        channel_id: str,
        platform: str,
        title: str,
        description: str = "",
        tags: List[str] = None,
        scheduled_time: Optional[str] = None,
        artifact_kind: str = "",
        source_url: str = "",
        thumbnail_path: str = "",
        privacy: str = "public",
        caption: str = "",
        hashtags: List[str] = None,
        profile_path: str = "",
        channel_name: str = "",
        tiktok_mode: str = "",
        facebook_mode: str = "placeholder",
        upload_window: dict | None = None,
        upload_immediately: bool = False,
    ) -> str:
        """Create a manifest and video in the pending folder for a specific channel."""
        channel_dir = self.base_dir / channel_id / "pending"
        job_dir = channel_dir / (f"{job_id}_{artifact_kind}" if artifact_kind else job_id)
        job_dir.mkdir(parents=True, exist_ok=True)

        video_ext = Path(video_path).suffix or ".mp4"
        dest_video_path = job_dir / f"video{video_ext}"
        shutil.copy2(video_path, dest_video_path)

        manifest = {
            "job_id": job_id,
            "video_path": str(dest_video_path.absolute()),
            "channel_id": channel_id,
            "channel_name": channel_name,
            "platform": platform,
            "profile_path": profile_path,
            "title": title,
            "description": description,
            "tags": tags or [],
            "privacy": privacy,
            "scheduled_time": scheduled_time,
            "upload_window": upload_window or {},
            "upload_immediately": upload_immediately,
            "source_url": source_url,
            "thumbnail_path": thumbnail_path,
            "caption": caption,
            "hashtags": hashtags or [],
            "tiktok_mode": tiktok_mode,
            "facebook_mode": facebook_mode,
            "status": "pending",
            "artifact_kind": artifact_kind,
        }

        manifest_path = job_dir / "manifest.json"
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        logger.info("publish_service: wrote manifest for job %s to channel %s", job_id, channel_id)
        return str(job_dir)
