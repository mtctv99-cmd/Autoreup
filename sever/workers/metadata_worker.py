"""MetadataWorker — fetch video metadata và dịch tiêu đề.

Logic kế thừa từ workers/metadata/main.py:
- Nhận job_id từ queue:metadata
- Load metadata qua MetadataService
- Dịch tiêu đề qua TranslationService  
- Download thumbnail
- Ghi metadata lên Redis
- Push sang queue:download

Constitution-compliant: worker chỉ delegate, không own business logic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sever.adapters import MetadataAdapter
from sever.config.runtime_settings import get_bilibili_tier_config
from sever.core.enums import StageState
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.bilibili_service import BilibiliService

logger = logging.getLogger(__name__)

@dataclass
class MetadataInput:
    job_id: str
    video_url: str
    cookie_path: Optional[str]
    profile_id: Optional[str]
    platform: str
    profile_name: str


@dataclass
class MetadataOutput:
    job_id: str
    original_title: str
    translated_title: str
    output_dir: str
    duration: int
    thumbnail_path: Optional[str]
    raw_metadata: dict[str, Any]
    cookie_path: Optional[str]
    profile_id: Optional[str]


class MetadataWorker(StageWorkerBase):
    """Worker fetch metadata video — stage thứ 2 trong pipeline.

    Constitution-compliant: narrow, delegate business logic to services.
    """

    def __init__(self, *args, metadata: MetadataAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._metadata = metadata or MetadataAdapter()
        self._bili_service = BilibiliService()

    @staticmethod
    def _decode_hash(raw_hash: dict) -> dict[str, str]:
        return {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in raw_hash.items()
        }

    async def _read_job_fields(self, job_id: str) -> dict[str, str]:
        raw_job = await self._blackboard._redis.hgetall(f"job:{job_id}")
        return self._decode_hash(raw_job)

    async def load_input(self, item: dict) -> MetadataInput:
        """Load job data từ Redis và chuẩn bị input."""
        job_id: str = item.get("job_id") or item.get("item_id", "")
        if not job_id:
            raise ValueError(f"Missing job_id in queue item: {item}")

        job_data = await self._read_job_fields(job_id)

        video_url = job_data.get("video_url", "")
        if not video_url:
            raise ValueError(f"Job {job_id} has no video_url")

        platform = job_data.get("platform", "bilibili").lower()
        profile_name = job_data.get("profile_name", "default")
        
        cookie_path = job_data.get("cookie_path")
        profile_id = job_data.get("profile_id")
        
        if platform == "bilibili" and not cookie_path:
            tier_config = await get_bilibili_tier_config()
            account = await self._bili_service.get_account_for_task(min_tier=tier_config["metadata"])
            if account:
                cookie_path = self._bili_service.get_cookie_path(account)
                profile_id = str(account["id"])
                logger.info("metadata: using pooled bilibili account %s (id=%s)", account["name"], profile_id)

        return MetadataInput(
            job_id=job_id,
            video_url=video_url,
            cookie_path=cookie_path,
            profile_id=profile_id,
            platform=platform,
            profile_name=profile_name,
        )

    async def validate_preconditions(self, stage_input: MetadataInput) -> None:
        """Kiểm tra video_url hợp lệ."""
        if not stage_input.video_url.startswith(("http://", "https://")):
            raise ValueError(
                f"Job {stage_input.job_id} has invalid video_url: {stage_input.video_url!r}"
            )

    async def _resolve_series_title(self, job_id: str, translated_title: str) -> str:
        job_data = await self._read_job_fields(job_id)
        if str(job_data.get("series_title_reuse", "")).lower() not in {"1", "true", "yes", "on"}:
            return translated_title

        series_key = job_data.get("series_key") or job_data.get("playlist_id") or job_data.get("source_playlist_id")
        if not series_key:
            return translated_title

        cache_key = f"series_title:{series_key}"
        cached = self._decode_hash(await self._blackboard._redis.hgetall(cache_key))
        cached_title = cached.get("translated_title")
        if cached_title:
            return cached_title

        await self._blackboard._redis.hset(cache_key, mapping={"translated_title": translated_title})
        return translated_title

    async def execute_stage(self, stage_input: MetadataInput) -> MetadataOutput:
        """Fetch metadata, dịch tiêu đề, tạo output dir, download thumbnail."""
        result = await self._metadata.prepare_metadata(stage_input)
        translated_title = await self._resolve_series_title(stage_input.job_id, result.translated_title)
        return MetadataOutput(
            job_id=stage_input.job_id,
            original_title=result.original_title,
            translated_title=translated_title,
            output_dir=result.output_dir,
            duration=result.duration,
            thumbnail_path=result.thumbnail_path,
            raw_metadata=result.raw_metadata,
            cookie_path=stage_input.cookie_path,
            profile_id=stage_input.profile_id,
        )

    async def persist_done(self, output: MetadataOutput) -> None:
        """Ghi metadata lên Redis job hash."""
        now = datetime.now(tz=timezone.utc).isoformat()
        await self._blackboard.set_job_fields(
            output.job_id,
            {
                "title": output.original_title,
                "translated_title": output.translated_title,
                "output_dir": output.output_dir,
                "duration": str(output.duration),
                "thumbnail_path": output.thumbnail_path or "",
                "cookie_path": output.cookie_path or "",
                "profile_id": output.profile_id or "",
                "metadata_state": StageState.DONE.value,
                "updated_at": now,
            },
        )

    async def persist_failed(self, error: Exception) -> None:
        """Được gọi bởi handle_controlled_error trong StageWorkerBase."""
        pass

    async def emit_next(self, output: MetadataOutput) -> None:
        """Push job sang queue:download."""
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:download", item)
        logger.info("metadata: job_id=%s pushed to queue:download", output.job_id)