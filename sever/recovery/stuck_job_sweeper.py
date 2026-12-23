"""Bounded reconciliation for jobs stuck outside ``jobs:active``.

The pipeline deliberately removes terminal statuses (including ``uploading``)
from ``jobs:active``.  Legacy multi-language jobs can therefore lose the only
index the active-only recovery reconciler scans.  This module walks the
authoritative ``jobs:all`` set, caps the work per cycle, and only performs
idempotent, language-scoped recovery actions.  It never blind-retries an
uncertain upload.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sever.core.contracts import (
    all_target_languages_published,
    missing_final_concat_languages,
    missing_publish_languages,
)
from sever.core.enums import JobStatus, StageState
from sever.core.keys import lang_field
from sever.core.language_routing import route_missing_language_finals
from sever.core.stage_readiness import (
    build_queue_payload_for_stage,
    check_stage_readiness,
)

logger = logging.getLogger(__name__)

_SWEEP_STATUSES = {
    JobStatus.RUNNING.value,
    JobStatus.UPLOADING.value,
    JobStatus.READY_FOR_UPLOAD.value,
}
_SWEEP_LOCK_TTL_SECONDS = 1800
_FRESH_JOB_SECONDS = 600
_DEFAULT_MAX_OVERLAY_BACKLOG = 350


def _parse_updated_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _parse_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


def _manifest_summary(
    upload_queue_base: Path,
    job_id: str,
    job_fields: dict[str, str],
) -> dict[str, Any]:
    manifests: dict[str, str] = {}
    for status in ("pending", "uploading", "done", "failed"):
        for path in upload_queue_base.glob(f"*/{status}/*/manifest.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if str(manifest.get("job_id") or "") != job_id:
                continue
            channel = str(manifest.get("channel_id") or path.parents[2].name)
            manifests[channel] = status

    expected = set(_parse_list(job_fields.get("target_channels")))
    expected -= set(_parse_list(job_fields.get("publish_skipped_channels")))
    expected.update(manifests)
    done = sum(manifests.get(channel) == "done" for channel in expected)
    uploading = sum(manifests.get(channel) == "uploading" for channel in expected)
    pending = sum(manifests.get(channel) == "pending" for channel in expected)
    failed = sum(manifests.get(channel) == "failed" for channel in expected)
    in_progress = any(
        manifests.get(channel) in (None, "pending", "uploading")
        for channel in expected
    )
    return {
        "total": len(expected),
        "done": done,
        "uploading": uploading,
        "pending": pending,
        "failed": failed,
        "in_progress": in_progress,
        "manifests": manifests,
    }


async def _parent_allows_recovery(blackboard, job_id: str) -> bool:
    """Fresh fail-closed precheck; callers still need drained hold changes."""
    try:
        fields = await blackboard.get_job_fields(job_id)
    except Exception as exc:
        logger.warning("stuck sweep parent read failed: job_id=%s error_type=%s",
                       job_id, type(exc).__name__)
        return False
    return bool(fields) and fields.get("recovery_terminal") != "true"


async def _bridge_to_uploaded(blackboard, job_id: str) -> bool:
    if not await _parent_allows_recovery(blackboard, job_id):
        return False
    current = await blackboard.get_job_status(job_id)
    if current is None:
        return False
    if current == JobStatus.UPLOADED:
        return True
    if current == JobStatus.READY_FOR_UPLOAD:
        if not await _parent_allows_recovery(blackboard, job_id):
            return False
        if not await blackboard.set_job_status(
            job_id, JobStatus.READY_FOR_UPLOAD, JobStatus.UPLOADING
        ):
            return False
        current = JobStatus.UPLOADING
    if current == JobStatus.UPLOADING:
        if not await _parent_allows_recovery(blackboard, job_id):
            return False
        return bool(
            await blackboard.set_job_status(
                job_id, JobStatus.UPLOADING, JobStatus.UPLOADED
            )
        )
    return False


async def _enqueue(blackboard, queue_name: str, payload: dict[str, Any]) -> Any:
    if not await _parent_allows_recovery(blackboard, str(payload.get("job_id") or "")):
        return None
    stage = queue_name.removeprefix("queue:")
    return await blackboard.enqueue_stage_item(stage, payload)


async def _enqueue_ready_publishes(
    blackboard,
    job_id: str,
    languages: list[str],
) -> bool:
    """Admit only lanes whose own final DONE/file readiness is current."""
    queued = False
    for language in languages:
        readiness_stage = "publish" if language == "vi" else f"publish:{language}"
        readiness = await check_stage_readiness(
            blackboard,
            job_id,
            readiness_stage,
        )
        if not readiness.ready:
            continue
        # Readiness may have taken a hold; do not mutate state or enqueue after it.
        if not await _parent_allows_recovery(blackboard, job_id):
            return queued
        current = await blackboard.get_job_fields(job_id)
        if not current or current.get("recovery_terminal") == "true":
            return queued
        publish_state = current.get(lang_field("publish_state", language)) or ""
        if publish_state not in (
            "",
            StageState.PENDING.value,
            StageState.FAILED.value,
            StageState.RETRY_SCHEDULED.value,
        ):
            continue
        final_state_field = lang_field("final_concat_state", language)
        final_path_field = lang_field("final_video_path", language)
        final_path = current.get(final_path_field) or ""
        if (
            current.get(final_state_field) != StageState.DONE.value
            or not final_path
            or not Path(final_path).is_file()
        ):
            continue
        payload = build_queue_payload_for_stage(
            "publish",
            job_id=job_id,
            language=language,
        )
        # State, prerequisites and lease exclusion share the queue commit; a
        # worker claiming immediately afterwards must keep its RUNNING/DONE.
        if await blackboard.schedule_stage_recovery(
            job_id,
            readiness_stage,
            StageState(publish_state) if publish_state else None,
            payload=payload,
            expected_fields={
                final_state_field: StageState.DONE.value,
                final_path_field: final_path,
            },
            automatic_parent=True,
        ):
            queued = True
    return queued


async def _reconcile_running(
    blackboard,
    job_id: str,
    job_fields: dict[str, str],
    *,
    allow_requeue: bool,
) -> str:
    if not await _parent_allows_recovery(blackboard, job_id):
        return "skipped"
    missing_final = missing_final_concat_languages(job_fields)
    missing_publish = missing_publish_languages(job_fields)
    if not missing_final and not missing_publish:
        if all_target_languages_published(job_fields):
            if not await _parent_allows_recovery(blackboard, job_id):
                return "skipped"
            await blackboard.set_job_fields(
                job_id, {"status": JobStatus.COMPLETED.value}
            )
            return "completed"
        return "skipped"
    if not allow_requeue:
        return "skipped"

    if not await blackboard.job_is_active(job_id):
        if not await _parent_allows_recovery(blackboard, job_id):
            return "skipped"
        await blackboard.add_job_to_active(job_id)

    prerequisites_done = all(
        job_fields.get(f"{stage}_state") == "done"
        for stage in ("metadata", "download", "watermark", "audio_chunk", "translate")
    )
    routed_missing_final = False
    if missing_final:
        num_chunks = int(job_fields.get("num_chunks") or 0)
        if prerequisites_done and num_chunks > 0:
            await route_missing_language_finals(
                blackboard,
                lambda queue_name, payload: _enqueue(blackboard, queue_name, payload),
                job_id,
                num_chunks,
                missing_final,
            )
            routed_missing_final = True

    queued_publish = await _enqueue_ready_publishes(
        blackboard,
        job_id,
        missing_publish,
    )
    if routed_missing_final or queued_publish:
        return "requeued"
    if missing_final:
        return "reactivated"
    return "skipped"


async def _reconcile_upload(
    blackboard,
    job_id: str,
    job_fields: dict[str, str],
    upload_queue_base: Path,
    *,
    allow_requeue: bool,
) -> str:
    if not await _parent_allows_recovery(blackboard, job_id):
        return "skipped"
    summary = _manifest_summary(upload_queue_base, job_id, job_fields)
    missing_final = missing_final_concat_languages(job_fields)
    missing_publish = missing_publish_languages(job_fields)
    if (
        summary["total"] > 0
        and summary["done"] == summary["total"]
        and not missing_final
        and not missing_publish
    ):
        return "uploaded" if await _bridge_to_uploaded(blackboard, job_id) else "skipped"

    manifests = summary["manifests"]
    if any(status != "done" for status in manifests.values()):
        # A pending/uploading/failed manifest means an upload is already in
        # flight or needs an operator.  Retrying here can duplicate a post.
        return "skipped"

    if not missing_final and not missing_publish:
        return "skipped"

    upload_state = str(job_fields.get("upload_state") or "").strip().lower()
    if not manifests and upload_state not in ("", "queued", "partial"):
        return "skipped"
    if not allow_requeue:
        return "skipped"

    # All existing manifests are done (or there are none), and at least one
    # language still needs render/publish.  No upload is in flight; reactivate
    # the pipeline work without touching the completed language manifests.
    if not await _parent_allows_recovery(blackboard, job_id):
        return "skipped"
    await blackboard.reactivate_job_for_retry(job_id)
    if missing_final:
        num_chunks = int(job_fields.get("num_chunks") or 0)
        if num_chunks > 0:
            await route_missing_language_finals(
                blackboard,
                lambda queue_name, payload: _enqueue(blackboard, queue_name, payload),
                job_id,
                num_chunks,
                missing_final,
            )
    queued_publish = await _enqueue_ready_publishes(
        blackboard,
        job_id,
        missing_publish,
    )
    if queued_publish or (missing_final and int(job_fields.get("num_chunks") or 0) > 0):
        return "requeued"
    return "requeued"


async def reconcile_stuck_jobs(
    blackboard,
    *,
    max_jobs: int = 20,
    max_overlay_backlog: int = _DEFAULT_MAX_OVERLAY_BACKLOG,
    upload_queue_base: str | Path = "data/upload_queue",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one bounded sweep over authoritative jobs.

    Only ``running``, ``uploading`` and ``ready_for_upload`` jobs are inspected.
    Every action is guarded by a per-job lock and a conservative upload policy.
    """
    counts: dict[str, Any] = {
        "scanned": 0,
        "jobs": 0,
        "reactivated": 0,
        "requeued": 0,
        "completed": 0,
        "uploaded": 0,
        "skipped": 0,
        "errors": 0,
    }
    try:
        all_job_ids = await blackboard.get_all_job_ids()
    except Exception as exc:
        logger.warning("stuck_job_sweeper: jobs:all unavailable: %s", exc)
        return counts

    now_dt = now or datetime.now(timezone.utc)
    base = Path(upload_queue_base)
    try:
        overlay_backlog = int(
            await blackboard.redis_client.llen("queue:overlay_chunk") or 0
        )
    except Exception:
        overlay_backlog = 0
    allow_requeue = overlay_backlog < max_overlay_backlog
    counts["overlay_backlog"] = overlay_backlog

    for job_id in sorted(all_job_ids):
        if counts["jobs"] >= max_jobs:
            break
        counts["scanned"] += 1
        try:
            job_fields = await blackboard.get_job_fields(job_id)
            if not job_fields or job_fields.get("recovery_terminal") == "true":
                continue
            status = str(job_fields.get("status") or "").strip().lower()
            if status not in _SWEEP_STATUSES:
                continue

            updated = _parse_updated_at(
                job_fields.get("updated_at") or job_fields.get("created_at")
            )
            if (
                status == JobStatus.RUNNING.value
                and updated is not None
                and (now_dt - updated).total_seconds() < _FRESH_JOB_SECONDS
            ):
                continue

            lock = await blackboard.redis_client.set(
                f"stuck:sweep:{job_id}",
                "1",
                nx=True,
                ex=_SWEEP_LOCK_TTL_SECONDS,
            )
            if not lock:
                continue

            counts["jobs"] += 1
            if status == JobStatus.RUNNING.value:
                outcome = await _reconcile_running(
                    blackboard, job_id, job_fields, allow_requeue=allow_requeue
                )
            else:
                outcome = await _reconcile_upload(
                    blackboard,
                    job_id,
                    job_fields,
                    base,
                    allow_requeue=allow_requeue,
                )
            if outcome in counts:
                counts[outcome] += 1
            elif outcome != "skipped":
                counts["requeued"] += 1
        except Exception as exc:
            counts["errors"] += 1
            logger.warning(
                "stuck_job_sweeper: job %s reconcile failed: %s",
                job_id,
                exc,
                exc_info=True,
            )

    return counts
