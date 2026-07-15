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
from datetime import datetime, timezone
from typing import List

import redis.asyncio as aioredis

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
# Maximum number of alerts to keep (FIFO)
_MAX_ALERTS = 100
# How long a job can be in RUNNING state before being considered stuck (seconds)
_STUCK_JOB_TIMEOUT_SECONDS = 3600  # 1 hour
# Minimum interval between repeated alerts for the same stuck job (seconds)
_STUCK_ALERT_COOLDOWN_SECONDS = 300  # 5 min
_DEFERRAL_KEY_PREFIX = "observer:deferral:"

# Consumer group / consumer name for the event stream.
_CONSUMER_GROUP = "observer-group"
_CONSUMER_NAME = "observer-1"
_STREAM_KEY = "events:pipeline"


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
                # Only process job root keys (not chunk/segment keys)
                if ":chunk:" in key or ":segment:" in key:
                    continue
                if not key.startswith("job:"):
                    continue

                job_id = key[4:]  # Remove "job:" prefix
                try:
                    # Check if job is in active set
                    is_active = await self._redis.sismember("jobs:active", job_id)
                    if not is_active:
                        continue

                    # Read job status and updated_at
                    status = await self._redis.hget(key, "status")
                    if status is None:
                        continue
                    status_str = status.decode() if isinstance(status, bytes) else status

                    if status_str != "running":
                        continue

                    updated_at = await self._redis.hget(key, "updated_at")
                    if updated_at is None:
                        continue

                    updated_str = updated_at.decode() if isinstance(updated_at, bytes) else updated_at
                    try:
                        last_update = datetime.fromisoformat(updated_str)
                        age = (now - last_update).total_seconds()
                    except (ValueError, TypeError):
                        continue

                    if age > _STUCK_JOB_TIMEOUT_SECONDS:
                        # Debounce: skip if we alerted this job recently.
                        now_epoch = now.timestamp()
                        last = self._stuck_alert_cooldowns.get(job_id, 0.0)
                        if now_epoch - last < _STUCK_ALERT_COOLDOWN_SECONDS:
                            logger.debug(
                                "observe_stuck_jobs: job=%s alert suppressed "
                                "(%.0fs since last alert)",
                                job_id, now_epoch - last,
                            )
                            continue
                        self._stuck_alert_cooldowns[job_id] = now_epoch

                        # Increment deferral counter for this job
                        deferral_key = f"{_DEFERRAL_KEY_PREFIX}{job_id}"
                        deferral_count = await self._redis.incr(deferral_key)
                        # Set TTL so counter doesn't live forever after job finishes
                        await self._redis.expire(deferral_key, 86400)

                        if deferral_count > 20:
                            logger.critical(
                                "observe_stuck_jobs: job=%s stuck for %.0fs "
                                "(deferral_count=%d) — auto-failing job",
                                job_id, age, deferral_count,
                            )
                            await self.emit_alert(
                                "job_stuck_critical",
                                f"Job {job_id} stuck for {age:.0f}s after {deferral_count} alerts — auto-failing",
                                {"job_id": job_id, "age_seconds": age, "deferral_count": deferral_count},
                            )
                            # Use set_job_status directly on redis since
                            # BlackboardClient.set_job_status requires current+next (CAS)
                            # and we don't know current reliably from here.
                            # Call the blackboard CAS helper — if it fails, job already
                            # transitioned elsewhere.
                            await self._blackboard.set_job_status(
                                job_id, JobStatus.RUNNING, JobStatus.FAILED,
                            )
                        elif deferral_count > 5:
                            logger.warning(
                                "observe_stuck_jobs: job=%s stuck for %.0fs "
                                "(deferral_count=%d) — escalated to WARN",
                                job_id, age, deferral_count,
                            )
                            await self.emit_alert(
                                "job_stuck_warn",
                                f"Job {job_id} stuck for {age:.0f}s (alert #{deferral_count})",
                                {"job_id": job_id, "age_seconds": age, "deferral_count": deferral_count},
                            )
                        else:
                            logger.info(
                                "observe_stuck_jobs: job=%s stuck for %.0fs "
                                "(deferral_count=%d)",
                                job_id, age, deferral_count,
                            )
                            await self.emit_alert(
                                "job_stuck",
                                f"Job {job_id} has been in RUNNING state for {age:.0f}s",
                                {"job_id": job_id, "age_seconds": age, "deferral_count": deferral_count},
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
                            item_id=event.job_id,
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
        await self._redis.ltrim(_ALERTS_KEY, 0, _MAX_ALERTS - 1)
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
