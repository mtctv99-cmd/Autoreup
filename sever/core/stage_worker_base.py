"""StageWorkerBase — abstract base class for all pipeline stage workers.

Inherits WorkerRuntimeBase (lifecycle + signals) and QueueConsumerBase (Redis
List dequeue/enqueue).  Injects HeartbeatService, InflightService, and
MetricsAdapter via constructor so each concern is independently testable.

Subclasses must implement the six abstract methods that define the stage's
business logic:

    load_input          → parse the raw queue item into a typed stage input
    validate_preconditions → assert all required artifacts/state exist
    execute_stage       → run the actual business logic
    persist_done        → write done state + artifacts to Redis Blackboard
    persist_failed      → write failed state + error fields to Redis Blackboard
    emit_next           → push the item to the next stage queue

The ``run()`` loop and ``handle_controlled_error()`` are fully implemented here
so subclasses only need to fill in the six abstract methods.

Usage::

    class TranslateWorker(StageWorkerBase):
        async def load_input(self, item: dict) -> Any:
            return TranslateInput(**item)

        async def validate_preconditions(self, stage_input: Any) -> None:
            ...  # check STT done state

        async def execute_stage(self, stage_input: Any) -> Any:
            ...  # call translation API

        async def persist_done(self, output: Any) -> None:
            ...  # write translated text to Redis

        async def persist_failed(self, error: Exception) -> None:
            ...  # write error fields to Redis

        async def emit_next(self, output: Any) -> None:
            ...  # push to queue:tts
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from abc import abstractmethod
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import validate_queue_item
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.event_emitter import EventEmitter
from sever.core.events import PipelineEvent
from sever.core.heartbeat import HeartbeatService
from sever.core.inflight import InflightService
from sever.core.keys import inflight_key, read_stage_retry_at, stage_retry_field
from sever.core.metrics import MetricsAdapter
from sever.core.revisions import lease_context
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.worker_runtime import WorkerRuntimeBase

logger = logging.getLogger(__name__)

# Stages that still have legitimate work after the first channel begins
# uploading. UPLOADING is terminal for scheduling, but not for these items:
# other languages/channels still need their renders and manifests.
_STAGES_AFTER_UPLOAD_STARTS = {"final_concat", "overlay_chunk", "publish"}

# Default TTL (seconds) for inflight keys.  Workers renew this via heartbeat.
_DEFAULT_INFLIGHT_TTL: int = 45

# Default heartbeat interval (seconds).
_DEFAULT_HEARTBEAT_INTERVAL: int = 10
_STAGE_INFLIGHT_TTL_OVERRIDES = {"download": 300, "stt": 180, "overlay_chunk": 300, "final_concat": 300}

# Safety cap for auto-requeue in handle_controlled_error.
# If retry_count exceeds this after increment, the item is marked FAILED
# instead of RETRY_SCHEDULED and is NOT requeued.  The RecoveryWorker
# should have already intervened by this point, but this prevents runaway
# infinite retry loops (e.g. merge worker requeuing faster than recovery
# can scan).
_MAX_CONTROLLED_RETRY: int = 5


def _permanent_error(error: Exception, markers: tuple[str, ...]) -> bool:
    """Return True when *error* matches a permanent-error marker.

    Permanent errors cannot be fixed by re-running the stage (e.g. a publish
    target channel that no longer exists).  They must NOT drive the
    self-retry loop — marking the item FAILED lets recovery classify it
    instead of churning ``retry_count`` up to the stage budget.
    """
    if not markers:
        return False
    message = str(error)
    return any(marker in message for marker in markers)
def _parse_segment_index(item: dict) -> int | None:
    """Extract segment-like index from item dict with explicit None checks.

    Checks segment_index, then no_transcript_index, then gap_index.
    Returns None if none are present.
    """
    if item.get("segment_index") is not None:
        return int(item["segment_index"])
    if item.get("no_transcript_index") is not None:
        return int(item["no_transcript_index"])
    if item.get("gap_index") is not None:
        return int(item["gap_index"])
    return None


class StageCasConflict(RuntimeError):
    """Raised when the durable stage-state CAS is lost at completion time.

    Losing RUNNING→DONE means recovery rolled the state back or a racing
    duplicate owns the stage — the worker must NOT report success.
    """


class StageWorkerBase(WorkerRuntimeBase, QueueConsumerBase):
    """Abstract base class for all pipeline stage workers.

    Combines the lifecycle management of :class:`WorkerRuntimeBase` with the
    queue access of :class:`QueueConsumerBase` and injects the three service
    dependencies.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
        blackboard: Initialised :class:`~sever.core.blackboard.BlackboardClient`.
        queue_consumer: Initialised :class:`~sever.core.queue_consumer.QueueConsumerBase`.
        heartbeat: Initialised :class:`~sever.core.heartbeat.HeartbeatService`.
        inflight: Initialised :class:`~sever.core.inflight.InflightService`.
        metrics: Initialised :class:`~sever.core.metrics.MetricsAdapter`.
        stage: Pipeline stage name for this worker, e.g. ``"translate"``.
        queue_name: Redis key of the queue this worker consumes from.
        worker_id: Unique identifier for this worker process instance.
        inflight_ttl: TTL in seconds for inflight keys.  Defaults to 60.
        heartbeat_interval: Seconds between heartbeat renewals.  Defaults to 10.
    """

    # Subclasses list substring markers of permanent errors that re-running the
    # stage cannot fix (e.g. a deleted publish channel).  Such errors are marked
    # FAILED instead of feeding the self-retry loop.
    _PERMANENT_ERROR_MARKERS: tuple[str, ...] = ()

    def __init__(
        self,
        redis: aioredis.Redis,
        blackboard: BlackboardClient,
        queue_consumer: QueueConsumerBase,
        heartbeat: HeartbeatService,
        inflight: InflightService,
        metrics: MetricsAdapter,
        stage: str,
        queue_name: str,
        worker_id: str,
        inflight_ttl: int = _DEFAULT_INFLIGHT_TTL,
        heartbeat_interval: int = _DEFAULT_HEARTBEAT_INTERVAL,
        event_emitter: Optional[EventEmitter] = None,
    ) -> None:
        # Initialise both parent __init__ methods.
        WorkerRuntimeBase.__init__(self)
        QueueConsumerBase.__init__(self, redis)

        self._blackboard = blackboard
        self._queue_consumer = queue_consumer
        self._heartbeat = heartbeat
        self._inflight = inflight
        self._metrics = metrics
        self._event_emitter = event_emitter
        self.stage = stage
        self.queue_name = queue_name[0] if isinstance(queue_name, list) else queue_name
        self.dequeue_queues: list[str] = list(queue_name) if isinstance(queue_name, list) else [queue_name]
        self.worker_id = worker_id
        self._inflight_ttl = _STAGE_INFLIGHT_TTL_OVERRIDES.get(stage, inflight_ttl)
        self._heartbeat_interval = heartbeat_interval
        self._claim_backoff: int = 0  # consecutive unclaimed inflight attempts

    # ------------------------------------------------------------------
    # Abstract interface — subclasses must implement all six methods
    # ------------------------------------------------------------------

    @abstractmethod
    async def load_input(self, item: dict) -> Any:
        """Parse the raw queue item dict into a typed stage input object.

        Args:
            item: Raw dict dequeued from the Redis List.

        Returns:
            A typed stage input object (type defined by the subclass).
        """

    @abstractmethod
    async def validate_preconditions(self, stage_input: Any) -> None:
        """Assert all required artifacts and state exist before executing.

        Args:
            stage_input: The typed stage input returned by :meth:`load_input`.

        Raises:
            Exception: Any exception signals a precondition failure and will
                trigger :meth:`handle_controlled_error`.
        """

    @abstractmethod
    async def execute_stage(self, stage_input: Any) -> Any:
        """Run the business logic of this stage.

        Args:
            stage_input: The typed stage input returned by :meth:`load_input`.

        Returns:
            A typed stage output object (type defined by the subclass).

        Raises:
            Exception: Any exception signals a stage failure and will trigger
                :meth:`handle_controlled_error`.
        """

    @abstractmethod
    async def persist_done(self, output: Any) -> None:
        """Write the done state and any output artifacts to the Redis Blackboard.

        Args:
            output: The typed stage output returned by :meth:`execute_stage`.
        """

    async def persist_failed(self, error: Exception) -> None:
        """Write the failed state and error fields to the Redis Blackboard.

        No-op by default. Subclasses may override to write additional error
        context beyond the base error fields set by handle_controlled_error.

        Args:
            error: The exception that caused the stage to fail.
        """
        pass

    @abstractmethod
    async def emit_next(self, output: Any) -> None:
        """Push the item to the next stage queue after a successful execution.

        Args:
            output: The typed stage output returned by :meth:`execute_stage`.
        """

    # ------------------------------------------------------------------
    # Error protocol (5-step controlled error handling)
    # ------------------------------------------------------------------

    def _transient_retry_delay(self, item: dict, error: Exception, attempt: int) -> int:
        """Return cooldown seconds for infrastructure/transient errors, or 0 for immediate retry."""
        if isinstance(error, StageCasConflict) or "BilibiliProfileExpiredError" in type(error).__name__:
            return 0
        category = getattr(error, "category", None)
        msg = str(error).lower()
        if (
            isinstance(error, TimeoutError)
            or category in {"nvenc_capacity", "nvenc_session", "ffmpeg_timeout"}
            or any(
                m in msg
                for m in (
                    "openencodesessionex",
                    "no capable devices",
                    "hardware encoder failed",
                    "nvenc",
                    "out of memory",
                    "timed out",
                    "timeout",
                )
            )
        ):
            return min(60 * (2 ** min(max(attempt, 0), 3)), 600)
        return 0

    async def _read_scope_fields(self, item: dict) -> dict[str, str]:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"]) if item.get("chunk_index") is not None else None
        segment_index = _parse_segment_index(item)
        if segment_index is not None and chunk_index is not None:
            getter = getattr(self._blackboard, "get_segment_fields", None)
            fields = await getter(job_id, chunk_index, segment_index) if getter else {}
        elif chunk_index is not None:
            getter = getattr(self._blackboard, "get_chunk_fields", None)
            fields = await getter(job_id, chunk_index) if getter else {}
        else:
            getter = getattr(self._blackboard, "get_job_fields", None)
            fields = await getter(job_id) if getter else {}
        return fields if isinstance(fields, dict) else {}

    async def _write_scope_fields(self, item: dict, fields: dict[str, str]) -> None:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"]) if item.get("chunk_index") is not None else None
        segment_index = _parse_segment_index(item)
        if segment_index is not None and chunk_index is not None:
            await self._blackboard.set_segment_fields(job_id, chunk_index, segment_index, fields)
            return
        if chunk_index is not None:
            await self._blackboard.set_chunk_fields(job_id, chunk_index, fields)
            return
        await self._blackboard.set_job_fields(job_id, fields)

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        """Execute the controlled error protocol: RETRY_SCHEDULED + requeue.

        Sets stage state to ``retry_scheduled`` (instead of ``failed``), writes
        error fields, increments retry_count, and re-enqueues the item so the
        stage worker retries automatically — even without the RecoveryWorker.

        The RecoveryWorker can still override the retry (e.g. terminal failure
        when retry_count exceeds the budget, or rollback when artifacts are
        missing).

        Steps:
            1. Set ``<stage>_state=retry_scheduled``.
            2. Write ``error_code`` and ``error_message``.
            3. Increment ``retry_count`` on the owning hash or persist cooldown.
            4. Re-enqueue item if needed.
            5. Release the inflight key.
            6. Emit ``stage_failed`` event.
            7. Log to stderr.

        Args:
            item: The raw queue item dict that failed.
            error: The exception that was raised.
        """
        item_id: str = item.get("item_id", "unknown")
        job_id: str = item.get("job_id", "unknown")
        chunk_index: int | None = (
            int(item["chunk_index"]) if item.get("chunk_index") is not None else None
        )
        segment_index: int | None = _parse_segment_index(item)

        from sever.core.revisions import ObsoleteRevision
        if isinstance(error, ObsoleteRevision) or (lease_context.get() and not await self._inflight.renew(self.stage, item_id, self._inflight_ttl)):
            await self._inflight.release(self.stage, item_id)
            return
        quality_state = getattr(error, "quality_state", None)
        if quality_state in {"needs_review", "failed_quality"}:
            fields = {"quality_state": quality_state, "quality_stage": self.stage,
                      "quality_reason": str(getattr(error, "reason", str(error))),
                      "quality_segment_indices": json.dumps(getattr(error, "segment_indices", []))}
            for attr in ("error_code", "raw_path", "raw_sha256"):
                value = getattr(error, attr, None)
                if value is not None:
                    fields["quality_" + attr] = str(value)
            key = self._blackboard._item_state_key(item, self.stage, self.stage + "_state")
            try:
                await self._blackboard._revision_write(job_id, key, fields)
            except ObsoleteRevision:
                await self._inflight.release(self.stage, item_id)
                return
        # Step 0: Permanent errors short-circuit the retry loop.
        permanent = quality_state in {"needs_review", "failed_quality"} or _permanent_error(error, self._PERMANENT_ERROR_MARKERS)

        # Step 1: Set stage state to RETRY_SCHEDULED first (inflight still held prevents
        # concurrent workers). Releasing inflight before CAS creates a TOCTOU window
        # where another worker can claim inflight and race the state transition.
        try:
            await self._mark_stage_retry_scheduled(item)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to set RETRY_SCHEDULED for job %s stage %s",
                job_id, self.stage,
            )

        # Step 3: Write error_code and error_message.
        try:
            await self._write_error_fields(item, error)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to write error fields for job %s stage %s",
                job_id, self.stage,
            )

        # Step 4: Increment retry_count (or park on cooldown for transient infra errors).
        retry_exceeded = False
        cooldown_delay = 0
        if permanent:
            # Permanent errors are not retries — leave retry_count untouched so
            # recovery can classify the item without a polluted escalation counter.
            new_retry = 0
        else:
            scope_fields = await self._read_scope_fields(item)
            try:
                current_retry = int(scope_fields.get("retry_count") or scope_fields.get("retry_count_current_stage") or 0)
            except (TypeError, ValueError):
                current_retry = 0
            cooldown_delay = self._transient_retry_delay(item, error, current_retry)
            if cooldown_delay > 0:
                from sever.config.static import get_stage_retry_budget
                max_retries = get_stage_retry_budget(self.stage)
                new_retry = current_retry
                item["retry_count"] = str(new_retry)
                from sever.core.exceptions import NVENCCapacityError

                if current_retry >= max_retries and not isinstance(error, NVENCCapacityError):
                    retry_exceeded = True
            else:
                try:
                    # Safely extract gap_index only when gap_index is explicitly present in item
                    raw_gap = item.get("gap_index")
                    gap_index: int | None = int(raw_gap) if raw_gap is not None else None
                    if gap_index is not None:
                        new_retry = await self._increment_retry_count(
                            job_id,
                            chunk_index=chunk_index,
                            segment_index=segment_index,
                            gap_index=gap_index,
                        )
                    else:
                        new_retry = await self._increment_retry_count(
                            job_id,
                            chunk_index=chunk_index,
                            segment_index=segment_index,
                        )
                    item["retry_count"] = str(new_retry)
                    from sever.config.static import get_stage_retry_budget
                    # Stage budget is authoritative. The old floor of 10 silently
                    # overrode every configured budget and produced publish storms.
                    max_retries = get_stage_retry_budget(self.stage)
                    if new_retry > max_retries:
                        retry_exceeded = True
                except Exception:
                    logger.exception(
                        "handle_controlled_error: failed to increment retry_count for job %s",
                        job_id,
                    )
                    new_retry = 0

        # Step 5: Re-enqueue, park on cooldown, or fail when the retry budget is
        # exhausted or the error is permanent.
        if retry_exceeded or permanent:
            try:
                await self._mark_stage_failed(item)
                if cooldown_delay > 0:
                    await self._write_scope_fields(item, {stage_retry_field(self.stage, item.get("language")): ""})
            except Exception:
                logger.exception(
                    "handle_controlled_error: failed to mark FAILED for job %s",
                    job_id,
                )
            if permanent:
                try:
                    err_code = "BilibiliVipRequired" if "VIP" in str(error) else type(error).__name__
                    fields = {"error_code": err_code, "error_message": str(error)}
                    if chunk_index is None and segment_index is None:
                        if lease_context.get():
                            await self._blackboard.fail_job_from_worker(job_id, fields)
                        else:
                            await self._blackboard.set_job_fields(job_id, {"status": "failed", **fields})
                except Exception:
                    pass
            logger.warning(
                "retry budget exhausted or permanent error for stage=%s item_id=%s retry_count=%s%s — "
                "marking FAILED instead of requeueing",
                self.stage, item_id, item.get("retry_count", "?"),
                " (permanent)" if permanent else "",
            )
        elif cooldown_delay > 0:
            try:
                await self._write_scope_fields(
                    item,
                    {
                        stage_retry_field(self.stage, item.get("language")): str(time.time() + cooldown_delay),
                        "queue_state": "none",
                    },
                )
                logger.warning(
                    "stage %s item_id=%s parked %ds waiting for transient cooldown (retry_count=%s)",
                    self.stage, item_id, cooldown_delay, item.get("retry_count", "0"),
                )
            except Exception:
                logger.exception(
                    "handle_controlled_error: failed to park cooldown for item %s stage %s",
                    item_id, self.stage,
                )
        else:
            try:
                if new_retry > 0:
                    backoff_delay = min(0.2 * (2 ** (new_retry - 1)), 15.0)
                    await asyncio.sleep(backoff_delay)
                # Requeue onto the queue the item was actually consumed from
                # (stamped by dequeue); fall back to the base (non-priority)
                # queue for items that never carried a stamp.
                fallback = (
                    self.dequeue_queues[-1]
                    if getattr(self, "dequeue_queues", None)
                    else self.queue_name
                )
                requeue_queue = item.get("_source_queue") or fallback
                await self._queue_consumer.enqueue(requeue_queue, item)
                logger.info(
                    "requeued item for retry: stage=%s item_id=%s retry_count=%s queue=%s",
                    self.stage, item_id, item.get("retry_count", "?"), requeue_queue,
                )
            except Exception:
                logger.exception(
                    "handle_controlled_error: failed to requeue item %s for stage %s",
                    item_id, self.stage,
                )

        # Release only after durable retry/error fields are visible to recovery.
        try:
            await self._inflight.release(self.stage, item_id)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to release inflight for %s/%s",
                self.stage, item_id,
            )

        # Step 6: Emit stage_failed event.
        await self._emit_event(
            event_type="stage_failed",
            item=item,
            error_code=type(error).__name__,
            error_message=str(error),
        )

        # Step 7: Log error.
        logger.error(
            "stage %s failed for item %s (job %s): %s: %s — requeued for retry",
            self.stage, item_id, job_id, type(error).__name__, error,
        )

        # Record error metric.
        try:
            await self._metrics.record_stage_error(self.stage, type(error).__name__)
        except Exception:
            logger.debug("handle_controlled_error: metrics record failed (non-critical)")

    # ------------------------------------------------------------------
    # Main processing loop
    # ------------------------------------------------------------------

    async def on_start(self) -> None:
        """Hook called once after heartbeat starts, before the main loop.

        Subclasses can override this for warm-up (model preload, connection
        pool seed, etc.) without changing the main loop.
        """

    async def run(self) -> None:
        """Main processing loop.

        1. Start the heartbeat service.
        2. Call :meth:`on_start` hook (override for warm-up logic).
        3. Loop while ``_running``:
           a. Dequeue an item from ``queue_name``.
           b. If an item is available, process it via the abstract methods.
           c. Handle any errors via :meth:`handle_controlled_error`.
        4. Stop the heartbeat service on exit.
        """
        await self._heartbeat.start(
            self.worker_id,
            interval=self._heartbeat_interval,
            stage=self.stage,
            queue=self.queue_name,
            name=self.stage,
        )
        logger.info(
            "StageWorkerBase.run started: stage=%s queue=%s worker=%s",
            self.stage, self.queue_name, self.worker_id,
        )

        try:
            await self.on_start()
            while self._running:
                await self._consume_next()
        finally:
            await self._heartbeat.mark_stopping()
            await self._heartbeat.stop()
            logger.info(
                "StageWorkerBase.run exited: stage=%s worker=%s",
                self.stage, self.worker_id,
            )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _consume_next(self) -> None:
        item = await self._queue_consumer.dequeue(self.dequeue_queues)
        if item is not None:
            await self._process_item(item)

    async def _process_item(self, item: dict) -> None:
        """Process a single dequeued item through the full stage pipeline.

        Handles inflight claim, abstract method calls, metrics recording, and
        error handling.

        Args:
            item: Raw dict dequeued from the Redis List.
        """
        item_id: str = item.get("item_id", "unknown")
        job_id: str = item.get("job_id", "unknown")
        if self.stage in {"final_concat", "publish"} and item.get("job_id") and item.get("item_id"):
            language = str(item.get("language") or "vi").strip().lower() or "vi"
            item_id = f"{job_id}:{language}"
            item = {**item, "item_id": item_id, "language": language}

        # Claim inflight key FIRST, before any processing, to minimise the
        # window between BLPOP (destructive dequeue) and inflight claim.
        # Without this ordering a worker crash between dequeue and claim
        # permanently loses the item until startup_resume scans stage state.
        claimed_at = datetime.now(tz=timezone.utc).isoformat()
        lease_token = uuid4().hex
        claimed = await self._inflight.claim(
            stage=self.stage,
            item_id=item_id,
            worker_id=self.worker_id,
            ttl=self._inflight_ttl,
            payload={
                "job_id": job_id,
                "chunk_index": str(item.get("chunk_index", "")),
                "segment_index": str(item.get("segment_index", "")),
                "claimed_at": claimed_at,
                "heartbeat_at": claimed_at,
                "lease_token": lease_token,
                **({"revision": str(item.get("revision", "0")),
                    "audio_replay_admission": str(item.get("audio_replay_admission") or "")}
                   if self.stage == "audio_chunk" else {}),
            },
        )
        if not claimed:
            logger.warning(
                "inflight claim rejected — dropping duplicate queue item: stage=%s item_id=%s worker=%s",
                self.stage, item_id, self.worker_id,
            )
            # Jittered exponential backoff so N workers contending the same
            # item don't all wake and retry simultaneously.
            base = min(0.1 * (2 ** self._claim_backoff), 2.0)
            jitter = random.uniform(base * 0.5, base * 1.5)
            self._claim_backoff = min(self._claim_backoff + 1, 5)
            await asyncio.sleep(jitter)
            return

        self._claim_backoff = 0  # reset backoff on successful claim
        lease = lease_context.set((inflight_key(self.stage, item_id), lease_token))
        try:
            await self._process_claimed_item(item, item_id, job_id, claimed_at)
        finally:
            lease_context.reset(lease)

    async def _process_claimed_item(self, item: dict, item_id: str, job_id: str, claimed_at: str) -> None:
        # Validate queue item schema now that inflight is claimed.
        # If the item is corrupt, release inflight and bail out.
        try:
            validate_queue_item(self.stage, item)
        except Exception:
            logger.exception(
                "validate_queue_item failed for stage=%s item_id=%s job_id=%s — releasing inflight",
                self.stage, item_id, job_id,
            )
            await self._inflight.release(self.stage, item_id)
            return

        start_ts = time.monotonic()

        logger.debug(
            "processing item: stage=%s item_id=%s job_id=%s",
            self.stage, item_id, job_id,
        )

        await self._heartbeat.mark_busy(
            stage=self.stage,
            queue=self.queue_name,
            item=item,
            claimed_at=claimed_at,
        )
        await self._inflight.renew(self.stage, item_id, self._inflight_ttl)
        renewal_task = asyncio.create_task(self._renew_inflight_until_done(item_id))

        from sever.core.revisions import revision_context, ObsoleteRevision
        revision_fields = await self._blackboard.get_job_fields(job_id)
        revision = str(revision_fields.get("revision:" + self.stage, "0"))
        revision_token = revision_context.set((job_id, self.stage, str(item.get("revision", "0"))))
        try:
            if str(item.get("revision", "0")) != revision:
                raise ObsoleteRevision("queued task revision is obsolete")
            if await self._job_is_terminal(job_id):
                logger.info(
                    "skipping terminal job item: stage=%s item_id=%s job_id=%s",
                    self.stage,
                    item_id,
                    job_id,
                )
                await self._inflight.release(self.stage, item_id)
                await self._heartbeat.mark_idle()
                return

            if not await self._mark_stage_running(item):
                # Don't clear queue_state here — item was claimed by another
                # worker; clearing it could confuse recovery logic that reads
                # queue_state to decide whether re-queuing is needed.
                await self._inflight.release(self.stage, item_id)
                await self._heartbeat.mark_idle()
                return
            await self._clear_queue_state(item)
            stage_input = await self.load_input(item)
            await self.validate_preconditions(stage_input)
            output = await self.execute_stage(stage_input)
            await self.persist_done(output)
            await self._mark_stage_done(item)
            if not await self._inflight.renew(self.stage, item_id, self._inflight_ttl):
                raise ObsoleteRevision("completion lost lease ownership")
            try:
                await self.emit_next(output)
            except Exception:
                logger.exception(
                    "downstream emit failed after completion: stage=%s item_id=%s",
                    self.stage,
                    item_id,
                )
            # Clear prior error fields only after successful completion.
            # This preserves error context for diagnostics if the worker
            # crashes between loading and execution.
            await self._clear_error_fields(item)

            duration_ms = (time.monotonic() - start_ts) * 1000
            await self._metrics.record_stage_duration(self.stage, duration_ms)
            await self._metrics.record_stage_success(self.stage)
            await self._metrics.record_stage_latency(self.stage, duration_ms)

            # Release inflight key on success.
            await self._inflight.release(self.stage, item_id)
            await self._heartbeat.mark_idle(processed=True)

            # Emit stage_done event for pipeline observability
            await self._emit_event(event_type="stage_done", item=item)

            logger.info(
                "item done: stage=%s item_id=%s job_id=%s duration_ms=%.1f",
                self.stage, item_id, job_id, duration_ms,
            )

        except Exception as exc:
            await self.handle_controlled_error(item, exc)
            await self._heartbeat.mark_idle()
        finally:
            revision_context.reset(revision_token)
            renewal_task.cancel()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass

    async def _renew_inflight_until_done(self, item_id: str) -> None:
        """Periodically extend the inflight TTL while the worker holds the item.

        Exits silently the first time the inflight key is gone (e.g. handler
        released it during a controlled defer): there is nothing to renew, and
        retrying every cycle only spams ``inflight renew failed (key expired?)``
        warnings until the outer ``finally`` cancels the task.
        """
        while True:
            await asyncio.sleep(max(1, self._inflight_ttl // 3))
            renewed = await self._inflight.renew(self.stage, item_id, self._inflight_ttl)
            if not renewed:
                return

    async def _job_is_terminal(self, job_id: str) -> bool:
        # ponytail: status lookup only; add full cascade check if corrupt jobs reappear
        fields = await self._blackboard.get_job_fields(job_id)
        status = fields.get("status")
        if status == JobStatus.UPLOADING.value and self.stage in _STAGES_AFTER_UPLOAD_STARTS:
            return False
        return status in TERMINAL_JOB_STATUSES

    async def _mark_stage_running(self, item: dict) -> bool:
        """Atomically transition this stage to RUNNING using CAS.

        Two workers can race the same queue item if BLPOP and inflight claim
        leak — without CAS, both could observe ``pending`` and both transition
        to ``running``. We use Lua-backed CAS so only one HSET wins; the loser
        sees ``False`` and treats the item as stale.
        """
        scope_fields = await self._read_scope_fields(item)
        retry_at = read_stage_retry_at(scope_fields, self.stage, item.get("language"))
        if retry_at > time.time():
            return False

        # Try the two legitimate starting states in order. CAS guarantees that
        # only one transition succeeds even when racing another worker or the
        # recovery worker. ``RETRY_SCHEDULED`` is checked second so a fresh
        # ``PENDING`` item never accidentally consumes a retry slot.
        for expected in (StageState.PENDING, StageState.RETRY_SCHEDULED):
            applied = await self._blackboard.cas_stage_state_for_item(
                item, self.stage, expected, StageState.RUNNING,
            )
            if applied:
                if retry_at:
                    await self._write_scope_fields(item, {stage_retry_field(self.stage, item.get("language")): ""})
                return True

        # Neither CAS matched — read once for diagnostics and skip.
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"]) if item.get("chunk_index") is not None else None
        segment_index = _parse_segment_index(item)
        language = item.get("language")
        get_kwargs = dict(chunk_index=chunk_index, segment_index=segment_index)
        if language:
            get_kwargs["language"] = language
        current = await self._blackboard.get_stage_state(
            job_id,
            self.stage,
            **get_kwargs,
        )
        cache_matches = getattr(self, "cache_matches", None)
        if current == StageState.DONE and cache_matches is not None:
            if not await cache_matches(item):
                return bool(await self._blackboard.cas_stage_state_for_item(
                    item, self.stage, StageState.DONE, StageState.RUNNING,
                ))
        logger.info(
            "skipping stale queue item: stage=%s item_id=%s current_state=%s",
            self.stage,
            item.get("item_id", "unknown"),
            current.value if isinstance(current, StageState) else current,
        )
        return False

    async def _clear_error_fields(self, item: dict) -> None:
        job_id = item["job_id"]
        fields = ("error_code", "error_message")
        if item.get("no_transcript_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.clear_no_transcript_fields(
                job_id,
                int(item["chunk_index"]),
                int(item["no_transcript_index"]),
                fields,
            )
            return
        if item.get("gap_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.clear_gap_fields(
                job_id,
                int(item["chunk_index"]),
                int(item["gap_index"]),
                fields,
            )
            return
        if item.get("segment_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.clear_segment_fields(
                job_id,
                int(item["chunk_index"]),
                int(item["segment_index"]),
                fields,
            )
            return
        if item.get("chunk_index") is not None:
            await self._blackboard.clear_chunk_fields(job_id, int(item["chunk_index"]), fields)
            return
        await self._blackboard.clear_job_fields(job_id, fields)

    async def _clear_queue_state(self, item: dict) -> None:
        job_id = item["job_id"]
        fields = {"queue_state": "none"}
        if item.get("segment_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.set_segment_fields(
                job_id,
                int(item["chunk_index"]),
                int(item["segment_index"]),
                fields,
            )
            return
        if item.get("chunk_index") is not None:
            await self._blackboard.set_chunk_fields(job_id, int(item["chunk_index"]), fields)
            return
        await self._blackboard.set_job_fields(job_id, fields)

    async def _mark_stage_done(self, item: dict) -> None:
        job_id = item["job_id"]
        # Use CAS for all scopes — cas_stage_state_for_item routes through
        # no_transcript / gap / segment / chunk / job hashes automatically.
        applied = await self._blackboard.cas_stage_state_for_item(
            item, self.stage, StageState.RUNNING, StageState.DONE,
        )
        if not applied:
            from sever.core.revisions import revision_context, ObsoleteRevision
            context = revision_context.get()
            if context:
                current_job = await self._blackboard.get_job_fields(job_id)
                if str(current_job.get("revision:" + self.stage, "0")) != context[2]:
                    raise ObsoleteRevision("completion belongs to an obsolete revision")
            if lease_context.get() and not await self._inflight.renew(
                self.stage, item["item_id"], self._inflight_ttl
            ):
                raise ObsoleteRevision("completion lost lease ownership")
            # If the stage is already DONE (e.g. persisted during stage execution or completed concurrently),
            # treat as idempotent success instead of failing and causing retry storms.
            chunk_index = int(item["chunk_index"]) if item.get("chunk_index") is not None else None
            segment_index = _parse_segment_index(item)
            language = item.get("language")
            state_kw = dict(chunk_index=chunk_index, segment_index=segment_index)
            if language:
                state_kw["language"] = language
            current = await self._blackboard.get_stage_state(job_id, self.stage, **state_kw)
            if current == StageState.DONE:
                logger.debug(
                    "_mark_stage_done CAS was no-op (already DONE) for job %s stage %s item_id=%s",
                    job_id, self.stage, item.get("item_id", "unknown"),
                )
                return

            # A lost DONE CAS means the state was rolled back by recovery or a
            # racing duplicate owns the stage. Reporting success anyway leaves
            # the durable state diverged and recovery later re-runs completed
            # work (double TTS/overlay renders). Escalate so the run loop
            # treats this item as failed instead of silently succeeding.
            raise StageCasConflict(
                f"_mark_stage_done CAS failed for job {job_id} stage {self.stage} "
                f"item_id={item.get('item_id', 'unknown')}"
            )

        # Chunk/segment stages finish one item at a time while the job-scoped
        # stage stays pending for hours. Without this touch, job.updated_at
        # freezes and external monitors read the job as dead/failed.
        await self._touch_job_activity(job_id)

    async def _touch_job_activity(self, job_id: str) -> None:
        now = time.monotonic()
        last = getattr(self, "_job_touch_at", None)
        if last is None:
            last = self._job_touch_at = {}
        if now - last.get(job_id, 0.0) < 30.0:
            return
        last[job_id] = now
        try:
            await self._blackboard.set_job_fields(
                job_id, {"updated_at": datetime.now(tz=timezone.utc).isoformat()},
            )
        except Exception:
            logger.debug("job activity touch failed for %s", job_id, exc_info=True)

    async def _mark_stage_failed(self, item: dict) -> None:
        job_id = item["job_id"]
        applied = await self._blackboard.cas_stage_state_for_item(
            item, self.stage, StageState.RUNNING, StageState.FAILED,
        )
        if not applied:
            applied = await self._blackboard.cas_stage_state_for_item(
                item, self.stage, StageState.RETRY_SCHEDULED, StageState.FAILED,
            )
        if not applied:
            logger.warning(
                "_mark_stage_failed CAS failed for job %s stage %s item_id=%s",
                job_id, self.stage, item.get("item_id", "unknown"),
            )

    async def _mark_stage_retry_scheduled(self, item: dict) -> None:
        """Transition RUNNING/FAILED → RETRY_SCHEDULED for this stage."""
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"]) if item.get("chunk_index") is not None else None
        segment_index = _parse_segment_index(item)
        language = item.get("language")
        state_kw: dict[str, object] = dict(chunk_index=chunk_index, segment_index=segment_index)
        if language:
            state_kw["language"] = language
        current = await self._blackboard.get_stage_state(
            job_id, self.stage, **state_kw,
        )
        if current not in {StageState.RUNNING, StageState.FAILED}:
            return
        await self._blackboard.set_stage_state(
            job_id, self.stage, current, StageState.RETRY_SCHEDULED, **state_kw,
        )

    async def _increment_retry_count(
        self,
        job_id: str,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
        gap_index: int | None = None,
    ) -> int:
        """Atomically increment retry_count via blackboard HINCRBY."""
        return await self._blackboard.increment_retry_count(
            job_id,
            chunk_index=chunk_index,
            segment_index=segment_index,
            gap_index=gap_index,
        )

    async def _write_error_fields(self, item: dict, error: Exception) -> None:
        job_id = item["job_id"]
        error_fields = {
            "error_code": type(error).__name__,
            "error_message": str(error),
        }
        if item.get("no_transcript_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.set_no_transcript_fields(
                job_id,
                int(item["chunk_index"]),
                int(item["no_transcript_index"]),
                error_fields,
            )
            return
        if item.get("segment_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.set_segment_fields(
                job_id,
                int(item["chunk_index"]),
                int(item["segment_index"]),
                error_fields,
            )
            return
        if item.get("chunk_index") is not None:
            await self._blackboard.set_chunk_fields(
                job_id,
                int(item["chunk_index"]),
                error_fields,
            )
            return
        await self._blackboard.set_job_fields(job_id, error_fields)

    async def _emit_event(
        self,
        event_type: str,
        item: dict,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Emit a PipelineEvent to the Redis Stream via EventEmitter.

        Falls back to a debug log when no EventEmitter is configured.

        Args:
            event_type: Event status string, e.g. ``"stage_failed"``.
            item: The raw queue item dict.
            error_code: Optional error code for failure events.
            error_message: Optional error message for failure events.
        """
        job_id: str = item.get("job_id", "unknown")
        chunk_raw: Optional[str] = item.get("chunk_index")
        segment_raw: Optional[str] = item.get("segment_index") or item.get("no_transcript_index") or item.get("gap_index")
        retry_raw: Optional[str] = item.get("retry_count")

        if self._event_emitter is not None:
            event = PipelineEvent(
                job_id=job_id,
                stage=self.stage,
                status=event_type,
                actor=self.worker_id,
                ts=PipelineEvent.now_ts(),
                chunk_index=int(chunk_raw) if chunk_raw else None,
                segment_index=int(segment_raw) if segment_raw else None,
                retry_count=int(retry_raw) if retry_raw else 0,
                error_code=error_code,
                error_message=error_message,
            )
            try:
                await self._event_emitter.emit(event)
            except Exception:
                logger.exception(
                    "_emit_event: failed to emit event type=%s stage=%s job_id=%s",
                    event_type, self.stage, job_id,
                )
        else:
            logger.debug(
                "event (no emitter): type=%s stage=%s item_id=%s job_id=%s error_code=%s",
                event_type,
                self.stage,
                item.get("item_id", "unknown"),
                job_id,
                error_code,
            )
