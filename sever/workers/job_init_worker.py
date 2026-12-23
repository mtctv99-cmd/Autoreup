"""JobInitWorker — khởi tạo job và điều phối thông minh (Smart Routing).

Logic:
- Nhận job_id từ queue:job_init
- Kiểm tra job tồn tại và không phải zombie
- Validate download_type (chỉ chấp nhận "video" hoặc rỗng)
- Nếu final video đã xong (final_concat done & file tồn tại): giải phóng pipeline slot, push sang publish hoặc mark completed
- Nếu cần render: claim pipeline slot (tối đa 5 jobs đồng thời)
- Smart Routing tại emit_next: kiểm tra trạng thái thực tế và artifacts trên đĩa,
  tự động chuyển trạng thái sang RETRY_SCHEDULED và đẩy vào đúng queue kế tiếp
  (metadata, download, watermark, audio_chunk, stt, translate, overlay_chunk, final_concat, publish).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sever.config.static import (
    get_backpressure_chunk_threshold,
    get_pipeline_job_timeout,
)
from sever.core.contracts import (
    all_target_languages_final_concat_done,
    missing_final_concat_languages,
    missing_publish_languages,
    normalize_target_languages,
)
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.keys import inflight_key, job_key, lang_field, pipeline_active_jobs_key, read_stage_retry_at
from sever.core.revisions import ObsoleteRevision, lease_context, revision_context
from sever.core.language_routing import route_missing_language_finals as route_missing_language_finals_shared
from sever.core.stage_readiness import build_queue_payload_for_stage, cached_audio_chunks_state
from sever.core.stage_worker_base import StageWorkerBase
from sever.core.url_utils import SourceType
from sever.config.runtime_settings import get_render_config
from sever.services.bilibili_source_service import BilibiliSourceService
from sever.services.bilibili_service import BilibiliService
from sever.services.overlay_render_service import OverlayRenderService
from sever.services.watermark_vision_service import WatermarkVisionService
from sever.telemetry.client import track

logger = logging.getLogger(__name__)

_LEGACY_BLOCKED_JOB_STATUSES = {"stopped", "error"}
_SUPPORTED_DOWNLOAD_TYPES = frozenset({"", "video", "playlist", "short_film"})
DEFAULT_MAX_ACTIVE_PIPELINE_JOBS: int = 3
DEFAULT_JOB_TIMEOUT_SECONDS: int = 1800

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
    """Worker khởi tạo job và điều phối pipeline thông minh."""

    @staticmethod
    def supported_download_types() -> frozenset[str]:
        return _SUPPORTED_DOWNLOAD_TYPES

    async def _get_max_active_jobs(self) -> int:
        return await self._blackboard.get_pipeline_slot_limit()

    async def _get_job_timeout_seconds(self) -> int:
        try:
            val = await self._blackboard.redis_client.get("sv2:pipeline:job_timeout")
            if val:
                return max(1, int(val.decode() if isinstance(val, bytes) else val))
        except Exception:
            pass
        try:
            val = await self._blackboard.redis_client.get("pipeline:job_timeout")
            if val:
                return max(1, int(val.decode() if isinstance(val, bytes) else val))
        except Exception:
            pass
        return get_pipeline_job_timeout(default=DEFAULT_JOB_TIMEOUT_SECONDS)

    async def _count_active_pipeline_jobs(self) -> int:
        members = await self._blackboard.redis_client.smembers(pipeline_active_jobs_key())
        if not members:
            return 0
        active_count = 0
        now = datetime.now(tz=timezone.utc)
        timeout_seconds = await self._get_job_timeout_seconds()
        for m in members:
            jid = m.decode() if isinstance(m, bytes) else str(m)
            try:
                job_fields = await self._blackboard.get_job_fields(jid)
            except Exception:
                active_count += 1
                continue
            status = job_fields.get("status", "").strip().lower()
            finished = (
                not job_fields or status not in ("running", "waiting_retry", "pending")
                or all_target_languages_final_concat_done(job_fields, require_files=True)
                or job_fields.get("recovery_terminal") == "true"
            )
            # A job parked on a failed job-scoped stage or sleeping on a cooldown
            # retry_at must not starve ready jobs of pipeline slots.
            parked_failed = any(
                job_fields.get(f"{st}_state") == StageState.FAILED.value
                for st in ("download", "watermark", "audio_chunk", "translate")
            )
            now_ts = now.timestamp()
            cooldown_waiting = False
            for retry_key in job_fields:
                if retry_key not in {"stage_retry_at", "translation_retry_at"} and not retry_key.startswith("stage_retry_at:"):
                    continue
                try:
                    if float(job_fields.get(retry_key) or 0) > now_ts:
                        cooldown_waiting = True
                        break
                except (TypeError, ValueError):
                    pass
            stale = False
            if updated := job_fields.get("updated_at") or job_fields.get("created_at"):
                try:
                    updated_at = datetime.fromisoformat(updated)
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    stale = (now - updated_at).total_seconds() > timeout_seconds
                except ValueError:
                    pass
            pending_audio = job_fields.get("audio_chunk_state") in {"pending", "retry_scheduled"}
            if pending_audio and job_fields.get("audio_replay_source_dir"):
                # Bound the dequeue/claim grace independently of unrelated job updates.
                cooldown_waiting = read_stage_retry_at(job_fields, "audio_chunk") > now_ts
                try:
                    stale = now_ts - float(job_fields.get("audio_replay_admitted_at") or 0) >= 120
                except ValueError:
                    stale = True
            if finished or parked_failed or cooldown_waiting or stale:
                expected = {key: value for key, value in job_fields.items()
                            if "_state" in key or key in {"status", "updated_at", "translation_retry_at", "target_languages", "recovery_terminal"}
                            or key.startswith(("stage_retry_at", "audio_replay_", "revision:"))}
                try:
                    if await self._blackboard.park_pipeline_slot(
                        jid, expected, finished=finished,
                        preserve_replay_queue=pending_audio and not (finished or parked_failed or cooldown_waiting),
                    ):
                        continue
                except Exception:
                    logger.warning("job_init: cannot verify slot release for job %s; keeping slot", jid)

            active_count += 1
        return active_count

    async def _wait_and_claim_pipeline_slot(self, job_id: str, expected: dict[str, str] | None = None) -> bool:
        from sever.config.static import get_max_active_pipeline_jobs
        from sever.core.lua_scripts import LUA_CLAIM_PIPELINE_SLOT

        lease = lease_context.get()
        if not lease or lease[0] != inflight_key("job_init", job_id):
            return False
        if expected is None:
            expected = await self._blackboard.get_job_fields(job_id)
        status = expected.get("status", "")
        owner = revision_context.get()
        revision = str(owner[2]) if owner and owner[:2] == (job_id, "job_init") else expected.get("revision:job_init", "0")
        while getattr(self, "_running", True):
            claim = await self._blackboard.get_inflight("job_init", job_id)
            if not claim or claim.get("lease_token") != lease[1]:
                return False
            current = await self._blackboard.get_job_fields(job_id)
            if (current.get("status") != status or _is_blocked_job_status(status)
                    or current.get("revision:job_init", "0") != revision):
                return False
            max_active = await self._get_max_active_jobs()
            active_count = await self._count_active_pipeline_jobs()
            redis = self._blackboard.redis_client
            slots = pipeline_active_jobs_key()
            has_slot = await redis.sismember(slots, job_id)
            if not has_slot and active_count < max_active and await self._blackboard.restore_parked_audio_backlog():
                continue
            if has_slot or active_count < max_active:
                # Backpressure guard: if downstream overlay_chunk queue is saturated,
                # hold back admitting new jobs to prevent queue/memory/disk explosion.
                try:
                    q_len = await self._blackboard.redis_client.llen("queue:overlay_chunk")
                    max_q = get_backpressure_chunk_threshold()
                    if q_len >= max_q:
                        logger.info(
                            "job_init: overlay_chunk queue saturated (%d >= %d). Job %s waiting for queue to drain...",
                            q_len, max_q, job_id,
                        )
                        await asyncio.sleep(10.0)
                        continue
                except Exception:
                    pass
                claimed = await redis.eval(
                    LUA_CLAIM_PIPELINE_SLOT, 5, slots, job_key(job_id),
                    "sv2:pipeline:max_active_jobs", "pipeline:max_active_jobs", lease[0], job_id,
                    get_max_active_pipeline_jobs(), status, revision, lease[1],
                )
                if claimed == -1:
                    return False
                if claimed == 1:
                    logger.info("job_init: job %s claimed pipeline slot", job_id)
                    return True
            logger.info(
                "job_init: pipeline at capacity (%d/%d active jobs). Job %s waiting for available slot...",
                active_count, max_active, job_id,
            )
            await asyncio.sleep(2.0)
        return False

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

        current_status = stage_input.job_data.get("status", "")
        if _is_blocked_job_status(current_status):
            raise ValueError(
                f"Job {stage_input.job_id} is zombie (status={current_status.strip().lower()}) — skipping"
            )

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
        user_type = stage_input.job_data.get("download_type", "").strip().lower()

        detected_type = None
        if user_type == "video" or not user_type:
            detected_type = SourceType.VIDEO
            logger.info("job_init: job_id=%s using VIDEO workflow (download_type=%r)", job_id, user_type)
        elif user_type in ["playlist", "short_film"]:
            detected_type = SourceType(user_type)
            logger.info("job_init: job_id=%s user explicitly chose %s", job_id, user_type.upper())
        else:
            detected_type = SourceType.VIDEO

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
            if all_target_languages_final_concat_done(stage_input.job_data, require_files=True):
                logger.info("job_init: job %s already has every target-language final video — skipping slot wait", job_id)
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), job_id)
                return JobInitOutput(job_id=job_id, source_type=SourceType.VIDEO)

            if not await self._wait_and_claim_pipeline_slot(job_id, stage_input.job_data):
                raise ObsoleteRevision("job_init slot admission lost parent ownership")

            current_status = _parse_job_status(stage_input.job_data.get("status", "")) or JobStatus.PENDING
            if current_status != JobStatus.RUNNING:
                await self._blackboard.set_job_status_cas(job_id, current_status, JobStatus.RUNNING)
            fields = {
                "updated_at": datetime.now(tz=timezone.utc).isoformat(),
                "source_kind": "direct",
            }
            if profile_id is not None:
                fields["profile_id"] = profile_id
            await self._blackboard.set_job_fields(job_id, fields)
            return JobInitOutput(job_id=job_id, source_type=SourceType.VIDEO)

        else:
            logger.info("job_init: job_id=%s (%s) delegating to Watcher", job_id, detected_type.upper())
            await self._delegate_to_watcher(job_id, source_url, stage_input.job_data, detected_type.value)

            current_status = await self._blackboard.get_job_status(job_id)
            if current_status is None:
                await self._blackboard.set_job_fields(
                    job_id, {"status": JobStatus.PENDING.value}
                )
                current_status = JobStatus.PENDING

            if current_status != JobStatus.RUNNING:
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

        if voice_id:
            from sever.core.keys import playlist_source_key
            source_id = source_data.get("id", "")
            if source_id:
                await self._blackboard.redis_client.hset(playlist_source_key(source_id), "voice_id", voice_id)

    async def persist_done(self, output: JobInitOutput) -> None:
        await self._blackboard.set_job_fields(
            output.job_id,
            {
                "updated_at": datetime.now(tz=timezone.utc).isoformat(),
            },
        )

        if output.source_type == SourceType.VIDEO:
            job_fields = await self._blackboard.get_job_fields(output.job_id)
            await track("job.created", {
                "job_id": output.job_id,
                "source": "manual",
                "source_url": job_fields.get("source_url", ""),
                "target_platforms": job_fields.get("target_channels", ""),
                "profile_id": job_fields.get("render_profile_id"),
                "voice_id": job_fields.get("voice_id"),
                "voice_provider": job_fields.get("voice_provider"),
            })

    async def persist_failed(self, error: Exception) -> None:
        pass

    @staticmethod
    def _job_wants_subtitle_erase(
        job_fields: dict[str, str], render_config: dict[str, Any]
    ) -> bool:
        wants = bool(render_config.get("remove_sub", True))
        raw_targets = job_fields.get("target_channels") or ""
        try:
            targets = json.loads(raw_targets) if isinstance(raw_targets, str) else raw_targets
        except (json.JSONDecodeError, TypeError):
            targets = []
        if isinstance(targets, list):
            flags = [
                bool(target.get("remove_sub"))
                for target in targets
                if isinstance(target, dict) and "remove_sub" in target
            ]
            if flags:
                wants = any(flags)
        return wants

    async def _ensure_once_subtitle_erase(self, job_id: str, job_fields: dict[str, str], video_path: str) -> str:
        return await ensure_once_subtitle_erase(self._blackboard, job_id, job_fields, video_path)

    async def emit_next(self, output: JobInitOutput) -> None:
        """Smart Routing: Định tuyến job video tới stage phù hợp nhất."""
        if output.source_type == SourceType.VIDEO:
            await self._route_video_job(output.job_id)
        else:
            logger.info("job_init: job_id=%s (%s) finished dispatcher role", output.job_id, output.source_type)

    async def _route_video_job(self, job_id: str) -> None:
        """Smart Routing: Tái sử dụng tối đa artifacts đã có, chỉ chạy lại phần cần thiết."""
        job_fields = await self._blackboard.get_job_fields(job_id)
        if not job_fields:
            logger.error("job_init smart_routing: job %s not found in Redis", job_id)
            await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), job_id)
            return

        target_languages = normalize_target_languages(job_fields)

        # 1. Every target-language final video is complete -> publish or completed.
        # Never make this decision from the base/vi fields alone: a suffix language
        # may still be rendering, and marking the job completed removes it from
        # jobs:active, which hides it from recovery permanently.
        if all_target_languages_final_concat_done(job_fields, require_files=True):
            await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), job_id)
            missing_publish = missing_publish_languages(job_fields)
            if missing_publish:
                await self._blackboard.set_job_fields(
                    job_id,
                    {
                        lang_field("publish_state", language): StageState.RETRY_SCHEDULED.value
                        for language in missing_publish
                    },
                )
                for language in missing_publish:
                    await self._queue_consumer.enqueue(
                        "queue:publish",
                        build_queue_payload_for_stage(
                            "publish", job_id=job_id, language=language
                        ),
                    )
                logger.info(
                    "job_init smart_routing: job %s all finals done -> queue:publish for %s",
                    job_id, missing_publish,
                )
            else:
                await self._blackboard.set_job_fields(job_id, {"status": JobStatus.COMPLETED.value})
                logger.info("job_init smart_routing: job %s already fully completed", job_id)
            return

        # 2. Metadata chưa xong hoặc thiếu tiêu đề -> metadata
        meta_state = job_fields.get("metadata_state")
        title = job_fields.get("title")
        if meta_state != StageState.DONE.value or not title:
            item = {"job_id": job_id, "item_id": job_id}
            await self._queue_consumer.enqueue("queue:metadata:priority", item)
            logger.info("job_init smart_routing: job %s -> queue:metadata:priority", job_id)
            return

        # 3. File video gốc chưa tải xong hoặc không tồn tại trên đĩa -> download
        video_path = job_fields.get("video_path", "")
        vocals_path = job_fields.get("vocals_path", "")
        has_video = (video_path and Path(video_path).exists()) or (vocals_path and Path(vocals_path).exists())
        dl_state = job_fields.get("download_state")
        if not has_video or dl_state != StageState.DONE.value:
            await self._blackboard.set_job_fields(job_id, {"download_state": StageState.RETRY_SCHEDULED.value})
            await self._queue_consumer.enqueue("queue:download", {"job_id": job_id, "item_id": job_id})
            logger.info("job_init smart_routing: job %s source video missing -> queue:download", job_id)
            return

        # 3.5. One-pass source subtitle erase (shared by all languages).
        video_path = await self._ensure_once_subtitle_erase(job_id, job_fields, video_path)

        # 4. Watermark chưa xong -> watermark
        wm_state = job_fields.get("watermark_state")
        if wm_state != StageState.DONE.value:
            await self._blackboard.set_job_fields(job_id, {"watermark_state": StageState.RETRY_SCHEDULED.value})
            await self._queue_consumer.enqueue("queue:watermark", {"job_id": job_id, "item_id": job_id})
            logger.info("job_init smart_routing: job %s -> queue:watermark", job_id)
            return

        # 5. Audio chunks chưa tách xong hoặc num_chunks chưa có -> audio_chunk
        total_chunks_raw = job_fields.get("num_chunks") or job_fields.get("total_chunks")
        num_chunks = int(total_chunks_raw) if total_chunks_raw and str(total_chunks_raw).isdigit() else 0
        ac_state = job_fields.get("audio_chunk_state")
        if ac_state != StageState.DONE.value or num_chunks <= 0:
            cached_reusable = False
            if num_chunks > 0:
                cached_reusable, _ = await cached_audio_chunks_state(
                    self._blackboard.redis_client, job_id, job_fields
                )
            if cached_reusable:
                logger.warning(
                    "job_init smart_routing: reusing %d cached audio chunks for job %s (audio_chunk_state=%s)",
                    num_chunks, job_id, ac_state,
                )
                await self._blackboard.set_job_fields(
                    job_id, {"audio_chunk_state": StageState.DONE.value}
                )
            else:
                await self._blackboard.set_job_fields(job_id, {"audio_chunk_state": StageState.RETRY_SCHEDULED.value})
                await self._queue_consumer.enqueue("queue:audio_chunk", {"job_id": job_id, "item_id": job_id})
                logger.info("job_init smart_routing: job %s -> queue:audio_chunk", job_id)
                return

        # 6. Dịch thuật chưa xong -> kiểm tra STT vs Translate
        trans_state = job_fields.get("translate_state")
        if trans_state != StageState.DONE.value:
            missing_stt_chunks = []
            for i in range(num_chunks):
                cdata = await self._blackboard.get_chunk_fields(job_id, i)
                c_stt = cdata.get("stt_state")
                c_segs = cdata.get("segments")
                if c_stt != StageState.DONE.value or not c_segs or c_segs == "[]":
                    missing_stt_chunks.append(i)

            if missing_stt_chunks:
                for ci in missing_stt_chunks:
                    await self._blackboard.set_chunk_fields(job_id, ci, {"stt_state": StageState.RETRY_SCHEDULED.value})
                    await self._queue_consumer.enqueue("queue:stt", {
                        "job_id": job_id,
                        "chunk_index": ci,
                        "item_id": f"job:{job_id}:chunk:{ci}",
                    })
                logger.info("job_init smart_routing: job %s pushed %d chunks to queue:stt", job_id, len(missing_stt_chunks))
                return

            await self._blackboard.set_job_fields(job_id, {"translate_state": StageState.RETRY_SCHEDULED.value})
            for language in target_languages:
                await self._queue_consumer.enqueue("queue:translate", {
                    "job_id": job_id,
                    "item_id": job_id,
                    "language": language,
                })
            logger.info("job_init smart_routing: job %s all STT done -> queue:translate", job_id)
            return

        # 7. Dịch thuật ĐÃ XONG -> chỉ route những language chưa có final video.
        missing_final = missing_final_concat_languages(job_fields)
        if missing_final:
            await self._route_missing_language_finals(job_id, num_chunks, missing_final)
        else:
            logger.info("job_init smart_routing: job %s every target-language final is already complete", job_id)

    async def _route_missing_language_finals(
        self,
        job_id: str,
        num_chunks: int,
        missing_languages: list[str],
    ) -> None:
        """Queue only the missing per-language overlay/final work."""
        result = await route_missing_language_finals_shared(
            self._blackboard,
            self._queue_consumer.enqueue,
            job_id,
            num_chunks,
            missing_languages,
        )
        logger.info(
            "job_init smart_routing: job %s missing languages=%s -> final=%s overlay_chunks=%d translate=%s",
            job_id,
            missing_languages,
            result["final"],
            result["overlay_chunks"],
            result["translate"],
        )


async def _skip_once_subtitle_erase(blackboard, job_id: str, reason: str) -> None:
    logger.info("job_init: one-pass subtitle erase skipped for %s (%s)", job_id, reason)
    await blackboard.set_job_fields(job_id, {
        "subtitle_erase_done": "false",
        "subtitle_erase_skipped": "true",
        "subtitle_erase_reason": reason,
        "subtitle_erase_fp": "",
    })

async def ensure_once_subtitle_erase(
    blackboard, job_id: str, job_fields: dict[str, str], video_path: str
) -> str:
    """Erase source subtitles once, before chunking. Never fail the job."""
    if job_fields.get("subtitle_policy") in {"boxblur", "keep"}:
        original = job_fields.get("subtitle_erase_original_path") or video_path
        if not original or not Path(original).is_file():
            raise RuntimeError("Subtitle policy requires the original source video")
        await blackboard.set_job_fields(job_id, {
            "video_path": original,
            "subtitle_source_path": original,
            "subtitle_erase_done": "false",
            "subtitle_erase_skipped": "true",
            "subtitle_erase_reason": "render_policy",
        })
        return original

    if job_fields.get("subtitle_erase_done") == "true":
        erased = job_fields.get("subtitle_erase_path", "")
        if erased and Path(erased).exists():
            return erased
        original = job_fields.get("subtitle_erase_original_path") or video_path
        if original and Path(original).exists():
            await blackboard.set_job_fields(job_id, {
                "video_path": original,
                "subtitle_erase_done": "false",
                "subtitle_erase_skipped": "false",
                "subtitle_erase_fp": "",
                "subtitle_erase_path": "",
            })
            video_path = original
        else:
            return video_path

    # Existing chunks still refer to the old source. Do not mark them erased;
    # their per-chunk subtitle fallback remains responsible for cleanup.
    if job_fields.get("audio_chunk_state") == StageState.DONE.value:
        return video_path
    if (job_fields.get("subtitle_erase_skipped") == "true"
            and job_fields.get("subtitle_erase_reason") in {"remove_sub_disabled", "erase_once_disabled"}):
        return video_path
    if not video_path or not Path(video_path).exists():
        return video_path

    render_config = await get_render_config(str(job_fields.get("render_profile_id") or "0"))
    render_config["target_aspect_ratio"] = "original"
    subtitle_config = render_config.get("subtitle")
    if not isinstance(subtitle_config, dict):
        subtitle_config = {}
    if not JobInitWorker._job_wants_subtitle_erase(job_fields, render_config):
        await _skip_once_subtitle_erase(blackboard, job_id, "remove_sub_disabled")
        return video_path
    if not bool(subtitle_config.get("erase_once", True)):
        await _skip_once_subtitle_erase(blackboard, job_id, "erase_once_disabled")
        return video_path
    # Khi dùng FFmpeg native boxblur/delogo (mặc định), bỏ qua bước OpenCV Telea 1-pass trên CPU
    # để không làm tắc download_worker với video dài; toàn bộ vùng sub sẽ được boxblur song song ở overlay_chunk.
    inpaint_engine = str(render_config.get("inpaint_engine") or "boxblur").lower()
    if inpaint_engine != "telea":
        await _skip_once_subtitle_erase(blackboard, job_id, f"native_{inpaint_engine}_per_chunk")
        return video_path

    renderer = OverlayRenderService()
    config_for_clip = dict(render_config)
    try:
        src_w, src_h = await renderer._ffmpeg.get_dimensions(video_path)
    except Exception:
        src_w, src_h = 0, 0
    if src_w > 0 and src_h > 0:
        config_for_clip["_source_w"] = src_w
        config_for_clip["_source_h"] = src_h

    try:
        vote = await WatermarkVisionService().vote_once_regions(
            video_path=video_path,
            frame_count=int(subtitle_config.get("guard_frames") or 6),
            guard_y_ratio=float(subtitle_config.get("guard_y_tolerance_ratio") or 0.03),
            guard_h_ratio=float(subtitle_config.get("guard_h_tolerance_ratio") or 0.25),
        )
    except Exception as exc:
        logger.warning("job_init: once-subtitle detection failed for %s: %s", job_id, exc)
        vote = {"stable": False, "regions": [], "reason": "detector_error"}

    regions = vote.get("regions") or []
    if not vote.get("stable") or not regions:
        await _skip_once_subtitle_erase(blackboard, job_id, str(vote.get("reason") or "no_stable_band"))
        return video_path

    source_path = Path(video_path)
    source_stat = source_path.stat()
    cfg_repr = json.dumps(config_for_clip, sort_keys=True, default=str)
    raw_fp = "|".join([
        str(source_path),
        str(source_stat.st_mtime_ns),
        str(source_stat.st_size),
        cfg_repr,
        json.dumps(vote.get("band"), sort_keys=True),
    ])
    fingerprint = hashlib.sha256(raw_fp.encode("utf-8")).hexdigest()

    erased_path = source_path.with_name(
        f".{source_path.stem}.suberase.{uuid.uuid4().hex}.mp4"
    )
    temp_path = erased_path.with_name(f".{erased_path.stem}.tmp.mp4")
    try:
        ok = await renderer._inpaint_video_with_telea(
            source_video=video_path,
            regions=regions,
            output_path=str(temp_path),
            render_config=config_for_clip,
        )
        if ok is None:
            await _skip_once_subtitle_erase(blackboard, job_id, "no_visible_regions")
            return video_path
        if not ok or not temp_path.exists() or temp_path.stat().st_size <= 1024 * 1024:
            raise RuntimeError("inpaint produced no usable file")
        os.replace(temp_path, erased_path)
        erased_path.with_name(f"{erased_path.name}.fp").write_text(
            fingerprint, encoding="utf-8"
        )
    except asyncio.CancelledError:
        temp_path.unlink(missing_ok=True)
        erased_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        erased_path.unlink(missing_ok=True)
        await _skip_once_subtitle_erase(blackboard, job_id, f"inpaint_error:{exc}")
        return video_path

    await blackboard.set_job_fields(job_id, {
        "video_path": str(erased_path),
        "subtitle_erase_done": "true",
        "subtitle_erase_skipped": "false",
        "subtitle_erase_reason": "",
        "subtitle_erase_fp": fingerprint,
        "subtitle_erase_path": str(erased_path),
        "subtitle_erase_original_path": video_path,
    })
    logger.info(
        "job_init: one-pass subtitle erase done for %s band=%s -> %s",
        job_id, vote.get("band"), erased_path,
    )
    return str(erased_path)
