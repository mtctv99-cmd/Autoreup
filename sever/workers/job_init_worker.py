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
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sever.config.static import (
    get_backpressure_chunk_threshold,
    get_max_active_pipeline_jobs,
    get_pipeline_job_timeout,
)
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.keys import pipeline_active_jobs_key
from sever.core.stage_worker_base import StageWorkerBase
from sever.core.url_utils import SourceType
from sever.services.bilibili_source_service import BilibiliSourceService
from sever.services.bilibili_service import BilibiliService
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
        try:
            val = await self._blackboard.redis_client.get("sv2:pipeline:max_active_jobs")
            if val:
                return max(1, int(val.decode() if isinstance(val, bytes) else val))
        except Exception:
            pass
        try:
            val = await self._blackboard.redis_client.get("pipeline:max_active_jobs")
            if val:
                return max(1, int(val.decode() if isinstance(val, bytes) else val))
        except Exception:
            pass
        return get_max_active_pipeline_jobs()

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
        # ponytail: active job count uses Redis set with self-healing prune; upgrade to distributed semaphore if worker scales > 1
        members = await self._blackboard.redis_client.smembers(pipeline_active_jobs_key())
        if not members:
            return 0
        active_count = 0
        now = datetime.now(tz=timezone.utc)
        timeout_seconds = await self._get_job_timeout_seconds()
        for m in members:
            jid = m.decode() if isinstance(m, bytes) else str(m)
            job_fields = await self._blackboard.get_job_fields(jid)
            if not job_fields:
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), jid)
                continue
            status = job_fields.get("status", "").strip().lower()
            if status not in ("running", "waiting_retry", "pending"):
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), jid)
                continue

            final_video = job_fields.get("final_video_path")
            if final_video and Path(str(final_video)).exists():
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), jid)
                continue

            target_langs_raw = job_fields.get("target_languages")
            try:
                target_langs = json.loads(target_langs_raw) if target_langs_raw else ["vi"]
            except Exception:
                target_langs = ["vi"]
            all_fc_done = True
            for l in target_langs:
                field = f"final_concat_state:{l}" if l != "vi" else "final_concat_state"
                if job_fields.get(field) != StageState.DONE.value:
                    all_fc_done = False
                    break
            if all_fc_done:
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), jid)
                continue

            # Stale pipeline slot protection: if a job has been inactive beyond timeout
            # and has zero active inflight claims, release its slot to avoid 10/10 capacity deadlock.
            updated_str = job_fields.get("updated_at") or job_fields.get("created_at")
            if updated_str:
                try:
                    dt = datetime.fromisoformat(updated_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age = (now - dt).total_seconds()
                    if age > timeout_seconds:
                        has_inflight = False
                        try:
                            inflight = await self._blackboard.redis_client.keys(f"inflight:*:{jid}*")
                            has_inflight = bool(inflight)
                        except Exception:
                            has_inflight = False
                        if not has_inflight or age > timeout_seconds * 2:
                            logger.warning(
                                "job_init: released stale pipeline slot for inactive job %s (idle for %.0fs, timeout=%ds)",
                                jid, age, timeout_seconds,
                            )
                            await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), jid)
                            continue
                except Exception:
                    pass

            active_count += 1
        return active_count

    async def _wait_and_claim_pipeline_slot(self, job_id: str) -> None:
        max_active = await self._get_max_active_jobs()
        while getattr(self, "_running", True):
            active_count = await self._count_active_pipeline_jobs()
            if active_count < max_active:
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
                break
            logger.info(
                "job_init: pipeline at capacity (%d/%d active jobs). Job %s waiting for available slot...",
                active_count, max_active, job_id,
            )
            await asyncio.sleep(2.0)
        await self._blackboard.redis_client.sadd(pipeline_active_jobs_key(), job_id)
        logger.info("job_init: job %s claimed pipeline slot (active count: %d/%d)", job_id, active_count + 1, max_active)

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
            final_video = stage_input.job_data.get("final_video_path", "")
            fc_done = stage_input.job_data.get("final_concat_state") == StageState.DONE.value
            if fc_done and final_video and Path(final_video).exists():
                logger.info("job_init: job %s already has final video rendered — skipping slot wait", job_id)
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), job_id)
                return JobInitOutput(job_id=job_id, source_type=SourceType.VIDEO)

            await self._wait_and_claim_pipeline_slot(job_id)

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

        try:
            target_languages = json.loads(job_fields.get("target_languages") or '["vi"]')
        except (TypeError, ValueError):
            target_languages = ["vi"]
        if not target_languages:
            target_languages = ["vi"]

        # 1. Video đã hoàn tất render -> publish hoặc mark completed
        final_video = job_fields.get("final_video_path", "")
        fc_done = job_fields.get("final_concat_state") == StageState.DONE.value
        if fc_done and final_video and Path(final_video).exists():
            await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), job_id)
            pub_state = job_fields.get("publish_state")
            if pub_state != StageState.DONE.value:
                await self._blackboard.set_job_fields(job_id, {"publish_state": StageState.RETRY_SCHEDULED.value})
                await self._queue_consumer.enqueue("queue:publish", {"job_id": job_id, "item_id": job_id})
                logger.info("job_init smart_routing: job %s final video exists -> queue:publish", job_id)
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

        # 7. Dịch thuật ĐÃ XONG -> kiểm tra Overlay Chunk & TTS
        all_overlay_done = True
        missing_overlay_chunks = []
        for i in range(num_chunks):
            cdata = await self._blackboard.get_chunk_fields(job_id, i)
            c_oc = cdata.get("overlay_chunk_state")
            c_path = cdata.get("overlay_chunk_path")
            if c_oc != StageState.DONE.value or not (c_path and Path(c_path).exists()):
                all_overlay_done = False
                missing_overlay_chunks.append(i)

        if all_overlay_done:
            await self._blackboard.set_job_fields(job_id, {"final_concat_state": StageState.RETRY_SCHEDULED.value})
            for language in target_languages:
                await self._queue_consumer.enqueue("queue:final_concat", {
                    "job_id": job_id,
                    "item_id": job_id,
                    "language": language,
                })
            logger.info("job_init smart_routing: job %s all overlay chunks done -> queue:final_concat", job_id)
            return

        # 8. Chunks cần render overlay (hoặc do thay đổi zoom/profile/voice)
        pushed_direct_overlay = 0
        chunks_needing_tts = []
        for ci in missing_overlay_chunks:
            cdata = await self._blackboard.get_chunk_fields(job_id, ci)
            total_segs = int(cdata.get("total_segments") or 0)
            tts_ready = True
            for si in range(total_segs):
                sdata = await self._blackboard.get_segment_fields(job_id, ci, si)
                if sdata.get("tts_state") != StageState.DONE.value or not (sdata.get("audio_path") and Path(sdata.get("audio_path", "")).exists()):
                    tts_ready = False
                    break
            if tts_ready and total_segs > 0:
                await self._blackboard.set_chunk_fields(job_id, ci, {"overlay_chunk_state": StageState.RETRY_SCHEDULED.value})
                for language in target_languages:
                    await self._queue_consumer.enqueue("queue:overlay_chunk", {
                        "job_id": job_id,
                        "chunk_index": ci,
                        "item_id": f"job:{job_id}:chunk:{ci}",
                        "language": language,
                    })
                pushed_direct_overlay += 1
            else:
                chunks_needing_tts.append(ci)

        if chunks_needing_tts:
            await self._blackboard.set_job_fields(job_id, {"translate_state": StageState.RETRY_SCHEDULED.value})
            for language in target_languages:
                await self._queue_consumer.enqueue("queue:translate", {
                    "job_id": job_id,
                    "item_id": job_id,
                    "language": language,
                })
            logger.info(
                "job_init smart_routing: job %s pushed to queue:translate to re-emit TTS for %d chunks (direct overlay: %d)",
                job_id, len(chunks_needing_tts), pushed_direct_overlay,
            )
        else:
            logger.info(
                "job_init smart_routing: job %s all TTS ready, pushed %d chunks to queue:overlay_chunk",
                job_id, pushed_direct_overlay,
            )
