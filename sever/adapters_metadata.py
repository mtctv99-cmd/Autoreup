from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class MetadataResult:
    original_title: str
    translated_title: str
    output_dir: str
    duration: int
    thumbnail_path: str | None
    raw_metadata: dict[str, Any]
    source_language: str = "zh"


class MetadataAdapter:
    """Intended adapter for metadata fetch, title translation, and output preparation."""

    async def prepare_metadata(self, stage_input: Any) -> MetadataResult:
        from sever.services.metadata_service import (
            download_thumbnail,
            fetch_metadata,
            resolve_cookie_path,
        )
        from sever.services.translation_service import translate_title

        cookie_path = stage_input.cookie_path
        if not cookie_path and stage_input.profile_id and stage_input.platform == "bilibili":
            from sever.services.bilibili_service import BilibiliService
            from sever.data.db import BilibiliAccountDB
            
            account = BilibiliAccountDB.get(int(stage_input.profile_id))
            if account:
                cookie_path = BilibiliService().get_cookie_path(account)

        if not cookie_path:
            cookie_path = resolve_cookie_path(
                stage_input.platform,
                stage_input.profile_name,
            )
            
        metadata = await fetch_metadata(stage_input.video_url, cookie_path)
        if not metadata:
            raise RuntimeError(f"Failed to fetch metadata for job {stage_input.job_id}")
        if metadata.error:
            raise RuntimeError(f"Video blocked/restricted for job {stage_input.job_id}")

        original_title = metadata.title or f"video_{stage_input.job_id}"
        target_lang = getattr(stage_input, "target_language", "vi")
        title_context = getattr(stage_input, "title_context", None)
        translated_title = await translate_title(
            original_title,
            target_language=target_lang,
            context=title_context
        )
        safe_title = self._safe_output_title(
            translated_title,
            fallback=f"video_{metadata.video_id or stage_input.job_id}",
        )
        # Include job_id in output folder to prevent collisions
        output_folder = f"{stage_input.job_id}_{safe_title}"
        from sever.config.static import allocate_job_output_dir
        output_dir = str(allocate_job_output_dir(output_folder))
        thumbnail_path = await download_thumbnail(metadata.thumbnail, output_dir)

        source_language = self._detect_source_language(stage_input.video_url)
        return MetadataResult(
            original_title=original_title,
            translated_title=translated_title,
            output_dir=output_dir,
            duration=metadata.duration,
            thumbnail_path=thumbnail_path,
            raw_metadata={
                "id": metadata.video_id,
                "description": metadata.description,
                "uploader": metadata.uploader,
                "webpage_url": metadata.webpage_url,
                "source_provider": getattr(metadata, "source_provider", None),
                "series_identity": getattr(metadata, "series_identity", None),
                "episode_number": getattr(metadata, "episode_number", None),
            },
            source_language=source_language,
        )

    def _detect_source_language(self, url: str) -> str:
        if "bilibili.com" in url or "b23.tv" in url:
            return "zh"
        return "zh"

    def _safe_output_title(self, title: str, *, fallback: str) -> str:
        safe_title = re.sub(r'[<>:"/\\|?*]', "-", title)
        safe_title = re.sub(r"\s+", " ", safe_title).strip().strip("- .")
        safe_title = safe_title[:100].strip("- .")
        while len(safe_title.encode("utf-8")) > 190:
            safe_title = safe_title[:-1].strip("- .")
        return safe_title or fallback
