"""RecoveryWorker — periodic blackboard scanner and retry/rollback orchestrator.

Scans Redis for failed or stale job, chunk, and segment items, decides the
correct recovery action per the retry matrix, and requeues items with
deduplication locking.

Usage::

    import redis.asyncio as aioredis
    from sever.core.blackboard import BlackboardClient
    from sever.core.event_emitter import EventEmitter
    from sever.recovery.recovery_worker import RecoveryWorker

    redis_client = aioredis.from_url("redis://localhost:6379")
    bb = BlackboardClient(redis_client)
    emitter = EventEmitter(redis_client)
    worker = RecoveryWorker(redis=redis_client, blackboard=bb, event_emitter=emitter)
    await worker.start()
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import List, Optional

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import (
    CHUNK_STAGES,
    JOB_STAGES,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGES,
    validate_queue_item,
)
from sever.core.enums import StageState
from sever.core.event_emitter import EventEmitter
from sever.core.keys import recovery_lock_key
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.recovery.audit import write_audit_trail
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pipeline stage order and rollback floor
# ---------------------------------------------------------------------------

PIPELINE_STAGES: List[str] = [
    "job_init",
    "metadata",
    "download",
    "audio_chunk",
    "stt",
    "translate",
    "tts",
    "qc",
    "video_clip",
    "segment_render",
    "merge",
    "publish",
]

# Cannot rollback past this stage (inclusive lower bound).
ROLLBACK_FLOOR = "audio_chunk"

# Regex patterns for ownership scopes.
_JOB_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+)$")
_CHUNK_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+)$")
_SEGMENT_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):segment:(?P<segment_index>\d+)$"
)

_RECOVERY_LOCK_TTL = 30  # seconds


class RecoveryWorker(WorkerRuntimeBase):
    """Periodic blackboard scanner that detects and recovers failed/stale items.

    Inherits lifecycle management (start/stop/graceful_shutdown) from
    :class:`~sever.core.worker_runtime.WorkerRuntimeBase`.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
        blackboard: A :class:`~sever.core.blackboard.BlackboardClient` instance.
        event_emitter: Optional :class:`~sever.core.event_emitter.EventEmitter`
            for emitting recovery events.  May be ``None`` to disable event emission.
        scan_interval: Seconds to sleep between scan cycles.  Defaults to 30.
    """

    def __init__(
        self,
        redis: aioredis.Redis,
        blackboard: BlackboardClient,
        event_emitter: Optional[EventEmitter],
        scan_interval: int = 30,
    ) -> None:
        super().__init__()
        self._redis = redis
        self._blackboard = blackboard
        self._event_emitter = event_emitter
        self._scan_interval = scan_interval

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main recovery loop.

        Runs while ``self._running`` is ``True``.  Each cycle:
        1. Calls :meth:`scan_blackboard` to find candidates.
        2. For each candidate: checks eligibility → decides action → executes.
        3. Sleeps ``scan_interval`` seconds before the next cycle.

        Scan errors are caught and logged without crashing the loop.
        """
        logger.info("RecoveryWorker started (scan_interval=%ds)", self._scan_interval)
        while self._running:
            try:
                candidates = await self.scan_blackboard()
                logger.debug("RecoveryWorker scan found %d candidates", len(candidates))
                for candidate in candidates:
                    try:
                        if not await self.is_eligible_for_recovery(candidate):
                            continue
                        action = self.decide_recovery_action(candidate)
                        await self.execute_recovery(action)
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "RecoveryWorker: error processing candidate item_id=%s: %s",
                            candidate.item_id,
                            exc,
                            exc_info=True,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "RecoveryWorker: scan cycle error — %s", exc, exc_info=True
                )

            await asyncio.sleep(self._scan_interval)

        logger.info("RecoveryWorker stopped")

    # ------------------------------------------------------------------
    # Blackboard scanning
    # ------------------------------------------------------------------

    async def scan_blackboard(self) -> List[RecoveryCandidate]:
        """Scan Redis for items at any ownership scope that may need recovery.

        Uses ``SCAN`` across job, chunk, and segment key patterns. For each
        matching hash, reads the current state and applies inclusion/exclusion
        rules.

        Inclusion rules:
        - ``runtime_state == "failed"`` → always include.
        - ``runtime_state == "processing"`` AND inflight key expired → include.

        Exclusion rules:
        - ``queue_state == "queued"`` → skip (already in a queue).
        - ``runtime_state == "processing"`` AND inflight key valid → skip.

        Returns:
            List of :class:`RecoveryCandidate` objects.
        """
        candidates: List[RecoveryCandidate] = []

        for pattern, stages, matcher in (
            ("job:*", JOB_STAGES, _JOB_KEY_RE),
            ("job:*:chunk:*", CHUNK_STAGES, _CHUNK_KEY_RE),
            ("job:*:chunk:*:segment:*", SEGMENT_STAGES, _SEGMENT_KEY_RE),
        ):
            cursor = 0
            while True:
                cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
                for raw_key in keys:
                    key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                    if matcher.match(key) is None:
                        continue
                    try:
                        candidate = await self._build_candidate(key, stages=stages)
                        if candidate is not None:
                            candidates.append(candidate)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "scan_blackboard: error reading key %s — %s", key, exc
                        )
                if cursor == 0:
                    break

        return candidates

    async def _build_candidate(
        self,
        key: str,
        *,
        stages: tuple[str, ...],
    ) -> Optional[RecoveryCandidate]:
        """Parse a scoped key and its Redis hash into a RecoveryCandidate.

        Returns ``None`` when the item should be skipped.
        """
        job_id: Optional[str] = None
        chunk_index: Optional[int] = None
        segment_index: Optional[int] = None

        if match := _SEGMENT_KEY_RE.match(key):
            job_id = match.group("job_id")
            chunk_index = int(match.group("chunk_index"))
            segment_index = int(match.group("segment_index"))
        elif match := _CHUNK_KEY_RE.match(key):
            job_id = match.group("job_id")
            chunk_index = int(match.group("chunk_index"))
        elif match := _JOB_KEY_RE.match(key):
            job_id = match.group("job_id")
        else:
            return None

        raw: dict = await self._redis.hgetall(key)
        if not raw:
            return None

        fields: dict[str, str] = {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }

        queue_state_raw = fields.get("queue_state", QueueState.NONE.value)
        runtime_state_raw = fields.get("runtime_state", RuntimeState.IDLE.value)
        try:
            queue_state = QueueState(queue_state_raw)
            runtime_state = RuntimeState(runtime_state_raw)
        except ValueError:
            logger.error(
                "scan_blackboard: invalid recovery state key=%s queue_state=%r runtime_state=%r",
                key,
                queue_state_raw,
                runtime_state_raw,
            )
            return None

        stage = fields.get("current_stage", fields.get("stage", ""))
        if not stage:
            stage = next(
                (
                    candidate_stage
                    for candidate_stage in stages
                    if fields.get(f"{candidate_stage}_state") == StageState.FAILED.value
                ),
                "",
            )
        if not stage:
            stage = next(
                (
                    candidate_stage
                    for candidate_stage in stages
                    if fields.get(f"{candidate_stage}_state") == StageState.RUNNING.value
                ),
                "",
            )
        if not stage:
            return None

        retry_count = int(fields.get("retry_count", fields.get("retry_count_current_stage", "0")))
        recovery_level = int(fields.get("recovery_level", "0"))
        last_success_stage = fields.get("last_success_stage") or None

        # Skip items already queued — they are being handled.
        if queue_state == QueueState.QUEUED:
            return None

        # Skip items actively being processed with a valid inflight key.
        if runtime_state == RuntimeState.PROCESSING:
            item_id = key  # use the full segment key as item_id
            inflight_valid = await self._blackboard.is_inflight_valid(stage, item_id)
            if inflight_valid:
                return None

        # Include failed items and stale processing items (inflight expired).
        if runtime_state not in (RuntimeState.FAILED, RuntimeState.PROCESSING):
            return None

        return RecoveryCandidate(
            job_id=job_id,
            item_id=key,
            stage=stage,
            queue_state=queue_state,
            runtime_state=runtime_state,
            retry_count=retry_count,
            recovery_level=recovery_level,
            last_success_stage=last_success_stage,
            chunk_index=chunk_index,
            segment_index=segment_index,
            error_code=fields.get("error_code"),
            error_message=fields.get("error_message"),
        )

    # ------------------------------------------------------------------
    # Eligibility check
    # ------------------------------------------------------------------

    async def is_eligible_for_recovery(self, candidate: RecoveryCandidate) -> bool:
        """Return ``True`` when the candidate genuinely needs recovery.

        Eligibility rules:
        - ``queue_state == "queued"`` → **not** eligible (already in queue).
        - ``runtime_state == "processing"`` with valid inflight → **not** eligible.
        - ``runtime_state == "failed"`` → eligible.
        - ``runtime_state == "processing"`` with expired inflight → eligible (stale).

        Args:
            candidate: The :class:`RecoveryCandidate` to evaluate.

        Returns:
            ``True`` when recovery should proceed, ``False`` to skip.
        """
        if candidate.queue_state == QueueState.QUEUED:
            logger.debug(
                "is_eligible: skip item_id=%s — queue_state=queued", candidate.item_id
            )
            return False

        if candidate.runtime_state == RuntimeState.PROCESSING:
            inflight_valid = await self._blackboard.is_inflight_valid(
                candidate.stage, candidate.item_id
            )
            if inflight_valid:
                logger.debug(
                    "is_eligible: skip item_id=%s — processing with valid inflight",
                    candidate.item_id,
                )
                return False
            # Inflight expired → stale processing → eligible.
            logger.info(
                "is_eligible: stale processing item_id=%s stage=%s",
                candidate.item_id,
                candidate.stage,
            )
            return True

        if candidate.runtime_state == RuntimeState.FAILED:
            return True

        return False

    # ------------------------------------------------------------------
    # Recovery decision (retry matrix)
    # ------------------------------------------------------------------

    def decide_recovery_action(self, candidate: RecoveryCandidate) -> RecoveryAction:
        """Apply the retry matrix to produce a :class:`RecoveryAction`.

        Retry matrix rules:
        - ``retry_count == 0`` → retry same stage (first attempt).
        - ``retry_count > 0`` → rollback to previous stage (with floor enforcement).
        - Special: ``qc`` → always retry ``tts`` (not same stage).
        - Special: ``tts`` with ``retry_count > 1`` → rollback to ``translate``.
        - Rollback past floor → terminal failure.

        Args:
            candidate: The :class:`RecoveryCandidate` to decide for.

        Returns:
            A :class:`RecoveryAction` with the chosen ``action_type`` and ``target_stage``.
        """
        stage = candidate.stage
        retry_count = candidate.retry_count

        # --- Bilibili Profile Expired / Blocked ---
        if candidate.error_code == "BilibiliProfileExpiredError":
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage=stage,
                reason=f"Bilibili profile expired at stage {stage} — swapping profile and retrying",
            )

        # --- Special case: qc always retries tts ---
        if stage == "qc":
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage="tts",
                reason="qc failure always retries tts stage",
            )

        # --- Special case: tts — retry same stage on first failure (retry_count <= 1),
        #     rollback to translate on subsequent failures (retry_count > 1).
        if stage == "tts":
            if retry_count <= 1:
                return RecoveryAction(
                    candidate=candidate,
                    action_type="retry_same_stage",
                    target_stage="tts",
                    reason=f"tts retry_count={retry_count} — retrying same stage",
                )
            rollback_target = self._rollback_target(stage)
            if rollback_target is None:
                return RecoveryAction(
                    candidate=candidate,
                    action_type="terminal_failure",
                    target_stage=stage,
                    reason=f"tts rollback past floor ({ROLLBACK_FLOOR}) — terminal failure",
                )
            return RecoveryAction(
                candidate=candidate,
                action_type="rollback",
                target_stage=rollback_target,
                reason="tts retry_count > 1 — rolling back to translate for text re-generation",
            )

        # --- First attempt: retry same stage ---
        if retry_count == 0:
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage=stage,
                reason=f"first recovery attempt at stage {stage} — retrying same stage",
            )

        # --- Stages at or below the rollback floor always retry same stage ---
        if stage in PIPELINE_STAGES:
            stage_idx = PIPELINE_STAGES.index(stage)
            floor_idx = PIPELINE_STAGES.index(ROLLBACK_FLOOR)
            if stage_idx <= floor_idx:
                return RecoveryAction(
                    candidate=candidate,
                    action_type="retry_same_stage",
                    target_stage=stage,
                    reason=(
                        f"stage {stage} is at/below rollback floor ({ROLLBACK_FLOOR}) "
                        f"— retrying same stage"
                    ),
                )

        # --- Subsequent attempts: rollback to previous stage ---
        rollback_target = self._rollback_target(stage)
        if rollback_target is None:
            return RecoveryAction(
                candidate=candidate,
                action_type="terminal_failure",
                target_stage=stage,
                reason=(
                    f"rollback from {stage} would go past floor ({ROLLBACK_FLOOR}) "
                    f"— terminal failure after {retry_count} attempts"
                ),
            )

        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage=rollback_target,
            reason=(
                f"retry_count={retry_count} at stage {stage} "
                f"— rolling back to {rollback_target}"
            ),
        )

    def _rollback_target(self, stage: str) -> Optional[str]:
        """Return the previous stage in the pipeline, or ``None`` if at/below floor.

        Args:
            stage: Current stage name.

        Returns:
            Previous stage name, or ``None`` when rollback is not permitted.
        """
        if stage not in PIPELINE_STAGES:
            logger.warning("_rollback_target: unknown stage %r", stage)
            return None

        current_idx = PIPELINE_STAGES.index(stage)
        floor_idx = PIPELINE_STAGES.index(ROLLBACK_FLOOR)

        # The rollback target is the previous stage.  If that would land before
        # the floor (i.e. target_idx < floor_idx), rollback is not permitted.
        target_idx = current_idx - 1
        if target_idx < floor_idx:
            return None

        return PIPELINE_STAGES[target_idx]

    # ------------------------------------------------------------------
    # Recovery execution
    # ------------------------------------------------------------------

    async def execute_recovery(self, action: RecoveryAction) -> None:
        """Execute a recovery action: acquire dedup lock, requeue, update state, audit.

        Uses Redis ``SET NX`` to acquire a per-item recovery lock (TTL 30s) so
        that concurrent RecoveryWorker instances cannot double-recover the same item.

        Steps:
        1. Acquire ``recovery_lock:{item_id}`` via SET NX.
        2. If lock not acquired → skip (already being recovered).
        3. Push a queue-contract payload to ``queue:{target_stage}`` via RPUSH.
        4. Set the item's `queue_state=queued`.
        5. Write audit trail.

        Args:
            action: The :class:`RecoveryAction` to execute.
        """
        candidate = action.candidate

        if action.action_type == "terminal_failure":
            logger.warning(
                "execute_recovery: terminal_failure item_id=%s stage=%s reason=%s",
                candidate.item_id,
                candidate.stage,
                action.reason,
            )
            await write_audit_trail(self._redis, action)
            return

        # Acquire dedup lock.
        lock_key = recovery_lock_key(candidate.item_id)
        acquired = await self._redis.set(lock_key, "1", nx=True, ex=_RECOVERY_LOCK_TTL)
        if not acquired:
            logger.debug(
                "execute_recovery: lock not acquired for item_id=%s — skipping",
                candidate.item_id,
            )
            return

        try:
            # Handle profile swap if needed
            if candidate.error_code == "BilibiliProfileExpiredError":
                await self._handle_profile_swap(candidate)

            # Enqueue to target stage queue.
            payload = self._build_queue_payload(candidate, action.target_stage)
            await self._blackboard.enqueue_stage_item(action.target_stage, payload)
            logger.info(
                "execute_recovery: requeued item_id=%s to stage=%s action=%s",
                candidate.item_id,
                action.target_stage,
                action.action_type,
            )

            await self._mark_candidate_retry_scheduled(candidate)
            await self._mark_candidate_queued(candidate)

            # Write audit trail.
            await write_audit_trail(self._redis, action)

        except Exception as exc:
            logger.error(
                "execute_recovery: failed for item_id=%s — %s",
                candidate.item_id,
                exc,
                exc_info=True,
            )
            raise

    def _build_queue_payload(self, candidate: RecoveryCandidate, stage: str) -> dict[str, object]:
        payload: dict[str, object] = {
            "job_id": candidate.job_id,
            "item_id": self._target_item_id(candidate, stage),
        }

        schema = QUEUE_ITEM_SCHEMAS.get(stage)
        if schema is not None:
            if schema.scope.value in {"chunk", "segment"}:
                if candidate.chunk_index is None:
                    raise ValueError(
                        f"chunk_index is required to requeue {stage} for candidate {candidate.item_id}"
                    )
                payload["chunk_index"] = candidate.chunk_index
            if schema.scope.value == "segment":
                if candidate.segment_index is None:
                    raise ValueError(
                        f"segment_index is required to requeue {stage} for candidate {candidate.item_id}"
                    )
                payload["segment_index"] = candidate.segment_index
            validate_queue_item(stage, payload)

        return payload

    def _target_item_id(self, candidate: RecoveryCandidate, stage: str) -> str:
        schema = QUEUE_ITEM_SCHEMAS.get(stage)
        if schema is None:
            return candidate.item_id
        if schema.scope.value == "job":
            return candidate.job_id
        if schema.scope.value == "chunk":
            if candidate.chunk_index is None:
                raise ValueError(
                    f"chunk_index is required to build chunk item_id for stage {stage}"
                )
            return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}"
        if schema.scope.value == "segment":
            if candidate.chunk_index is None or candidate.segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index are required to build segment item_id for stage {stage}"
                )
            return (
                f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:segment:{candidate.segment_index}"
            )
        return candidate.item_id

    async def _mark_candidate_retry_scheduled(self, candidate: RecoveryCandidate) -> None:
        current = await self._blackboard.get_stage_state(
            candidate.job_id,
            candidate.stage,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )
        if current not in {StageState.RUNNING, StageState.FAILED}:
            return
        await self._blackboard.set_stage_state(
            candidate.job_id,
            candidate.stage,
            current,
            StageState.RETRY_SCHEDULED,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )

    async def _handle_profile_swap(self, candidate: RecoveryCandidate) -> None:
        """Mark old profile as expired and assign a new one from the pool."""
        job_data = await self._redis.hgetall(f"job:{candidate.job_id}")
        old_profile_id = job_data.get(b"profile_id", b"").decode()
        
        from sever.services.bilibili_service import BilibiliService
        
        service = BilibiliService()
        if old_profile_id:
            await service.mark_failed(int(old_profile_id), reason="expired")
            logger.info("recovery: job_id=%s marked profile_id=%s as EXPIRED", candidate.job_id, old_profile_id)
            
        # Get a new healthy profile
        new_account = await service.get_account_for_task(min_tier="guest")
        if new_account:
            new_profile_id = str(new_account["id"])
            await self._blackboard.set_job_fields(candidate.job_id, {"profile_id": new_profile_id})
            logger.info("recovery: job_id=%s assigned NEW profile_id=%s", candidate.job_id, new_profile_id)
        else:
            logger.error("recovery: job_id=%s failed to find any healthy Bilibili profile in pool!", candidate.job_id)

    async def _mark_candidate_queued(self, candidate: RecoveryCandidate) -> None:
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._blackboard.set_segment_fields(
                candidate.job_id,
                candidate.chunk_index,
                candidate.segment_index,
                {"queue_state": QueueState.QUEUED.value},
            )
            return
        if candidate.chunk_index is not None:
            await self._blackboard.set_chunk_fields(
                candidate.job_id,
                candidate.chunk_index,
                {"queue_state": QueueState.QUEUED.value},
            )
            return
        await self._blackboard.set_job_fields(candidate.job_id, {"queue_state": QueueState.QUEUED.value})
