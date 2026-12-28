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

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sever.adapters import DownloadAdapter
from sever.config.dynamic import get_worker_bilibili_profile_override
from sever.config.runtime_settings import get_bilibili_tier_config
from sever.config.static import get_backpressure_chunk_threshold, get_download_speed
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
    source_provider: Optional[str] = None
    series_mode: Optional[str] = None
    video_identity: Optional[str] = None
    exact_bilibili_part: bool = False


@dataclass
class DownloadOutput:
    job_id: str
    video_path: str
    duration: float
    source_duration: float | None = None


class StaticSlideshowError(RuntimeError):
    """Downloaded video is a static-image slideshow, not motion footage."""


class DownloadWorker(StageWorkerBase):
    """Worker download video — stage thứ 3 trong pipeline."""

    _PERMANENT_ERROR_MARKERS: tuple[str, ...] = (
        "Bilibili VIP required",
        "VIP required",
        "bilibili_vip_required",
        "static_image_video",
        # Content is gone/private/geo-restricted: retrying other accounts or
        # tiers cannot recreate it.
        "Bilibili content unavailable",
        "download_category=unavailable",
    )

    def __init__(self, *args, downloader: DownloadAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._downloader = downloader or DownloadAdapter()
        self._bili_service = BilibiliService()
        self._ffmpeg = FFmpegRunner()

    # ------------------------------------------------------------------
    # Interface methods
    # ------------------------------------------------------------------

    def _transient_retry_delay(self, item: dict, error: Exception, attempt: int) -> int:
        if "BilibiliProfileExpiredError" in type(error).__name__:
            return 0
        msg = str(error).lower()
        if any(
            m in msg
            for m in (
                "412",
                "429",
                "502",
                "503",
                "504",
                "http error 5",
                "rate limit",
                "temporarily unavailable",
                "connection",
                "remote end closed",
                "reset by peer",
                "tls",
                "ssl",
            )
        ):
            return min(60 * (2 ** min(max(attempt, 0), 3)), 600)
        return super()._transient_retry_delay(item, error, attempt)

    async def _read_job_fields(self, job_id: str) -> dict[str, str]:
        return await self._blackboard.get_job_fields(job_id)

    async def load_input(self, item: dict) -> DownloadInput:
        """Load job data từ Redis."""
        job_id: str = item.get("job_id") or item.get("item_id", "")
        if not job_id:
            raise ValueError(f"Missing job_id in queue item: {item}")

        job_data = await self._read_job_fields(job_id)

        exact_bilibili_part = job_data.get("manual_short_film") == "true"
        video_url = job_data.get("source_url" if exact_bilibili_part else "video_url", "")
        output_dir = job_data.get("output_dir", "")
        download_type = job_data.get("download_type", "video").strip().lower() or "video"
        from sever.services.iqiyi_source_service import detect_source_provider
        provider = detect_source_provider(video_url, job_data.get("source_provider"))
        platform = "iqiyi" if provider == "iqiyi" else job_data.get("platform", "bilibili").lower()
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
            source_provider=provider if provider != "unknown" else None,
            series_mode=job_data.get("series_mode") or None,
            video_identity=job_data.get("video_identity") or None,
            exact_bilibili_part=exact_bilibili_part,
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
        # Backpressure: hold off downloading large videos if overlay queue is saturated
        try:
            max_q = get_backpressure_chunk_threshold()
            while getattr(self, "_running", True):
                q_len = await self._blackboard.redis_client.llen("queue:overlay_chunk")
                if q_len < max_q:
                    break
                logger.info(
                    "download_worker: overlay_chunk queue saturated (%d >= %d) — waiting before downloading job %s",
                    q_len, max_q, stage_input.job_id,
                )
                await asyncio.sleep(15.0)
        except Exception:
            pass

        result = await self._downloader.download_and_validate(
            job_id=stage_input.job_id,
            video_url=stage_input.video_url,
            output_dir=stage_input.output_dir,
            download_type=stage_input.download_type,
            cookie_path=stage_input.cookie_path,
            profile_id=stage_input.profile_id,
            estimated_duration=stage_input.estimated_duration,
            **{key: value for key, value in {
                "source_provider": stage_input.source_provider,
                "series_mode": stage_input.series_mode,
                "video_identity": stage_input.video_identity,
            }.items() if value is not None},
            **({"exact_bilibili_part": True} if stage_input.exact_bilibili_part else {}),
        )
        from sever.config.static import get_skip_static_slideshow, get_static_vision_enabled
        if get_skip_static_slideshow():
            import asyncio as _asyncio
            from sever.services.static_video_detector import detect as detect_static_video

            detection = await _asyncio.to_thread(
                detect_static_video,
                str(result.video_path),
                use_vision=get_static_vision_enabled(),
            )
            if detection.get("static"):
                await self._blackboard.set_job_fields(
                    stage_input.job_id,
                    {
                        "content_static_slideshow": "true",
                        "static_video_median_diff": str(detection.get("median_diff")),
                        "static_video_low_diff_fraction": str(detection.get("low_diff_fraction")),
                        "static_video_reason": str(detection.get("reason") or ""),
                        "static_video_vision": str(detection.get("vision_static")),
                        "static_video_vision_reason": str(detection.get("vision_reason") or ""),
                    },
                )
                logger.warning(
                    "download_worker: static slideshow detected for job %s "
                    "(median_diff=%s, low_diff_fraction=%s) — skipping pipeline",
                    stage_input.job_id,
                    detection.get("median_diff"),
                    detection.get("low_diff_fraction"),
                )
                raise StaticSlideshowError(
                    "static_image_video: frames are still images "
                    f"(median_diff={detection.get('median_diff')}, "
                    f"low_diff_fraction={detection.get('low_diff_fraction')})"
                )

        video_path, duration = await self._apply_default_speed(result.video_path, job_id=stage_input.job_id)
        return DownloadOutput(
            job_id=stage_input.job_id,
            video_path=video_path,
            duration=duration,
            source_duration=result.duration,
        )

    async def _apply_default_speed(self, video_path: str, job_id: str = "") -> tuple[str, float]:
        """Slow downloaded video to the configured baseline (default 0.85) for STT/TTS headroom."""
        speed = get_download_speed()
        source = Path(video_path)
        intro_trim_seconds = 0.0
        if job_id:
            try:
                job_data = await self._read_job_fields(job_id)
                raw_trim = job_data.get("intro_trim_seconds")
                if raw_trim:
                    intro_trim_seconds = max(0.0, float(raw_trim))
            except Exception:
                intro_trim_seconds = 0.0

        trim_suffix = f".trim{intro_trim_seconds:.1f}" if intro_trim_seconds > 0 else ""
        speed_suffix = f".speed{speed}"
        output_path = source.with_name(f"{source.stem}{trim_suffix}{speed_suffix}{source.suffix}")
        if output_path.exists():
            duration = await self._ffmpeg.get_duration(str(output_path))
            if duration > 0:
                if job_id:
                    await self._blackboard.set_job_fields(job_id, {"download_speed": str(speed)})
                return str(output_path), duration
            logger.warning("download: discarding unreadable speed output %s", output_path)
            output_path.unlink(missing_ok=True)
        if intro_trim_seconds > 0:
            await self._ffmpeg.apply_speed(str(source), speed, str(output_path), start_time=intro_trim_seconds)
        else:
            await self._ffmpeg.apply_speed(str(source), speed, str(output_path))
        duration = await self._ffmpeg.get_duration(str(output_path))
        if duration <= 0:
            output_path.unlink(missing_ok=True)
            raise RuntimeError(f"speed render produced an unreadable file: {output_path}")
        if job_id:
            try:
                fields_to_set = {"download_speed": str(speed)}
                if intro_trim_seconds > 0:
                    fields_to_set["intro_trim_seconds"] = str(intro_trim_seconds)
                await self._blackboard.set_job_fields(job_id, fields_to_set)
            except Exception:
                pass
        return str(output_path), duration

    async def persist_done(self, output: DownloadOutput) -> None:
        """Ghi video_path và duration lên Redis.

        KHÔNG ghi ``download_state`` ở đây — base ``StageWorkerBase`` tự
        transition RUNNING → DONE qua matrix sau khi persist_done() trả về.
        """
        now = datetime.now(tz=timezone.utc).isoformat()
        job_fields = await self._blackboard.get_job_fields(output.job_id)
        fields = {
            "video_path": output.video_path,
            "duration": str(int(output.duration)),
            "updated_at": now,
        }
        # Keep the metadata estimate and the pre-speed source duration so later
        # audits can detect partial downloads after ``duration`` is overwritten.
        if job_fields.get("duration") and not job_fields.get("metadata_duration"):
            fields["metadata_duration"] = job_fields["duration"]
        if output.source_duration is not None:
            fields["source_duration"] = str(int(output.source_duration))
        await self._blackboard.set_job_fields(output.job_id, fields)
        # Erase once before watermark/audio chunking on the fresh-download path.
        from sever.workers.job_init_worker import ensure_once_subtitle_erase
        output.video_path = await ensure_once_subtitle_erase(
            self._blackboard, output.job_id, {**job_fields, **fields}, output.video_path
        )


    async def persist_failed(self, error: Exception) -> None:
        """Write error details to Redis so recovery/frontend can display meaningful failure reasons."""
        logger.error("download_worker: persist_failed called", exc_info=True)

    async def emit_next(self, output: DownloadOutput) -> None:
        """Push job sang queue:watermark."""
        item = {"job_id": output.job_id, "item_id": output.job_id}
        await self._queue_consumer.enqueue("queue:watermark", item)
        logger.info("download: job_id=%s pushed to queue:watermark", output.job_id)

