"""PipelineObserverWorker — read-only pipeline monitor.

Scans Redis for worker heartbeat timeouts, queue depths, stuck jobs,
and failed/stuck segments.  Emits alert events via the EventEmitter
and stores alerts in Redis for frontend consumption.

Critical invariant: this worker MUST NOT call ``redis.rpush``, ``redis.lpush``,
or ``redis.lmove`` on any ``queue:*`` key, and MUST NOT call ``redis.hset`` on
any ``job:*`` or ``segment:*`` key for state fields.

Usage::

    import redis.asyncio as aioredis
    from sever.core.event_emitter import EventEmitter
    from sever.observer.observer_worker import PipelineObserverWorker

    redis_client = aioredis.from_url("redis://localhost:6379")
    emitter = EventEmitter(redis_client)
    worker = PipelineObserverWorker(redis=redis_client, event_emitter=emitter)
    await worker.start()
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List

import redis.asyncio as aioredis

from sever.config.static import get_observer_cleanup_enabled
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import PIPELINE_STAGES
from sever.core.enums import JobStatus
from sever.core.event_emitter import EventEmitter
from sever.core.events import PipelineEvent
from sever.core.keys import inflight_key, metrics_key, queue_key, worker_id_from_key, worker_key_pattern
from sever.core.worker_runtime import WorkerRuntimeBase

logger = logging.getLogger(__name__)

# Redis key for storing active alerts (readable by frontend)
_ALERTS_KEY = "observer:alerts"
# Thresholds are config-driven via sever.config.static getters; the worker
# no longer hardcodes alert counts or cooldowns.
_DEFERRAL_KEY_PREFIX = "observer:deferral:"
_FAILED_JOB_CLEANUP_AGE_SECONDS = 86400  # 24 hours (1 day)
_STATUS_CLEANUP_AGE_SECONDS: dict[str, float] = {
    "cancelled": 3600,       # 1 hour after cancel
    "uploaded": 7200,        # 2 hours after upload
    "completed": 7200,       # 2 hours after completion
    "failed": 86400,         # 24 hours for inspection/triage
    "upload_failed": 86400,  # 24 hours
}

# Consumer group / consumer name for the event stream.
_CONSUMER_GROUP = "observer-group"
_CONSUMER_NAME = "observer-1"
_STREAM_KEY = "events:pipeline"


def _is_safe_job_output_dir(path: Path) -> bool:
    """Safety check to ensure path is a dedicated job output directory before deleting."""
    try:
        resolved = path.resolve()
        if len(resolved.parts) < 3:
            return False
        if resolved in {Path("/"), Path.home(), Path.cwd()}:
            return False
        from sever.config.static import get_output_dir, get_spillover_dir
        allowed_roots = [
            Path(get_output_dir()).resolve(),
            Path(get_spillover_dir()).resolve(),
            Path("/media/reup/output1").resolve(),
            Path("/media/reup/output2").resolve(),
        ]
        tempdir = Path(tempfile.gettempdir()).resolve()
        return any(resolved.is_relative_to(r) for r in allowed_roots) or resolved.is_relative_to(Path("/tmp").resolve()) or resolved.is_relative_to(tempdir)
    except Exception:
        return False


def compute_stuck_timeout(job_fields: dict[str, str]) -> float:
    """Compute dynamic stuck job timeout based on video duration and workload.

    Baseline: 3600 seconds (1 hour).
    Dynamically scales with:
      - Video duration: max(3600, duration * 3.0)
      - Segment workload: max(3600, render_total_segments * 15)
    """
    from sever.config.static import get_observer_stuck_timeout_seconds

    timeout = float(get_observer_stuck_timeout_seconds())

    duration_val = job_fields.get("duration")
    if duration_val:
        try:
            dur = float(duration_val)
            if dur > 0:
                timeout = max(timeout, dur * 3.0)
        except (ValueError, TypeError):
            pass

    segments_val = job_fields.get("render_total_segments")
    if segments_val:
        try:
            segs = int(segments_val)
            if segs > 0:
                timeout = max(timeout, float(segs * 15))
        except (ValueError, TypeError):
            pass

    return timeout


class PipelineObserverWorker(WorkerRuntimeBase):
    """Read-only pipeline monitor that emits alert events.

    Inherits lifecycle management (start/stop/graceful_shutdown) from
    :class:`~sever.core.worker_runtime.WorkerRuntimeBase`.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
        event_emitter: :class:`~sever.core.event_emitter.EventEmitter` used
            to publish alert events.
        heartbeat_timeout: Seconds after which a worker with no heartbeat is
            considered timed out.  Defaults to 90 (safely above heartbeat TTL of 60).
        scan_interval: Seconds to sleep between observation cycles.  Defaults to 15.
    """

    def __init__(
        self,
        redis: aioredis.Redis,
        event_emitter: EventEmitter,
        heartbeat_timeout: int = 90,
        scan_interval: int = 15,
    ) -> None:
        super().__init__()
        self._redis = redis
        self._event_emitter = event_emitter
        self._blackboard = BlackboardClient(redis)
        self._heartbeat_timeout = heartbeat_timeout
        self._scan_interval = scan_interval
        # Cooldown tracker for stuck-job alerts: {job_id: last_alert_epoch}
        self._stuck_alert_cooldowns: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main observation loop.

        Runs while ``self._running`` is ``True``.  Each cycle:
        1. Calls :meth:`observe_worker_heartbeats`.
        2. Calls :meth:`observe_queue_depth`.
        3. Calls :meth:`observe_event_stream`.
        4. Sleeps ``scan_interval`` seconds.

        Errors in individual observation steps are caught and logged without
        crashing the loop.
        """
        logger.info(
            "PipelineObserverWorker started (heartbeat_timeout=%ds scan_interval=%ds)",
            self._heartbeat_timeout,
            self._scan_interval,
        )

        # Ensure the consumer group exists before entering the loop.
        try:
            await self._event_emitter.create_consumer_group(_CONSUMER_GROUP)
        except Exception as exc:
            logger.warning(
                "observer: consumer group creation failed — %s, continuing",
                exc,
            )

        while self._running:
            try:
                await self.observe_worker_heartbeats()
            except Exception as exc:  # noqa: BLE001
                logger.error("observe_worker_heartbeats error: %s", exc, exc_info=True)

            try:
                await self.observe_queue_depth()
            except Exception as exc:  # noqa: BLE001
                logger.error("observe_queue_depth error: %s", exc, exc_info=True)

            try:
                await self.observe_stuck_jobs()
            except Exception as exc:  # noqa: BLE001
                logger.error("observe_stuck_jobs error: %s", exc, exc_info=True)

            try:
                await self.observe_event_stream()
            except Exception as exc:  # noqa: BLE001
                logger.error("observe_event_stream error: %s", exc, exc_info=True)

            if get_observer_cleanup_enabled():
                try:
                    await self.cleanup_failed_jobs()
                except Exception as exc:  # noqa: BLE001
                    logger.error("cleanup_failed_jobs error: %s", exc, exc_info=True)

                try:
                    from sever.config.static import cleanup_stale_scratch_files
                    await asyncio.to_thread(cleanup_stale_scratch_files)
                except Exception as exc:  # noqa: BLE001
                    logger.error("cleanup_stale_scratch_files error: %s", exc, exc_info=True)

            await asyncio.sleep(self._scan_interval)

        logger.info("PipelineObserverWorker stopped")

    # ------------------------------------------------------------------
    # Heartbeat observation
    # ------------------------------------------------------------------

    async def observe_worker_heartbeats(self) -> None:
        """Scan Redis for ``worker:*`` keys and detect timed-out workers.

        For each worker key, reads the ``last_heartbeat_at`` field (ISO 8601 UTC).
        If the age exceeds ``heartbeat_timeout`` seconds, calls
        :meth:`emit_worker_timeout_event`.

        This method MUST NOT modify any queue or stage state.
        """
        now = datetime.now(tz=timezone.utc)
        cursor = 0

        while True:
            cursor, keys = await self._redis.scan(
                cursor=cursor, match=worker_key_pattern(), count=100
            )
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                worker_id = worker_id_from_key(key)
                try:
                    raw_ts = await self._redis.hget(key, "last_heartbeat_at")
                    if raw_ts is None:
                        logger.debug(
                            "observe_worker_heartbeats: no last_heartbeat_at for worker=%s",
                            worker_id,
                        )
                        continue

                    ts_str = raw_ts.decode() if isinstance(raw_ts, bytes) else raw_ts
                    last_heartbeat = datetime.fromisoformat(ts_str)
                    age = (now - last_heartbeat).total_seconds()

                    if age > self._heartbeat_timeout:
                        logger.warning(
                            "observe_worker_heartbeats: worker=%s heartbeat age=%.1fs > timeout=%ds",
                            worker_id,
                            age,
                            self._heartbeat_timeout,
                        )
                        # Mark worker as DEAD for frontend visibility
                        await self._redis.hset(key, "runtime_status", "dead")
                        await self.emit_worker_timeout_event(worker_id)
                    else:
                        logger.debug(
                            "observe_worker_heartbeats: worker=%s heartbeat age=%.1fs OK",
                            worker_id,
                            age,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "observe_worker_heartbeats: error reading worker=%s — %s",
                        worker_id,
                        exc,
                    )

            if cursor == 0:
                break

    # ------------------------------------------------------------------
    # Queue depth observation
    # ------------------------------------------------------------------

    async def observe_queue_depth(self) -> None:
        """Read and record queue depths for all pipeline stages.

        For each stage in :data:`PIPELINE_STAGES`:
        - Reads ``LLEN queue:{stage}``.
        - Logs the depth at DEBUG level.
        - Writes the depth to ``metrics:{stage}`` via ``HSET``.

        This is the ONLY Redis write permitted in this method.
        MUST NOT push to any workflow queue.
        """
        for stage in PIPELINE_STAGES:
            try:
                depth = await self._redis.llen(queue_key(stage))
                logger.debug(
                    "observe_queue_depth: stage=%s queue_depth=%d", stage, depth
                )
                # Only allowed Redis write: record metric.
                await self._redis.hset(metrics_key(stage), "queue_depth", depth)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "observe_queue_depth: error for stage=%s — %s", stage, exc
                )

    # ------------------------------------------------------------------
    # Stuck job observation
    # ------------------------------------------------------------------

    async def observe_stuck_jobs(self) -> None:
        """Scan Redis for jobs stuck in RUNNING state for too long.

        For each job in ``jobs:active``, checks if the job has been in RUNNING
        state for longer than ``_STUCK_JOB_TIMEOUT_SECONDS``. If so, emits
        a ``JOB_STUCK`` alert event.

        This method MUST NOT modify any queue or stage state.
        """
        now = datetime.now(tz=timezone.utc)
        cursor = 0

        while True:
            cursor, keys = await self._redis.scan(
                cursor=cursor, match="job:*", count=100
            )
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                # Only process job root keys (e.g. "job:<uuid>", exactly 1 colon)
                if not key.startswith("job:") or key.count(":") != 1:
                    continue

                job_id = key[4:]  # Remove "job:" prefix
                try:
                    # Check if job is in active set
                    is_active = await self._redis.sismember("jobs:active", job_id)
                    if not is_active:
                        continue

                    # Read job fields
                    job_fields = await self._blackboard.get_job_fields(job_id)
                    status_str = job_fields.get("status")
                    if status_str != "running":
                        continue

                    updated_str = job_fields.get("updated_at")
                    if not updated_str:
                        continue

                    try:
                        last_update = datetime.fromisoformat(updated_str)
                        if last_update.tzinfo is None:
                            last_update = last_update.replace(tzinfo=timezone.utc)
                        age = (now - last_update).total_seconds()
                    except (ValueError, TypeError):
                        continue

                    stuck_timeout = compute_stuck_timeout(job_fields)
                    deferral_key = f"{_DEFERRAL_KEY_PREFIX}{job_id}"

                    # If job made progress recently (age <= stuck_timeout), clear any active deferral counter
                    if age <= stuck_timeout:
                        if await self._redis.exists(deferral_key):
                            await self._redis.delete(deferral_key)
                            self._stuck_alert_cooldowns.pop(job_id, None)
                        continue

                    # Job exceeded dynamic stuck_timeout without progress
                    now_epoch = now.timestamp()
                    last = self._stuck_alert_cooldowns.get(job_id, 0.0)
                    from sever.config.static import get_observer_alert_cooldown_seconds

                    if now_epoch - last < get_observer_alert_cooldown_seconds():
                        logger.debug(
                            "observe_stuck_jobs: job=%s alert suppressed "
                            "(%.0fs since last alert)",
                            job_id, now_epoch - last,
                        )
                        continue
                    self._stuck_alert_cooldowns[job_id] = now_epoch

                    # Increment deferral counter for this job
                    from sever.config.static import (
                        get_observer_deferral_critical_threshold,
                        get_observer_deferral_ttl_seconds,
                        get_observer_deferral_warn_threshold,
                    )

                    deferral_count = await self._redis.incr(deferral_key)
                    # Set TTL so counter doesn't live forever after job finishes
                    await self._redis.expire(deferral_key, get_observer_deferral_ttl_seconds())

                    if deferral_count > get_observer_deferral_critical_threshold():
                        logger.critical(
                            "observe_stuck_jobs: job=%s stuck for %.0fs "
                            "(threshold=%.0fs, deferral_count=%d) — emitting job_stuck_critical alert",
                            job_id, age, stuck_timeout, deferral_count,
                        )
                        await self.emit_alert(
                            "job_stuck_critical",
                            f"Job {job_id} stuck for {age:.0f}s (threshold {stuck_timeout:.0f}s) after {deferral_count} alerts",
                            {"job_id": job_id, "age_seconds": age, "stuck_timeout": stuck_timeout, "deferral_count": deferral_count},
                        )
                    elif deferral_count > get_observer_deferral_warn_threshold():
                        logger.warning(
                            "observe_stuck_jobs: job=%s stuck for %.0fs "
                            "(threshold=%.0fs, deferral_count=%d) — escalated to WARN",
                            job_id, age, stuck_timeout, deferral_count,
                        )
                        await self.emit_alert(
                            "job_stuck_warn",
                            f"Job {job_id} stuck for {age:.0f}s (threshold {stuck_timeout:.0f}s, alert #{deferral_count})",
                            {"job_id": job_id, "age_seconds": age, "stuck_timeout": stuck_timeout, "deferral_count": deferral_count},
                        )
                    else:
                        logger.info(
                            "observe_stuck_jobs: job=%s stuck for %.0fs "
                            "(threshold=%.0fs, deferral_count=%d)",
                            job_id, age, stuck_timeout, deferral_count,
                        )
                        await self.emit_alert(
                            "job_stuck",
                            f"Job {job_id} has been in RUNNING state without progress for {age:.0f}s (threshold {stuck_timeout:.0f}s)",
                            {"job_id": job_id, "age_seconds": age, "stuck_timeout": stuck_timeout, "deferral_count": deferral_count},
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "observe_stuck_jobs: error checking job=%s — %s",
                        job_id, exc,
                    )

            if cursor == 0:
                break

    # ------------------------------------------------------------------
    # Event stream observation
    # ------------------------------------------------------------------

    async def observe_event_stream(self) -> None:
        """Consume events from the ``events:pipeline`` stream and detect stuck segments.

        Uses consumer group ``"observer-group"`` / consumer ``"observer-1"`` via
        :meth:`~sever.core.event_emitter.EventEmitter.consume`.

        For each event:
        - If ``status == "failed"`` and no inflight key exists for the item →
          calls :meth:`emit_segment_stuck_event`.
        - Acknowledges each message after processing.

        This method MUST NOT set any ``<stage>_state`` field.
        """
        messages = await self._event_emitter.consume(
            consumer_group=_CONSUMER_GROUP,
            consumer_name=_CONSUMER_NAME,
        )

        for msg_id, event in messages:
            try:
                if event.status == "failed":
                    if event.chunk_index is not None and event.segment_index is not None:
                        item_id = f"job:{event.job_id}:chunk:{event.chunk_index}:segment:{event.segment_index}"
                    elif event.chunk_index is not None:
                        item_id = f"job:{event.job_id}:chunk:{event.chunk_index}"
                    else:
                        item_id = event.job_id
                    ikey = inflight_key(event.stage, item_id)
                    still_inflight = await self._redis.exists(ikey)

                    if not still_inflight:
                        logger.info(
                            "observe_event_stream: stuck segment detected "
                            "job_id=%s stage=%s — no inflight key",
                            event.job_id,
                            event.stage,
                        )
                        await self.emit_segment_stuck_event(
                            item_id=item_id,
                            stage=event.stage,
                            job_id=event.job_id,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "observe_event_stream: error processing msg_id=%s — %s",
                    msg_id,
                    exc,
                )
            finally:
                await self._event_emitter.ack(_CONSUMER_GROUP, msg_id)

    # ------------------------------------------------------------------
    # Alert emission helpers
    # ------------------------------------------------------------------

    async def store_alert(
        self,
        alert_type: str,
        message: str,
        context: dict,
    ) -> None:
        """Store an alert in Redis for frontend consumption.

        Appends the alert to a Redis List ``observer:alerts`` with a maximum
        of ``_MAX_ALERTS`` entries (FIFO eviction).

        Args:
            alert_type: Short identifier for the alert.
            message: Human-readable alert message.
            context: Additional context dict.
        """
        alert = {
            "type": alert_type,
            "message": message,
            "ts": datetime.now(tz=timezone.utc).isoformat(),
            **context,
        }
        await self._redis.lpush(_ALERTS_KEY, json.dumps(alert))
        # Trim to max alerts
        from sever.config.static import get_observer_max_alerts

        await self._redis.ltrim(_ALERTS_KEY, 0, get_observer_max_alerts() - 1)
        logger.debug("store_alert: type=%s message=%s", alert_type, message)

    async def emit_alert(
        self,
        alert_type: str,
        message: str,
        context: dict,
    ) -> None:
        """Emit a generic pipeline alert event.

        Publishes a :class:`~sever.core.events.PipelineEvent` with
        ``status="alert"``, ``actor="pipeline_observer"``, and
        ``stage=alert_type``.

        Also stores the alert in Redis for frontend consumption.

        This method MUST NOT push to any workflow queue.

        Args:
            alert_type: Short identifier for the alert (used as ``stage``).
            message: Human-readable alert message (stored as ``error_message``).
            context: Additional context dict; ``job_id`` is extracted if present.
        """
        job_id = context.get("job_id", "unknown")
        event = PipelineEvent(
            job_id=job_id,
            stage=alert_type,
            status="alert",
            actor="pipeline_observer",
            ts=PipelineEvent.now_ts(),
            error_message=message,
        )
        await self._event_emitter.emit(event)
        await self.store_alert(alert_type, message, context)
        logger.info(
            "emit_alert: alert_type=%s job_id=%s message=%s",
            alert_type,
            job_id,
            message,
        )

    async def emit_segment_stuck_event(
        self,
        item_id: str,
        stage: str,
        job_id: str,
    ) -> None:
        """Emit a ``SEGMENT_STUCK`` failed event for a stuck segment.

        Publishes a :class:`~sever.core.events.PipelineEvent` with
        ``status="failed"``, ``actor="pipeline_observer"``, and
        ``error_code="SEGMENT_STUCK"``.

        Also stores the alert in Redis for frontend consumption.

        This method MUST NOT requeue the segment.

        Args:
            item_id: Identifier of the stuck item.
            stage: Pipeline stage where the segment is stuck.
            job_id: Job identifier.
        """
        event = PipelineEvent(
            job_id=job_id,
            stage=stage,
            status="failed",
            actor="pipeline_observer",
            ts=PipelineEvent.now_ts(),
            error_code="SEGMENT_STUCK",
            error_message=f"Segment {item_id} appears stuck at stage {stage} with no inflight key",
        )
        await self._event_emitter.emit(event)
        await self.store_alert(
            "SEGMENT_STUCK",
            f"Segment {item_id} appears stuck at stage {stage}",
            {"job_id": job_id, "stage": stage, "item_id": item_id},
        )
        logger.warning(
            "emit_segment_stuck_event: item_id=%s stage=%s job_id=%s",
            item_id,
            stage,
            job_id,
        )

    async def emit_worker_timeout_event(self, worker_id: str) -> None:
        """Emit a ``WORKER_TIMEOUT`` alert event for a timed-out worker.

        Publishes a :class:`~sever.core.events.PipelineEvent` with
        ``status="alert"``, ``stage="worker_timeout"``,
        ``actor="pipeline_observer"``, and ``error_code="WORKER_TIMEOUT"``.

        Also stores the alert in Redis for frontend consumption.

        This method MUST NOT intervene in the worker's queue.

        Args:
            worker_id: Identifier of the timed-out worker.
        """
        event = PipelineEvent(
            job_id=worker_id,
            stage="worker_timeout",
            status="alert",
            actor="pipeline_observer",
            ts=PipelineEvent.now_ts(),
            error_code="WORKER_TIMEOUT",
            error_message=f"Worker {worker_id} heartbeat has expired",
        )
        await self._event_emitter.emit(event)
        await self.store_alert(
            "WORKER_TIMEOUT",
            f"Worker {worker_id} heartbeat has expired",
            {"worker_id": worker_id},
        )
        logger.warning(
            "emit_worker_timeout_event: worker_id=%s", worker_id
        )

    async def cleanup_failed_jobs(self) -> None:
        """Scan Redis for jobs in FAILED status older than 24 hours and prune output directories.

        Checks if a job in `FAILED` status has `updated_at` older than 86400s (1 day).
        If so, safely removes intermediate and output files from disk (e.g. shutil.rmtree)
        to free disk space.
        """
        if not get_observer_cleanup_enabled():
            return
        now = datetime.now(tz=timezone.utc)
        cursor = 0

        while True:
            cursor, keys = await self._redis.scan(
                cursor=cursor, match="job:*", count=100
            )
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                # Only process job root keys (e.g. "job:<uuid>", exactly 1 colon)
                if not key.startswith("job:") or key.count(":") != 1:
                    continue

                job_id = key[4:]
                try:
                    job_fields = await self._blackboard.get_job_fields(job_id)
                    # Recovery holds retain their evidence even if the business
                    # status is terminal and the usual retention TTL has elapsed.
                    if str(job_fields.get("recovery_terminal", "")).strip().lower() == "true":
                        continue
                    status_str = job_fields.get("status")
                    if status_str not in {"failed", "cancelled", "uploaded", "completed", "upload_failed"}:
                        continue

                    # Terminal job: clear observer deferral/cooldown so it
                    # cannot emit repeated job_stuck_critical alerts.
                    await self._redis.delete(f"{_DEFERRAL_KEY_PREFIX}{job_id}")
                    self._stuck_alert_cooldowns.pop(job_id, None)

                    updated_str = job_fields.get("updated_at")
                    if not updated_str:
                        continue

                    try:
                        last_update = datetime.fromisoformat(updated_str)
                        if last_update.tzinfo is None:
                            last_update = last_update.replace(tzinfo=timezone.utc)
                        age = (now - last_update).total_seconds()
                    except (ValueError, TypeError):
                        continue

                    max_age = _STATUS_CLEANUP_AGE_SECONDS.get(status_str, _FAILED_JOB_CLEANUP_AGE_SECONDS)
                    if age > max_age:
                        output_dir = job_fields.get("output_dir")
                        if output_dir:
                            out_path = Path(output_dir)
                            if (out_path.is_symlink() or out_path.exists()) and _is_safe_job_output_dir(out_path):
                                try:
                                    from sever.config.static import remove_job_output_dir
                                    remove_job_output_dir(out_path)
                                    logger.info(
                                        "cleanup_failed_jobs: pruned output directory for %s job %s (age %.0fs): %s",
                                        status_str, job_id, age, out_path,
                                    )
                                except OSError as exc:
                                    logger.warning(
                                        "cleanup_failed_jobs: failed to remove output_dir %s for job %s: %s",
                                        out_path, job_id, exc,
                                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("cleanup_failed_jobs: error checking job=%s — %s", job_id, exc)

            if cursor == 0:
                break
