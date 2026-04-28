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

import logging
import sys
import time
from abc import abstractmethod
from datetime import datetime, timezone
from typing import Any, Optional

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import validate_queue_item
from sever.core.enums import StageState
from sever.core.event_emitter import EventEmitter
from sever.core.events import PipelineEvent
from sever.core.heartbeat import HeartbeatService
from sever.core.inflight import InflightService
from sever.core.metrics import MetricsAdapter
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.worker_runtime import WorkerRuntimeBase

logger = logging.getLogger(__name__)

# Default TTL (seconds) for inflight keys.  Workers renew this via heartbeat.
_DEFAULT_INFLIGHT_TTL: int = 60

# Default heartbeat interval (seconds).
_DEFAULT_HEARTBEAT_INTERVAL: int = 10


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
        self.queue_name = queue_name
        self.worker_id = worker_id
        self._inflight_ttl = inflight_ttl
        self._heartbeat_interval = heartbeat_interval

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

    @abstractmethod
    async def persist_failed(self, error: Exception) -> None:
        """Write the failed state and error fields to the Redis Blackboard.

        Args:
            error: The exception that caused the stage to fail.
        """

    @abstractmethod
    async def emit_next(self, output: Any) -> None:
        """Push the item to the next stage queue after a successful execution.

        Args:
            output: The typed stage output returned by :meth:`execute_stage`.
        """

    # ------------------------------------------------------------------
    # Error protocol (5-step controlled error handling)
    # ------------------------------------------------------------------

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        """Execute the 5-step controlled error reporting protocol.

        This method is called whenever a controlled exception is raised during
        item processing.  It ensures the inflight key is released, the stage
        state is set to ``failed``, error fields are written, a ``stage_failed``
        event is emitted, and the error is logged to stderr.

        The item is NOT requeued — that is the RecoveryWorker's responsibility.

        Steps:
            1. Release the inflight key.
            2. Set ``<stage>_state=failed`` via BlackboardClient.
            3. Write ``error_code`` and ``error_message`` to the segment fields.
            4. Emit ``stage_failed`` event (stub — wired in Task 5).
            5. Log to stderr.

        Args:
            item: The raw queue item dict that failed.
            error: The exception that was raised.
        """
        item_id: str = item.get("item_id", "unknown")
        job_id: str = item.get("job_id", "unknown")

        # Step 1: Release inflight key.
        try:
            await self._inflight.release(self.stage, item_id)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to release inflight for %s/%s",
                self.stage, item_id,
            )

        # Step 2: Set stage state to FAILED.
        try:
            chunk_index = int(item["chunk_index"]) if item.get("chunk_index") is not None else None
            segment_index = (
                int(item["segment_index"]) if item.get("segment_index") is not None else None
            )
            current_state = await self._blackboard.get_stage_state(
                job_id,
                self.stage,
                chunk_index=chunk_index,
                segment_index=segment_index,
            )
            if current_state is not None and current_state == StageState.RUNNING:
                await self._mark_stage_failed(item)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to set stage state for job %s stage %s",
                job_id, self.stage,
            )

        # Step 3: Write error_code and error_message to segment fields.
        try:
            await self._write_error_fields(item, error)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to write error fields for job %s stage %s",
                job_id, self.stage,
            )

        # Step 4: Emit stage_failed event.
        await self._emit_event(
            event_type="stage_failed",
            item=item,
            error_code=type(error).__name__,
            error_message=str(error),
        )

        # Step 5: Log error.
        logger.error(
            "stage %s failed for item %s (job %s): %s: %s",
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

    async def run(self) -> None:
        """Main processing loop.

        1. Start the heartbeat service.
        2. Loop while ``_running``:
           a. Dequeue an item from ``queue_name``.
           b. If an item is available, process it via the abstract methods.
           c. Handle any errors via :meth:`handle_controlled_error`.
        3. Stop the heartbeat service on exit.
        """
        await self._heartbeat.start(self.worker_id, interval=self._heartbeat_interval)
        logger.info(
            "StageWorkerBase.run started: stage=%s queue=%s worker=%s",
            self.stage, self.queue_name, self.worker_id,
        )

        try:
            while self._running:
                item: Optional[dict] = await self._queue_consumer.dequeue(self.queue_name)
                if item is None:
                    # Timeout — no item available; loop back and check _running.
                    continue

                await self._process_item(item)
        finally:
            await self._heartbeat.stop()
            logger.info(
                "StageWorkerBase.run exited: stage=%s worker=%s",
                self.stage, self.worker_id,
            )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _process_item(self, item: dict) -> None:
        """Process a single dequeued item through the full stage pipeline.

        Handles inflight claim, abstract method calls, metrics recording, and
        error handling.

        Args:
            item: Raw dict dequeued from the Redis List.
        """
        validate_queue_item(self.stage, item)
        item_id: str = item.get("item_id", "unknown")
        job_id: str = item.get("job_id", "unknown")
        start_ts = time.monotonic()

        logger.info(
            "processing item: stage=%s item_id=%s job_id=%s",
            self.stage, item_id, job_id,
        )

        # Claim inflight key (SET NX).
        claimed_at = datetime.now(tz=timezone.utc).isoformat()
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
            },
        )
        if not claimed:
            logger.warning(
                "item already claimed by another worker — skipping: stage=%s item_id=%s",
                self.stage, item_id,
            )
            return

        try:
            await self._mark_stage_running(item)
            stage_input = await self.load_input(item)
            await self.validate_preconditions(stage_input)
            output = await self.execute_stage(stage_input)
            await self.persist_done(output)
            await self._mark_stage_done(item)
            await self.emit_next(output)

            duration_ms = (time.monotonic() - start_ts) * 1000
            await self._metrics.record_stage_duration(self.stage, duration_ms)

            # Release inflight key on success.
            await self._inflight.release(self.stage, item_id)

            logger.info(
                "item done: stage=%s item_id=%s job_id=%s duration_ms=%.1f",
                self.stage, item_id, job_id, duration_ms,
            )

        except Exception as exc:
            await self.handle_controlled_error(item, exc)

    async def _mark_stage_running(self, item: dict) -> None:
        job_id = item["job_id"]
        if item.get("segment_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.set_segment_stage_state(
                job_id,
                int(item["chunk_index"]),
                int(item["segment_index"]),
                self.stage,
                StageState.PENDING,
                StageState.RUNNING,
            )
            return
        if item.get("chunk_index") is not None:
            await self._blackboard.set_chunk_stage_state(
                job_id,
                int(item["chunk_index"]),
                self.stage,
                StageState.PENDING,
                StageState.RUNNING,
            )
            return
        await self._blackboard.set_job_stage_state(
            job_id,
            self.stage,
            StageState.PENDING,
            StageState.RUNNING,
        )

    async def _mark_stage_done(self, item: dict) -> None:
        job_id = item["job_id"]
        if item.get("segment_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.set_segment_stage_state(
                job_id,
                int(item["chunk_index"]),
                int(item["segment_index"]),
                self.stage,
                StageState.RUNNING,
                StageState.DONE,
            )
            return
        if item.get("chunk_index") is not None:
            await self._blackboard.set_chunk_stage_state(
                job_id,
                int(item["chunk_index"]),
                self.stage,
                StageState.RUNNING,
                StageState.DONE,
            )
            return
        await self._blackboard.set_job_stage_state(
            job_id,
            self.stage,
            StageState.RUNNING,
            StageState.DONE,
        )

    async def _mark_stage_failed(self, item: dict) -> None:
        job_id = item["job_id"]
        if item.get("segment_index") is not None and item.get("chunk_index") is not None:
            await self._blackboard.set_segment_stage_state(
                job_id,
                int(item["chunk_index"]),
                int(item["segment_index"]),
                self.stage,
                StageState.RUNNING,
                StageState.FAILED,
            )
            return
        if item.get("chunk_index") is not None:
            await self._blackboard.set_chunk_stage_state(
                job_id,
                int(item["chunk_index"]),
                self.stage,
                StageState.RUNNING,
                StageState.FAILED,
            )
            return
        await self._blackboard.set_job_stage_state(
            job_id,
            self.stage,
            StageState.RUNNING,
            StageState.FAILED,
        )

    async def _write_error_fields(self, item: dict, error: Exception) -> None:
        job_id = item["job_id"]
        error_fields = {
            "error_code": type(error).__name__,
            "error_message": str(error),
        }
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
        segment_raw: Optional[str] = item.get("segment_index")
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
