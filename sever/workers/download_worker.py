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
from sever.config.dynamic import get_worker_bilibili_profile_override
from sever.config.runtime_settings import get_bilibili_tier_config
from sever.core.ffmpeg import FFmpegRunner
from sever.core.stage_worker_base import StageWorkerBase
from sever.data.db import BilibiliAccountDB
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
        self._ffmpeg = FFmpegRunner()

    # ------------------------------------------------------------------
    # Interface methods
    # ------------------------------------------------------------------

    async def _read_job_fields(self, job_id: str) -> dict[str, str]:
        return await self._blackboard.get_job_fields(job_id)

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
        override = await get_worker_bilibili_profile_override("download")
        if override:
            profile_name = override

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
        
        if platform == "bilibili" and profile_id:
            account = BilibiliAccountDB.get(int(profile_id))
            if account:
                cookie_path = self._bili_service.get_cookie_path(account, format="netscape")
        elif platform == "bilibili" and not cookie_path:
            tier_config = await get_bilibili_tier_config()
            account = await self._bili_service.get_account_for_task(min_tier=tier_config["download"])
            if account:
                cookie_path = self._bili_service.get_cookie_path(account, format="netscape")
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
        video_path, duration = await self._apply_default_speed(result.video_path, job_id=stage_input.job_id)
        return DownloadOutput(
            job_id=stage_input.job_id,
            video_path=video_path,
            duration=duration,
        )

    async def _apply_default_speed(self, video_path: str, job_id: str = "") -> tuple[str, float]:
        speed = 1.0
        if job_id:
            try:
                job_data = await self._blackboard.get_job_fields(job_id)
                # 1. Try resolve from target_channels
                raw_targets = job_data.get("target_channels", "")
                if raw_targets:
                    try:
                        targets = json.loads(raw_targets) if isinstance(raw_targets, str) else raw_targets
                        if isinstance(targets, list):
                            from sever.workers.publish_bridge import get_upload_target
                            for cid in targets:
                                target = await get_upload_target(cid)
                                if target and target.get("download_speed") is not None:
                                    speed = float(target["download_speed"])
                                    break
                                if target and target.get("final_speed") is not None:
                                    speed = float(target["final_speed"])
                                    break
                    except Exception:
                        pass

                # 2. Fallback to render profile
                if speed == 1.0:
                    profile_id = job_data.get("render_profile_id") or job_data.get("profile_id", "0")
                    from sever.config.runtime_settings import get_render_config
                    profile = await get_render_config(str(profile_id))
                    speed = float(profile.get("download_speed", profile.get("final_speed", 1.0)))
            except Exception as e:
                logger.error("download_worker: failed to load profile for job %s: %s", job_id, e, exc_info=True)
                await self._blackboard.set_job_fields(job_id, {"download_profile_error": str(e)})
        source = Path(video_path)
        # Include speed in filename so the path is idempotent across speed changes
        speed_suffix = f".speed{speed}"
        output_path = source.with_name(f"{source.stem}{speed_suffix}{source.suffix}")
        if output_path.exists():
            duration = await self._ffmpeg.get_duration(str(output_path))
            return str(output_path), duration
        await self._ffmpeg.apply_speed(str(source), speed, str(output_path))
        duration = await self._ffmpeg.get_duration(str(output_path))
        if job_id:
            try:
                # Record download_speed so final_concat can compute its adjustment
                # relative to the already-downloaded 0.85x baseline, not on top of it.
                await self._blackboard.set_job_fields(job_id, {"download_speed": str(speed)})
            except Exception:
                pass
        return str(output_path), duration

    async def persist_done(self, output: DownloadOutput) -> None:
        """Ghi video_path và duration lên Redis.

        KHÔNG ghi ``download_state`` ở đây — base ``StageWorkerBase`` tự
        transition RUNNING → DONE qua matrix sau khi persist_done() trả về.
        """
        now = datetime.now(tz=timezone.utc).isoformat()
        fields = {
            "video_path": output.video_path,
            "duration": str(int(output.duration)),
            "updated_at": now,
        }
        await self._blackboard.set_job_fields(output.job_id, fields)


    async def persist_failed(self, error: Exception) -> None:
        """Write error details to Redis so recovery/frontend can display meaningful failure reasons."""
        logger.error("download_worker: persist_failed called", exc_info=True)

    async def emit_next(self, output: DownloadOutput) -> None:
        """Push job sang queue:watermark."""
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:watermark", item)
        logger.info("download: job_id=%s pushed to queue:watermark", output.job_id)

