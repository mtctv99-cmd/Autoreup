"""JobInitWorker — khởi tạo job và đẩy vào queue:metadata.

Logic kế thừa từ workers/job_prep/main.py:
- Nhận job_id từ queue:job_init
- Kiểm tra job tồn tại và không phải zombie
- Validate download_type (chỉ chấp nhận "video" hoặc rỗng)
- Set status = running
- Push sang queue:metadata
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.stage_worker_base import StageWorkerBase
from sever.core.url_utils import SourceType
from sever.services.bilibili_source_service import BilibiliSourceService
from sever.services.bilibili_service import BilibiliService
from sever.telemetry.client import track

logger = logging.getLogger(__name__)

_LEGACY_BLOCKED_JOB_STATUSES = {"stopped", "error"}
_SUPPORTED_DOWNLOAD_TYPES = frozenset({"", "video", "playlist", "short_film"})


def _parse_job_status(raw_status: str) -> JobStatus | None:
    normalized = raw_status.strip().lower()
    if not normalized:
        return None
    try:
        return JobStatus(normalized)
    except ValueError:
        return None


def _is_blocked_job_status(raw_status: str) -> bool:
    parsed = _parse_job_status(raw_status)
    if parsed is not None:
        return parsed in TERMINAL_JOB_STATUSES
    return raw_status.strip().lower() in _LEGACY_BLOCKED_JOB_STATUSES


@dataclass
class JobInitInput:
    job_id: str
    job_data: dict[str, str]


@dataclass
class JobInitOutput:
    job_id: str
    source_type: SourceType = SourceType.VIDEO


class JobInitWorker(StageWorkerBase):
    """Worker khởi tạo job — stage đầu tiên trong pipeline.

    Nhận job_id từ queue:job_init, validate, set status running,
    rồi push sang queue:metadata.
    """

    @staticmethod
    def supported_download_types() -> frozenset[str]:
        return _SUPPORTED_DOWNLOAD_TYPES

    async def _read_job_fields(self, job_id: str) -> dict[str, str]:
        """Load job fields qua BlackboardClient (tuân thủ State Authority)."""
        return await self._blackboard.get_job_fields(job_id)

    async def load_input(self, item: dict) -> JobInitInput:
        """Parse job_id từ queue item và load job data từ Redis."""
        job_id: str = item.get("job_id") or item.get("item_id", "")
        if not job_id:
            raise ValueError(f"Missing job_id in queue item: {item}")

        job_data = await self._read_job_fields(job_id)
        return JobInitInput(job_id=job_id, job_data=job_data)

    async def validate_preconditions(self, stage_input: JobInitInput) -> None:
        """Kiểm tra job tồn tại, không phải zombie, và có download_type hợp lệ."""
        if not stage_input.job_data:
            raise ValueError(f"Job {stage_input.job_id} not found in Redis")

        # Block jobs already in terminal or legacy blocked states.
        current_status = stage_input.job_data.get("status", "")
        if _is_blocked_job_status(current_status):
            raise ValueError(
                f"Job {stage_input.job_id} is zombie (status={current_status.strip().lower()}) — skipping"
            )

        # Chỉ chấp nhận execution jobs (download_type = "video" hoặc rỗng)
        download_type = stage_input.job_data.get("download_type", "video").strip().lower()
        if download_type not in self.supported_download_types():
            raise ValueError(
                f"Job {stage_input.job_id} has unsupported download_type={download_type!r}. "
                "JobInitWorker only handles execution jobs."
            )

    async def execute_stage(self, stage_input: JobInitInput) -> JobInitOutput:
        """Phân tích URL và điều phối dựa trên download_type (từ UI) hoặc tự động nhận diện."""
        job_id = stage_input.job_id
        source_url = stage_input.job_data.get("source_url", "")
        # Lấy type người dùng chọn ở UI (nếu có)
        user_type = stage_input.job_data.get("download_type", "").strip().lower()
        
        detected_type = None
        
        # 1. Ưu tiên ý chí người dùng từ UI
        if user_type == "video":
            detected_type = SourceType.VIDEO
            logger.info("job_init: job_id=%s user explicitly chose VIDEO", job_id)
        elif user_type in ["playlist", "short_film"]:
            detected_type = SourceType(user_type)
            logger.info("job_init: job_id=%s user explicitly chose %s", job_id, user_type.upper())
            
        # 2. Nếu UI không chọn, mới tự động nhận diện (gọi API thật)
        if not detected_type:
            service = BilibiliSourceService()
            ctx = await service.resolve_source_context(source_url)
            
            if ctx.get("sid") or ctx.get("is_multi_part"):
                detected_type = SourceType.SHORT_FILM
            elif ctx.get("type") == "playlist":
                detected_type = SourceType.PLAYLIST
            else:
                detected_type = SourceType.VIDEO
            logger.info("job_init: job_id=%s auto-detected as %s", job_id, detected_type.upper())

        # --- PROFILE ASSIGNMENT (Bilibili only) ---
        profile_id = None
        if "bilibili.com" in source_url or "b23.tv" in source_url:
            service = BilibiliService()
            account = await service.get_account_for_task(min_tier="guest")
            if account:
                profile_id = str(account["id"])
                logger.info("job_init: job_id=%s assigned Bilibili profile_id=%s", job_id, profile_id)
            else:
                logger.warning("job_init: job_id=%s no healthy Bilibili profile found", job_id)

        # --- ROUTING ---
        if detected_type == SourceType.VIDEO:
            # Luồng Video đơn: Đi thẳng sang metadata
            # KHÔNG set job_init_state ở đây vì base class _mark_stage_running() đã xử lý
            current_status = _parse_job_status(stage_input.job_data.get("status", "")) or JobStatus.PENDING
            if current_status != JobStatus.RUNNING:
                await self._blackboard.set_job_status_cas(job_id, current_status, JobStatus.RUNNING)
            fields = {
                "updated_at": datetime.now(tz=timezone.utc).isoformat(),
                "source_kind": "direct",
                "job_init_state": StageState.DONE.value,
            }
            if profile_id is not None:
                fields["profile_id"] = profile_id
            await self._blackboard.set_job_fields(job_id, fields)
            return JobInitOutput(job_id=job_id, source_type=SourceType.VIDEO)
        
        else:
            # Luồng Playlist / Short Film: Đăng ký vào Watcher
            logger.info("job_init: job_id=%s (%s) delegating to Watcher", job_id, detected_type.upper())
            await self._delegate_to_watcher(job_id, source_url, stage_input.job_data, detected_type.value)

            # Kết thúc Job điều hướng — chuyển status qua transition matrix.
            # Job có thể đến đây ở PENDING (chưa có ai mark RUNNING) hoặc RUNNING.
            # Cần tới đích COMPLETED nhưng phải qua RUNNING.
            current_status = await self._blackboard.get_job_status(job_id)
            if current_status is None:
                # Hash thiếu status (test path hoặc job đặc biệt) — set RUNNING trực tiếp
                # qua set_job_fields, không có gì để CAS từ.
                await self._blackboard.set_job_fields(
                    job_id, {"status": JobStatus.RUNNING.value}
                )
                current_status = JobStatus.RUNNING
            elif current_status != JobStatus.RUNNING:
                # PENDING / WAITING_RETRY → RUNNING qua CAS để giữ invariant.
                if not await self._blackboard.set_job_status_cas(
                    job_id, current_status, JobStatus.RUNNING
                ):
                    logger.warning(
                        "job_init: could not transition job %s %s → RUNNING — abort completion",
                        job_id, current_status.value,
                    )
                    return JobInitOutput(job_id=job_id, source_type=detected_type)

            if not await self._blackboard.set_job_status_cas(
                job_id, JobStatus.RUNNING, JobStatus.COMPLETED
            ):
                logger.warning(
                    "job_init: could not transition job %s RUNNING → COMPLETED "
                    "(another worker won the race or status diverged)",
                    job_id,
                )
            await self._blackboard.set_job_fields(
                job_id,
                {
                    "notes": f"Delegated to Watcher as {detected_type.value}",
                    "updated_at": datetime.now(tz=timezone.utc).isoformat(),
                },
            )
            return JobInitOutput(job_id=job_id, source_type=detected_type)

    async def _delegate_to_watcher(self, job_id: str, url: str, job_data: dict[str, str] | None = None, source_type: str = "") -> None:
        """Đăng ký nguồn vào Watcher và kích hoạt quét.

        Truyền render_profile_id, target_channels, voice_id, series_title_reuse
        từ job gốc vào source để WatcherWorker dùng khi tạo child jobs.
        """
        import json
        from sever.services.watcher import WatcherService, PlaylistCreateRequest
        
        job_data = job_data or {}
        render_profile_id = job_data.get("render_profile_id", "")
        voice_id = job_data.get("voice_id", "")
        
        raw_target = job_data.get("target_channels", "")
        try:
            target_channels = json.loads(raw_target) if raw_target else []
        except (json.JSONDecodeError, TypeError):
            target_channels = [raw_target] if raw_target else []
        
        options: dict[str, Any] = {}
        raw_series_reuse = job_data.get("series_title_reuse", "")
        if raw_series_reuse.lower() in {"1", "true", "yes", "on"}:
            options["series_title_reuse"] = True
        
        service = WatcherService(self._blackboard.redis_client)
        
        request = PlaylistCreateRequest(
            url=url,
            name=f"Auto-Source-{job_id[:8]}",
            active=True,
            profile_id=render_profile_id,
            target_channels=target_channels,
            options=options,
            source_type=source_type or str(job_data.get("download_type") or ""),
        )
        
        source_data = await service.add_playlist(request)
        
        # Ghi đè voice_id nếu user chọn khác default của render profile
        if voice_id:
            from sever.core.keys import playlist_source_key
            source_id = source_data.get("id", "")
            if source_id:
                await self._blackboard.redis_client.hset(playlist_source_key(source_id), "voice_id", voice_id)

    async def persist_done(self, output: JobInitOutput) -> None:
        """Ghi updated_at — base class tự chuyển job_init_state sang DONE."""
        await self._blackboard.set_job_fields(
            output.job_id,
            {"updated_at": datetime.now(tz=timezone.utc).isoformat()},
        )

        # Track job.created event (only for VIDEO type, not playlist/short_film delegation)
        if output.source_type == SourceType.VIDEO:
            job_fields = await self._blackboard.get_job_fields(output.job_id)
            await track("job.created", {
                "job_id": output.job_id,
                "source": "manual",  # TODO: detect from job metadata (playlist/reup/drip_feed)
                "source_url": job_fields.get("source_url", ""),
                "target_platforms": job_fields.get("target_channels", ""),
                "profile_id": job_fields.get("render_profile_id"),
                "voice_id": job_fields.get("voice_id"),
                "voice_provider": job_fields.get("voice_provider"),
            })

    async def persist_failed(self, error: Exception) -> None:
        """Ghi job_init_state = failed — được gọi bởi handle_controlled_error."""
        # handle_controlled_error trong StageWorkerBase đã lo việc này
        pass

    async def emit_next(self, output: JobInitOutput) -> None:
        """Chỉ push sang metadata nếu là Video đơn lẻ."""
        if output.source_type == SourceType.VIDEO:
            item = {"job_id": output.job_id, "item_id": output.job_id}
            await self._queue_consumer.enqueue("queue:metadata", item)
            logger.info("job_init: job_id=%s (VIDEO) pushed to queue:metadata", output.job_id)
        else:
            logger.info("job_init: job_id=%s (%s) finished dispatcher role", output.job_id, output.source_type)
