"""RecoveryWorker — periodic blackboard scanner and retry/rollback orchestrator.

Scans Redis for failed or stale job, chunk, and segment items, decides the
correct recovery action per the retry matrix, and requeues items with
deduplication locking.

Delegates candidate building to ``candidate_builder.CandidateBuilder`` and
decision execution to ``recovery_executor`` module functions.

Usage::

    import redis.asyncio as aioredis
    from sever.core.contracts import queue_item_identity, stage_item_aliases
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
import time
from typing import List, Optional

import redis.asyncio as aioredis

from sever.core.contracts import queue_item_identity, stage_item_aliases
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import CHUNK_STAGES, JOB_STAGES, QUEUE_ITEM_SCHEMAS, SEGMENT_STAGES
from sever.core.event_emitter import EventEmitter
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import queue_key
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.recovery.candidate_builder import (
    CandidateBuilder,
    PIPELINE_STAGES,
    _CHUNK_KEY_RE,
    _GAP_KEY_RE,
    _JOB_KEY_RE,
    _SEGMENT_KEY_RE,
)
from sever.recovery.classifier import (
    ClassifierDecision,
    ClassifierDecisionType,
    ClassifierInput,
    classify,
)
from sever.recovery.models import RecoveryAction, RecoveryCandidate
from sever.recovery import recovery_executor
from sever.recovery.snapshot import RecoverySnapshotBuilder

logger = logging.getLogger(__name__)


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
        self._ffmpeg = FFmpegRunner()
        # Cache of queue item_ids, refreshed once per scan cycle. Without it
        # every candidate calls queue_contains_item → LRANGE of the full
        # queue (31k+ tts items) → O(N×M) per cycle — the worker spins at
        # ~100% CPU and never completes a scan.
        self._queue_cache: dict[str, set[str]] = {}
        self._active_jobs: set[str] = set()
        self._all_jobs: set[str] = set()
        # Watchdogs: the heartbeat thread keeps reporting "alive" even when the
        # scan loop is wedged inside a probe, so bound both levels.
        self._scan_timeout = 180.0
        self._candidate_timeout = 60.0

    def _cached_job_is_active(self, job_id: str) -> bool:
        return job_id in self._active_jobs

    def _cached_job_is_authoritative(self, job_id: str) -> bool:
        return job_id in self._all_jobs

    async def _cached_queue_contains(self, stage: str, item_id: str) -> bool:
        """O(1) queue membership from the per-cycle snapshot."""
        base_stage = stage.split(":", 1)[0] if ":" in stage else stage
        ids = self._queue_cache.get(base_stage)
        if ids is None:
            return False
        return bool(stage_item_aliases(stage, item_id) & ids)

    async def _refresh_queue_cache(self) -> None:
        """Snapshot every stage queue's item_ids into a set for this cycle.

        item_ids are normalised by stripping the ``:lang`` suffix, so a check
        for ``job:x:chunk:1:segment:2`` also matches ``...:segment:2:vi``.
        """
        self._queue_cache = {}
        for base_stage in QUEUE_ITEM_SCHEMAS:
            raw_items = await self._redis.lrange(queue_key(base_stage), 0, -1)
            ids: set[str] = set()
            for raw_item in raw_items:
                item = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
                try:
                    payload = json.loads(item)
                except json.JSONDecodeError:
                    continue
                item_id = queue_item_identity(base_stage, payload)
                if not item_id:
                    continue
                ids.add(item_id)
                ids.add(item_id.split(":", 1)[1] if item_id.startswith("job:") else "job:" + item_id)
                # Chunk- and segment-scope queue items carry the language
                # lane as a trailing ":vi"/":th" segment; the candidate id
                # omits it. Without stripping, a queued overlay chunk looks
                # missing and every scan cycle rolls it back to translate.
                head, _, tail = item_id.rpartition(":")
                if base_stage not in {"final_concat", "publish"} and head and tail and not tail.isdigit():
                    ids.add(head)
                    ids.add(head.split(":", 1)[1] if head.startswith("job:") else "job:" + head)
            self._queue_cache[base_stage] = ids

    @property
    def _builder(self) -> CandidateBuilder:
        if not hasattr(self, "_cached_builder") or self._cached_builder is None:
            object.__setattr__(
                self,
                "_cached_builder",
                CandidateBuilder(self._redis, self._blackboard, self._ffmpeg),
            )
        return self._cached_builder

    @_builder.setter
    def _builder(self, val: CandidateBuilder) -> None:
        object.__setattr__(self, "_cached_builder", val)  # noqa: B010

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main recovery loop.

        Runs while ``self._running`` is ``True``.  Each cycle:
        1. Calls :meth:`scan_blackboard` to find candidates.
        2. For each candidate: builds classifier input -> classifies -> executes.
        3. Sleeps ``scan_interval`` seconds before the next cycle.

        Scan errors are caught and logged without crashing the loop.

        Notes:
            * Default scan interval is **30 seconds** (configurable via
              ``RecoveryWorker.__init__(scan_interval=...)``).
            * Deduplication: candidates are deduped by ``(stage, item_id)``
              after SCAN.  Downstream candidates blocked by an upstream
              artifact redo are suppressed via
              :meth:`_filter_shadowed_candidates`.
        """
        logger.info("RecoveryWorker started (scan_interval=%ds)", self._scan_interval)
        while self._running:
            try:
                # The worker Redis client is created without socket_timeout, so
                # a stalled reply would otherwise hang this coroutine forever
                # while the heartbeat task (separate connection) looks healthy.
                await asyncio.wait_for(self._redis.ping(), timeout=10.0)
            except asyncio.TimeoutError:
                logger.error("RecoveryWorker: Redis ping timed out after 10s, sleeping 30s")
                await asyncio.sleep(30)
                continue
            except Exception:
                logger.warning("RecoveryWorker: Redis unreachable, sleeping 30s")
                await asyncio.sleep(30)
                continue

            try:
                # A single stuck probe (ffprobe on a huge file, a wedged
                # subprocess) used to freeze the whole loop for hours while the
                # heartbeat kept reporting the worker alive. Bound every cycle.
                candidates = await asyncio.wait_for(
                    self.scan_blackboard(), timeout=self._scan_timeout,
                )
                logger.debug("RecoveryWorker scan found %d candidates", len(candidates))

                cycle_counts: dict[str, int] = {
                    "scanned": len(candidates),
                    "skipped": 0,
                    "requeue_same_stage": 0,
                    "rollback_to_stage": 0,
                    "defer": 0,
                    "terminal_failure": 0,
                    "cleanup_stale_queue": 0,
                    "errors": 0,
                }

                for candidate in candidates:
                    try:
                        # Retry storm: skip candidates whose hold key is active.
                        hold_key = f"retry:hold:{candidate.item_id}"
                        hold_ttl = await asyncio.wait_for(self._redis.ttl(hold_key), timeout=5.0)
                        if hold_ttl > 0:
                            cycle_counts["skipped"] += 1
                            logger.debug(
                                "skip %s, hold active (%ds remaining)",
                                candidate.item_id, hold_ttl,
                            )
                            continue

                        clf_input = await asyncio.wait_for(
                            self._build_classifier_input(candidate),
                            timeout=self._candidate_timeout,
                        )
                        decision = classify(clf_input)
                        self._bump_decision_counter(decision.decision_type, cycle_counts)
                        await asyncio.wait_for(
                            recovery_executor.execute_decision(
                                self._redis,
                                self._blackboard,
                                self._event_emitter,
                                decision,
                                candidate,
                            ),
                            timeout=self._candidate_timeout,
                        )
                    except asyncio.TimeoutError:
                        cycle_counts["errors"] += 1
                        logger.warning(
                            "RecoveryWorker: candidate %s timed out after %.0fs — skipping this cycle",
                            candidate.item_id, self._candidate_timeout,
                        )
                    except Exception as exc:  # noqa: BLE001
                        cycle_counts["errors"] += 1
                        logger.error(
                            "RecoveryWorker: error processing candidate item_id=%s: %s",
                            candidate.item_id,
                            exc,
                            exc_info=True,
                        )

                cycle_has_activity = (
                    cycle_counts["scanned"] > 0
                    or cycle_counts["errors"] > 0
                )
                log_cycle = logger.info if cycle_has_activity else logger.debug
                log_cycle(
                    "RecoveryWorker cycle: scanned=%d skipped=%d requeue=%d rollback=%d "
                    "defer=%d terminal=%d cleanup=%d errors=%d",
                    cycle_counts["scanned"],
                    cycle_counts["skipped"],
                    cycle_counts["requeue_same_stage"],
                    cycle_counts["rollback_to_stage"],
                    cycle_counts["defer"],
                    cycle_counts["terminal_failure"],
                    cycle_counts["cleanup_stale_queue"],
                    cycle_counts["errors"],
                )

                try:
                    await asyncio.wait_for(
                        self._reconcile_series_stalls(),
                        timeout=self._candidate_timeout,
                    )
                except asyncio.TimeoutError:
                    logger.warning("RecoveryWorker: series reconcile timed out after %.0fs", self._candidate_timeout)
                except Exception as exc:
                    logger.warning("RecoveryWorker: reconcile series stalls failed: %s", exc)

                try:
                    await asyncio.wait_for(
                        self._reconcile_tts_gaps(),
                        timeout=300.0,
                    )
                except asyncio.TimeoutError:
                    logger.warning("RecoveryWorker: tts/overlay gap reconcile timed out after 300s")
                except Exception as exc:
                    logger.warning("RecoveryWorker: tts/overlay gap reconcile failed: %s", exc)

                if time.monotonic() - getattr(self, "_last_stuck_sweep", 0.0) >= 300.0:
                    try:
                        await asyncio.wait_for(
                            self._reconcile_stuck_jobs(),
                            timeout=120.0,
                        )
                        self._last_stuck_sweep = time.monotonic()
                    except asyncio.TimeoutError:
                        logger.warning("RecoveryWorker: stuck-job sweep timed out after 120s")
                    except Exception as exc:
                        logger.warning("RecoveryWorker: stuck-job sweep failed: %s", exc)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "RecoveryWorker: scan cycle error -- %s", exc, exc_info=True
                )

            await asyncio.sleep(self._scan_interval)

        logger.info("RecoveryWorker stopped")

    @staticmethod
    def _bump_decision_counter(decision_type: ClassifierDecisionType, counters: dict[str, int]) -> None:
        """Increment the appropriate cycle counter for a classifier decision."""
        if decision_type == ClassifierDecisionType.SKIP:
            counters["skipped"] += 1
        elif decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE:
            counters["requeue_same_stage"] += 1
        elif decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            counters["rollback_to_stage"] += 1
        elif decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
            counters["defer"] += 1
        elif decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
            counters["terminal_failure"] += 1
        elif decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE:
            counters["cleanup_stale_queue"] += 1

    async def _reconcile_tts_gaps(self) -> None:
        """Heal TTS/overlay items lost between a restart and their worker pop."""
        from sever.recovery.tts_gap_reconciler import reconcile_active_jobs

        totals = await reconcile_active_jobs(
            self._redis, self._blackboard, max_jobs=2
        )
        if totals.get("jobs"):
            logger.info(
                "RecoveryWorker tts-gap reconcile: jobs=%d marked=%d tts_emitted=%d overlay_pushed=%d watermark_pushed=%d",
                totals["jobs"], totals["marked"],
                totals["tts_emitted"], totals["overlay_pushed"], totals["watermark_pushed"],
            )

    async def _reconcile_stuck_jobs(self) -> None:
        """Reconcile non-terminal jobs that fell outside ``jobs:active``."""
        from sever.recovery.stuck_job_sweeper import reconcile_stuck_jobs

        totals = await reconcile_stuck_jobs(
            self._blackboard, max_jobs=20
        )
        if totals.get("jobs"):
            logger.info(
                "RecoveryWorker stuck-job sweep: scanned=%d jobs=%d reactivated=%d "
                "requeued=%d completed=%d uploaded=%d skipped=%d errors=%d backlog=%d",
                totals["scanned"], totals["jobs"], totals["reactivated"],
                totals["requeued"], totals["completed"], totals["uploaded"],
                totals["skipped"], totals["errors"], totals["overlay_backlog"],
            )

    async def _reconcile_series_stalls(self) -> None:
        """Scan active series indexes for finished downstream episodes blocked by dead upstream episodes."""
        from sever.recovery.series_doctor import check_and_heal_series_dependency, _has_active_inflight
        from sever.core.keys import series_episodes_key
        active_jobs = getattr(self, "_active_jobs", None) or set()
        checked_series: set[str] = set()
        for jid in list(active_jobs)[:50]:
            jf = await self._blackboard.get_job_fields(jid)
            skey = jf.get("series_key") or jf.get("source_id")
            if not skey or skey in checked_series:
                continue
            ep_raw = jf.get("episode_number")
            if not ep_raw or jf.get("final_concat_state") != "done":
                continue
            checked_series.add(skey)
            try:
                ep_num = int(ep_raw)
            except ValueError:
                continue
            zkey = series_episodes_key(skey)
            earlier = await self._redis.zrangebyscore(zkey, "-inf", ep_num - 1)
            for raw_b in earlier:
                bid = raw_b.decode() if isinstance(raw_b, bytes) else str(raw_b)
                bj = await self._blackboard.get_job_fields(bid)
                if bj.get("status") in ("uploaded", "completed", "done") or bj.get("publish_state") == "done":
                    continue
                has_inf, _ = await _has_active_inflight(self._redis, bid)
                if not has_inf:
                    await check_and_heal_series_dependency(self._blackboard, self._redis, bid, skey, waiting_job_id=jid)

    # ------------------------------------------------------------------
    # Blackboard scanning
    # ------------------------------------------------------------------

    async def scan_blackboard(self) -> List[RecoveryCandidate]:
        """Scan Redis for items at any ownership scope that may need recovery.

        Uses ``SCAN`` across job, chunk, and segment key patterns. For each
        matching hash, reads the current state and applies inclusion/exclusion
        rules.

        Inclusion rules:
        - ``runtime_state == "failed"`` -> always include.
        - ``runtime_state == "processing"`` AND inflight key expired -> include.

        Exclusion rules:
        - ``queue_state == "queued"`` -> skip (already in a queue).
        - ``runtime_state == "processing"`` AND inflight key valid -> skip.

        Returns:
            List of :class:`RecoveryCandidate` objects.
        """
        candidates: List[RecoveryCandidate] = []

        # Snapshot queues once per cycle — candidates consult the cache via
        # the injected queue-lookup instead of LRANGE-ing a 31k-item queue
        # per candidate.
        await self._refresh_queue_cache()
        self._builder.queue_lookup = self._cached_queue_contains
        try:
            self._active_jobs = await self._blackboard.get_active_job_ids()
            self._all_jobs = await self._blackboard.get_all_job_ids()
            self._builder.job_is_active = self._cached_job_is_active
            self._builder.job_is_authoritative = self._cached_job_is_authoritative
        except TypeError:
            # Test doubles that stub individual methods may not provide the
            # bulk job-set readers — fall back to per-call membership checks.
            self._builder.job_is_active = None
            self._builder.job_is_authoritative = None

        if hasattr(self._builder, "_terminal_cache"):
            self._builder._terminal_cache.clear()

        active_jobs = getattr(self, "_active_jobs", None) or set()
        all_jobs = getattr(self, "_all_jobs", None) or set()

        job_keys: list[str] = []
        chunk_keys: list[str] = []
        seg_keys: list[str] = []
        gap_keys: list[str] = []

        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(cursor=cursor, match="job:*", count=5000)
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                # Fast job-id extraction without regex for the hot loop
                parts = key.split(":")
                jid = parts[1] if len(parts) >= 2 else ""
                # Skip keys not belonging to active or authoritative jobs
                if active_jobs and jid not in active_jobs:
                    if all_jobs and jid not in all_jobs:
                        continue
                if _SEGMENT_KEY_RE.match(key):
                    seg_keys.append(key)
                elif _CHUNK_KEY_RE.match(key):
                    chunk_keys.append(key)
                elif _JOB_KEY_RE.match(key):
                    job_keys.append(key)
                elif _GAP_KEY_RE.match(key):
                    gap_keys.append(key)
            if cursor == 0:
                break

        for key in job_keys:
            jid = key.split(":")[1]
            if await self._job_is_terminal(jid):
                continue
            try:
                candidate = await self._builder.build_candidate(key, stages=JOB_STAGES)
                if candidate is not None:
                    candidates.append(candidate)
            except Exception as exc:  # noqa: BLE001
                logger.warning("scan_blackboard: error reading job key %s -- %s", key, exc)

        # Pre-filter chunks: only process chunks that have a non-done, non-pending stage
        chunk_candidates_keys: list[str] = []
        _CHUNK_FILTER_FIELDS = [
            "stt_state", "translate_state", "overlay_chunk_state",
            "overlay_chunk_state:km", "overlay_chunk_state:th",
            "queue_state", "runtime_state",
        ]
        for ci in range(0, len(chunk_keys), 500):
            batch = chunk_keys[ci : ci + 500]
            active_batch = [k for k in batch if (not active_jobs or k.split(":")[1] in active_jobs)]
            if not active_batch:
                continue
            pipe = self._redis.pipeline()
            if hasattr(pipe, "hmget"):
                for ck in active_batch:
                    pipe.hmget(ck, _CHUNK_FILTER_FIELDS)
                results = await pipe.execute()
                for ck, d in zip(active_batch, results):
                    vals = [v.decode() if v else "" for v in d]
                    # Include if any state is failed, retry_scheduled, running,
                    # or queue_state is queued.
                    dominated = {"done", "pending", "none", ""}
                    if any(v not in dominated for v in vals):
                        chunk_candidates_keys.append(ck)
                        continue
                    # A stage sitting at "pending" with no queue item is exactly
                    # the queue-gap case. The old filter dropped it, so a chunk
                    # whose only unfinished stage was pending could never be
                    # rescued and the job sat until the stuck monitor fired.
                    queue_state = vals[_CHUNK_FILTER_FIELDS.index("queue_state")]
                    stage_states = [
                        vals[i] for i, name in enumerate(_CHUNK_FILTER_FIELDS)
                        if name not in {"queue_state", "runtime_state"}
                    ]
                    if queue_state != "queued" and "pending" in stage_states:
                        is_in_queue = False
                        for st in ("overlay_chunk", "translate", "stt"):
                            if await self._cached_queue_contains(st, ck):
                                is_in_queue = True
                                break
                        if not is_in_queue:
                            chunk_candidates_keys.append(ck)
            else:
                chunk_candidates_keys.extend(active_batch)

        for key in chunk_candidates_keys:
            try:
                candidate = await self._builder.build_candidate(key, stages=CHUNK_STAGES)
                if candidate is not None:
                    candidates.append(candidate)
            except Exception as exc:  # noqa: BLE001
                logger.warning("scan_blackboard: error reading chunk key %s -- %s", key, exc)

        # Fast pipelined pre-filter for segment keys to avoid scanning 300k+ finished segments sequentially
        seg_candidates_keys: list[str] = []
        batch_size = 5000
        for i in range(0, len(seg_keys), batch_size):
            batch = seg_keys[i : i + batch_size]
            active_batch = [k for k in batch if (not active_jobs or k.split(":")[1] in active_jobs)]
            if not active_batch:
                continue
            pipe = self._redis.pipeline()
            if hasattr(pipe, "hmget"):
                for sk in active_batch:
                    pipe.hmget(
                        sk,
                        [
                            "runtime_state",
                            "tts_state",
                            "audio_path",
                            "audio_path:km",
                            "audio_path:th",
                        ],
                    )
                results = await pipe.execute()
                for sk, d in zip(active_batch, results):
                    rt, tts_st, a_vi, a_km, a_th = d
                    rt_s = rt.decode() if rt else ""
                    tts_s = tts_st.decode() if tts_st else ""
                    # If audio exists or tts_state == done, skip immediately!
                    if a_vi or a_km or a_th or tts_s == "done":
                        continue
                    # If already queued in tts, skip!
                    if await self._cached_queue_contains("tts", sk):
                        continue
                    seg_candidates_keys.append(sk)
            else:
                seg_candidates_keys.extend(active_batch)

        for key in seg_candidates_keys:
            try:
                candidate = await self._builder.build_candidate(key, stages=SEGMENT_STAGES)
                if candidate is not None:
                    candidates.append(candidate)
            except Exception as exc:  # noqa: BLE001
                logger.warning("scan_blackboard: error reading seg key %s -- %s", key, exc)

        for key in gap_keys:
            try:
                candidate = await self._builder.build_candidate(key, stages=SEGMENT_STAGES)
                if candidate is not None:
                    candidates.append(candidate)
            except Exception as exc:  # noqa: BLE001
                logger.warning("scan_blackboard: error reading gap key %s -- %s", key, exc)

        deduped: dict[tuple[str, str], RecoveryCandidate] = {}
        for candidate in candidates:
            deduped[(candidate.stage, candidate.item_id)] = candidate
        return self._filter_shadowed_candidates(list(deduped.values()))

    def _filter_shadowed_candidates(
        self,
        candidates: list[RecoveryCandidate],
    ) -> list[RecoveryCandidate]:
        """Drop downstream recovery candidates blocked by an upstream redo."""
        upstream_job_stage: dict[str, int] = {}
        upstream_chunk_stage: dict[tuple[str, int], int] = {}

        for candidate in candidates:
            stage_index = self._stage_index(candidate.stage)
            if stage_index < 0:
                continue
            if candidate.chunk_index is None and candidate.segment_index is None:
                if candidate.stage in {"final_concat", "publish"}:
                    continue
                current = upstream_job_stage.get(candidate.job_id)
                if current is None or stage_index < current:
                    upstream_job_stage[candidate.job_id] = stage_index
                continue
            if candidate.chunk_index is not None and candidate.segment_index is None:
                current = upstream_chunk_stage.get((candidate.job_id, candidate.chunk_index))
                if current is None or stage_index < current:
                    upstream_chunk_stage[(candidate.job_id, candidate.chunk_index)] = stage_index

        filtered: list[RecoveryCandidate] = []
        for candidate in candidates:
            stage_index = self._stage_index(candidate.stage)
            job_blocker = upstream_job_stage.get(candidate.job_id)
            if (
                job_blocker is not None
                and stage_index > job_blocker
                and not (
                    candidate.chunk_index is None
                    and candidate.segment_index is None
                    and stage_index == job_blocker
                )
            ):
                logger.debug(
                    "scan_blackboard: suppressing downstream candidate item=%s stage=%s "
                    "because job has upstream artifact recovery at %s",
                    candidate.item_id,
                    candidate.stage,
                    PIPELINE_STAGES[job_blocker],
                )
                continue

            if candidate.chunk_index is not None and candidate.segment_index is not None:
                chunk_blocker = upstream_chunk_stage.get((candidate.job_id, candidate.chunk_index))
                if chunk_blocker is not None and stage_index > chunk_blocker:
                    logger.debug(
                        "scan_blackboard: suppressing downstream segment candidate item=%s stage=%s "
                        "because chunk has upstream artifact recovery at %s",
                        candidate.item_id,
                        candidate.stage,
                        PIPELINE_STAGES[chunk_blocker],
                    )
                    continue
            filtered.append(candidate)
        return filtered

    @staticmethod
    def _stage_index(stage: str) -> int:
        try:
            return PIPELINE_STAGES.index(stage)
        except ValueError:
            return -1

    # ------------------------------------------------------------------
    # Eligibility check
    # ------------------------------------------------------------------

    async def _build_classifier_input(self, candidate: RecoveryCandidate) -> ClassifierInput:
        """Assemble a :class:`ClassifierInput` from a :class:`RecoveryCandidate`.

        Enriches the candidate through a unified read-only recovery snapshot.
        """
        snapshot = await RecoverySnapshotBuilder(self._redis, self._blackboard).build_for_candidate(candidate)

        logger.debug(
            "classifier snapshot: item=%s stage=%s scope=%s status=%s active=%s state=%s "
            "queue=%s/%s inflight=%s retry=%d ready=%s missing=%s warnings=%s",
            snapshot.item_id,
            snapshot.stage,
            snapshot.scope,
            snapshot.job_status,
            snapshot.job_is_active,
            snapshot.stage_state,
            snapshot.queue_state,
            snapshot.queue_contains_item,
            snapshot.inflight_valid,
            snapshot.retry_count,
            snapshot.readiness.ready,
            snapshot.readiness.missing,
            snapshot.warnings,
        )

        return snapshot.to_classifier_input()

    # ------------------------------------------------------------------
    # Delegation wrappers (backward-compat for tests that bypass __init__)
    # ------------------------------------------------------------------

    def decide_recovery_action(self, candidate: RecoveryCandidate) -> RecoveryAction:
        """Delegate to ``recovery_executor.decide_recovery_action``."""
        return recovery_executor.decide_recovery_action(candidate)

    async def refine_action_with_artifacts(
        self, action: RecoveryAction
    ) -> RecoveryAction:
        """Delegate to ``recovery_executor._refine_action_with_artifacts``."""
        return await recovery_executor._refine_action_with_artifacts(
            self._redis, self._blackboard, action
        )

    async def execute_recovery(self, action: RecoveryAction) -> None:
        """Delegate to ``recovery_executor._execute_recovery``."""
        await recovery_executor._execute_recovery(
            self._redis, self._blackboard, self._event_emitter, action
        )

    async def _execute_decision(
        self,
        decision: ClassifierDecision,
        candidate: RecoveryCandidate,
    ) -> None:
        """Delegate to ``recovery_executor.execute_decision``."""
        await recovery_executor.execute_decision(
            self._redis,
            self._blackboard,
            self._event_emitter,
            decision,
            candidate,
        )

    async def _mark_candidate_terminal_failure(
        self,
        candidate: RecoveryCandidate,
        reason: str,
    ) -> None:
        """Delegate to ``recovery_executor._mark_candidate_terminal_failure``."""
        await recovery_executor._mark_candidate_terminal_failure(
            self._redis, self._blackboard, candidate, reason
        )

    async def _job_is_terminal(self, job_id: str) -> bool:
        """Delegate to builder."""
        return await self._builder._job_is_terminal(job_id)

    async def _promote_from_dependency(
        self,
        candidate: RecoveryCandidate,
        decision: ClassifierDecision,
    ) -> None:
        """Delegate to ``recovery_executor._promote_from_dependency``."""
        await recovery_executor._promote_from_dependency(
            self._redis, self._blackboard, candidate, decision
        )
