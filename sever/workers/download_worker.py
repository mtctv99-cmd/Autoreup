"""DownloadWorker — download video về output_dir.

Logic kế thừa từ workers/downloader/main.py:
- Nhận job_id từ queue:download
- Validate video_url và output_dir có sẵn
- Resolve cookie path theo platform/profile
- Download qua 3 strategies theo thứ tự:
  1. BBDown (Bilibili native — nhanh nhất, chất lượng cao)
  2. yt-dlp (universal fallback)
  3. DrissionPage/Browser (last resort)
- Validate duration (tối thiểu 60s, không quá ngắn so với expected)
- Ghi video_path lên Redis
- Push sang queue:audio_chunk
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sever.adapters import DownloadAdapter
from sever.config.runtime_settings import get_bilibili_tier_config
from sever.core.enums import StageState
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.bilibili_service import BilibiliService

logger = logging.getLogger(__name__)


@dataclass
class DownloadInput:
    job_id: str
    video_url: str
    output_dir: str
    download_type: str
    cookie_path: Optional[str]
    profile_id: Optional[str]
    platform: str
    profile_name: str
    estimated_duration: Optional[float]


@dataclass
class DownloadOutput:
    job_id: str
    video_path: str
    duration: float


class DownloadWorker(StageWorkerBase):
    """Worker download video — stage thứ 3 trong pipeline."""

    def __init__(self, *args, downloader: DownloadAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._downloader = downloader or DownloadAdapter()
        self._bili_service = BilibiliService()

    # ------------------------------------------------------------------
    # Interface methods
    # ------------------------------------------------------------------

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

    async def load_input(self, item: dict) -> DownloadInput:
        """Load job data từ Redis."""
        job_id: str = item.get("job_id") or item.get("item_id", "")
        if not job_id:
            raise ValueError(f"Missing job_id in queue item: {item}")

        job_data = await self._read_job_fields(job_id)

        video_url = job_data.get("video_url", "")
        output_dir = job_data.get("output_dir", "")
        download_type = job_data.get("download_type", "video").strip().lower() or "video"
        platform = job_data.get("platform", "bilibili").lower()
        profile_name = job_data.get("profile_name", "default")

        duration_raw = job_data.get("duration", "")
        try:
            estimated_duration: Optional[float] = float(duration_raw) if duration_raw else None
        except ValueError as exc:
            raise ValueError(
                f"Job {job_id} has invalid duration value {duration_raw!r}"
            ) from exc

        # Resolve cookie from Pool if platform is Bilibili
        cookie_path = job_data.get("cookie_path")
        profile_id = job_data.get("profile_id")
        
        if platform == "bilibili" and not cookie_path:
            tier_config = await get_bilibili_tier_config()
            account = await self._bili_service.get_account_for_task(min_tier=tier_config["download"])
            if account:
                cookie_path = self._bili_service.get_cookie_path(account)
                profile_id = str(account["id"])
                logger.info("download: using pooled bilibili account %s (id=%s)", account["name"], profile_id)
        
        if not cookie_path:
             cookie_path = await self._downloader.resolve_cookie_path(platform, profile_name)

        return DownloadInput(
            job_id=job_id,
            video_url=video_url,
            output_dir=output_dir,
            download_type=download_type,
            cookie_path=cookie_path,
            profile_id=profile_id,
            platform=platform,
            profile_name=profile_name,
            estimated_duration=estimated_duration,
        )

    async def validate_preconditions(self, stage_input: DownloadInput) -> None:
        """Kiểm tra video_url và output_dir có sẵn."""
        if not stage_input.video_url:
            raise ValueError(f"Job {stage_input.job_id} has no video_url")
        if not stage_input.output_dir:
            raise ValueError(
                f"Job {stage_input.job_id} has no output_dir — metadata stage may not have run"
            )
        if stage_input.cookie_path and not Path(stage_input.cookie_path).exists():
            raise ValueError(
                f"Job {stage_input.job_id} has invalid cookie file "
                f"(cookie_path={stage_input.cookie_path!r})"
            )

    async def execute_stage(self, stage_input: DownloadInput) -> DownloadOutput:
        """Download and validate video through the narrow download adapter."""
        result = await self._downloader.download_and_validate(
            job_id=stage_input.job_id,
            video_url=stage_input.video_url,
            output_dir=stage_input.output_dir,
            download_type=stage_input.download_type,
            cookie_path=stage_input.cookie_path,
            profile_id=stage_input.profile_id,
            estimated_duration=stage_input.estimated_duration,
        )
        return DownloadOutput(
            job_id=stage_input.job_id,
            video_path=result.video_path,
            duration=result.duration,
        )

    async def persist_done(self, output: DownloadOutput) -> None:
        """Ghi video_path và duration lên Redis."""
        now = datetime.now(tz=timezone.utc).isoformat()
        await self._blackboard.set_job_fields(
            output.job_id,
            {
                "video_path": output.video_path,
                "duration": str(int(output.duration)),
                "download_state": StageState.DONE.value,
                "updated_at": now,
            },
        )


    async def persist_failed(self, error: Exception) -> None:
        return None

    async def emit_next(self, output: DownloadOutput) -> None:
        """Push job sang queue:audio_chunk."""
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:audio_chunk", item)
        logger.info("download: job_id=%s pushed to queue:audio_chunk", output.job_id)

