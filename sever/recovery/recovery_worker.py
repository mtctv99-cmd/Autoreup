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
from bisect import bisect_right
from dataclasses import asdict
import json
import logging
import time
from pathlib import Path
from typing import List, Optional
from uuid import uuid4

import redis.asyncio as aioredis

from sever.core.contracts import (
    normalize_target_languages,
    recovery_item_aliases,
)
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import CHUNK_STAGES, JOB_STAGES, QUEUE_ITEM_SCHEMAS, SEGMENT_STAGES
from sever.core.event_emitter import EventEmitter
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import job_key, lang_field, stage_queue_keys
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
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.recovery import recovery_executor
from sever.recovery.snapshot import QueueIndex, RecoverySnapshotBuilder, read_queue_index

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
        self._queue_cache: QueueIndex = {}
        self._active_jobs: set[str] = set()
        self._all_jobs: set[str] = set()
        # Watchdogs: the heartbeat thread keeps reporting "alive" even when the
        # scan loop is wedged inside a probe, so bound both levels.
        self._scan_timeout = 180.0
        self._candidate_timeout = 60.0
        self._segment_scan_timeout = 30.0

    def _cached_job_is_active(self, job_id: str) -> bool:
        return job_id in self._active_jobs

    def _cached_job_is_authoritative(self, job_id: str) -> bool:
        return job_id in self._all_jobs

    async def _cached_queue_contains(self, stage: str, item_id: str) -> bool:
        """Queue membership at the observed job revision using the cycle index."""
        base = stage.partition(":")[0]
        job_id = item_id.removeprefix("job:").partition(":")[0]
        revision = self._queue_revisions.get((job_id, base)) if hasattr(self, "_queue_revisions") else None
        if revision is None:
            bb = getattr(self, "_blackboard", None)
            fields = await bb.get_job_fields(job_id) if bb is not None else {}
            revision = fields.get("revision:" + base, "0")
            if hasattr(self, "_queue_revisions"):
                self._queue_revisions[job_id, base] = revision
        return await RecoverySnapshotBuilder(self._redis, self._blackboard if hasattr(self, "_blackboard") else None,
                                             queue_cache=self._queue_cache).queue_contains_item(stage, item_id, revision)

    async def _refresh_queue_cache(self) -> None:
        """One read per physical queue; publish only a complete cycle index."""
        self._queue_cache = {
            physical: await read_queue_index(self._redis, physical, base)
            for base in QUEUE_ITEM_SCHEMAS for physical in stage_queue_keys(base)
        }
        self._queue_revisions: dict[tuple[str, str], str] = {}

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

    async def _retry_hold_ttl(self, candidate: RecoveryCandidate) -> int:
        """Read translate hold aliases; return -1 for an existing persistent hold."""
        if candidate.stage.partition(":")[0] != "translate":
            return max(0, await self._redis.ttl(f"retry:hold:{candidate.item_id}"))
        fields = await self._blackboard.get_job_fields(candidate.job_id)
        if fields.get("translation_retry_at"):
            return 0  # Provider probes have their own schedule and circuit breaker.
        languages = normalize_target_languages(fields)
        remaining = 0
        for alias in recovery_item_aliases(candidate.stage, candidate.item_id, languages=languages):
            key = f"retry:hold:{alias}"
            ttl = await self._redis.ttl(key)
            if ttl in {-1, 0} and await self._redis.exists(key):
                if ttl == -1:
                    return -1
                ttl = 1  # An existing hold with less than one second still protects admission.
            remaining = max(remaining, ttl)
        return remaining

    async def _replay_missing_audio_cache(self, job_id: str, fields: dict[str, str]) -> None:
        if (fields.get("recovery_terminal_reason") != "operator_cached_downstream_review:audio_chunk_replay"
                or fields.get("recovery_terminal") != "true"
                or fields.get("recovery_terminal_stage") != "audio_chunk"
                or fields.get("status") != "running"
                or fields.get("audio_chunk_state") != "failed"
                or fields.get("download_state") != "done" or fields.get("watermark_state") != "done"
                or fields.get("audio_replay_source_dir") or fields.get("queue_state") not in (None, "", "none")
                or fields.get("runtime_state") not in (None, "", "idle", "failed")):
            return
        if any(value not in ("", "pending") for key, value in fields.items()
               if key.partition(":")[0] in {"stt_state", "translate_state", "tts_state", "overlay_chunk_state",
                                             "final_concat_state", "publish_state", "upload_state"}):
            return
        if any(value for key, value in fields.items()
               if key.startswith(("final_video_path", "uploaded_at", "upload_status", "manifest_path", "edit_revision"))):
            return
        try:
            if int(fields.get("num_chunks", "0")) <= 0:
                return
        except ValueError:
            return
        output = Path(fields.get("output_dir", ""))
        source = Path(fields.get("video_path", ""))
        if (not output.is_absolute() or not output.is_dir() or not source.is_file()
                or not source.resolve().is_relative_to(output.resolve())):
            return
        if any(p.name == job_id or p.name.startswith(job_id + "_")
               for p in Path("data/upload_queue").glob(f"*/*/{job_id}*")):
            return

        fresh_dir = output / "revisions" / f"audio-replay-{uuid4().hex}"
        if await self._blackboard.schedule_missing_audio_replay(job_id, fields, str(fresh_dir)):
            logger.info("RecoveryWorker: queued isolated audio replay for job %s; previous cache retained", job_id)

    async def _recover_job_holds(self) -> None:
        # ponytail: pipeline over active jobs only; add a due-time index if this stops fitting the scan budget.
        job_ids = sorted(await self._blackboard.get_active_job_ids())
        pipe = self._redis.pipeline(transaction=False)
        for job_id in job_ids:
            pipe.hgetall(job_key(job_id))
        now = time.time()
        for job_id, raw in zip(job_ids, await pipe.execute()):
            fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                      for k, v in raw.items()}
            if fields.get("audio_replay_source_dir"):
                parked = fields.get("pipeline_slot_released") == "true"
                reconcile = fields.get("status") == "interrupted" or not fields.get("audio_replay_admission")
                if (parked or reconcile) and await self._blackboard.schedule_missing_audio_replay(
                    job_id, fields, resume=reconcile,
                ):
                    logger.info("RecoveryWorker: restored parked audio replay for job %s", job_id)
            if fields.get("error_code") == "CachedAudioReviewRequired":
                await self._replay_missing_audio_cache(job_id, fields)
                continue
            if fields.get("error_code") not in {"TranslationProviderWait", "TranslationProviderProbeQueued"}:
                continue
            try:
                if not 0 < float(fields.get("translation_retry_at") or 0) <= now:
                    continue
            except ValueError:
                continue
            candidate = RecoveryCandidate(
                job_id, f"{job_id}:translate", "translate", QueueState.NONE, RuntimeState.IDLE,
                0, 0, None, None, None,
            )
            decision = classify(await self._build_classifier_input(candidate))
            if decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE and decision.translation_revision is not None:
                await recovery_executor.execute_decision(
                    self._redis, self._blackboard, self._event_emitter, decision, candidate,
                )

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
                await asyncio.wait_for(self._recover_job_holds(), timeout=self._candidate_timeout)
            except Exception:
                logger.exception("RecoveryWorker: job hold recovery pass failed")

            try:
                # A single stuck probe (ffprobe on a huge file, a wedged
                # subprocess) used to freeze the whole loop for hours while the
                # heartbeat kept reporting the worker alive. Bound every cycle.
                scan_started = time.monotonic()
                candidates = await asyncio.wait_for(
                    self.scan_blackboard(), timeout=self._scan_timeout,
                )
                logger.debug("RecoveryWorker scan found %d candidates", len(candidates))

                scan_seconds = time.monotonic() - scan_started
                cycle_counts, phases = await self._execute_candidate_batch(candidates)
                series_started = time.monotonic()
                try:
                    await asyncio.wait_for(
                        self._reconcile_series_stalls(),
                        timeout=self._candidate_timeout,
                    )
                except asyncio.TimeoutError:
                    logger.warning("RecoveryWorker: series reconcile timed out after %.0fs", self._candidate_timeout)
                except Exception as exc:
                    logger.warning("RecoveryWorker: reconcile series stalls failed: %s", exc)

                logger.info("RecoveryWorker cycle scan=%.3fs snapshot=%.3fs classify=%.3fs execute=%.3fs series=%.3fs progress=%s",
                            scan_seconds, phases["snapshot"], phases["classify"], phases["execute"],
                            time.monotonic() - series_started, cycle_counts)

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

    async def _execute_candidate_batch(self, candidates):
        key = "sv2:recovery:execution_cursor"
        ordered = sorted(candidates, key=lambda c: (c.stage, c.item_id))
        ids = [(c.stage, c.item_id) for c in ordered]
        raw = await asyncio.wait_for(self._redis.get(key), 5)
        offset = bisect_right(ids, tuple(json.loads(raw))) if raw else 0
        counts = dict.fromkeys(("scanned", "visited", "skipped", "requeue_same_stage", "rollback_to_stage",
                                "defer", "terminal_failure", "cleanup_stale_queue", "errors"), 0)
        counts["scanned"] = len(ordered)
        phases = dict.fromkeys(("snapshot", "classify", "execute"), 0.0)
        deadline = time.monotonic() + self._candidate_timeout
        rotated = ordered[offset:] + ordered[:offset]
        limit = getattr(self, "_candidate_batch", 64)
        segments = [candidate for candidate in rotated if candidate.segment_index is not None]
        others = [candidate for candidate in rotated if candidate.segment_index is None]
        batch = (segments[:max(1, limit // 2)] + others + segments[max(1, limit // 2):])[:limit]
        for candidate in batch:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Advance before probing so one repeatedly wedged item cannot starve the tail after restart.
            await asyncio.wait_for(self._redis.set(key, json.dumps([candidate.stage, candidate.item_id])),
                                   min(5, remaining))
            counts["visited"] += 1
            phase = "snapshot"
            started = time.monotonic()
            try:
                async with asyncio.timeout(max(0, deadline - started)):
                    hold_ttl = await self._retry_hold_ttl(candidate)
                    if hold_ttl > 0 or hold_ttl == -1:
                        counts["skipped"] += 1
                        if candidate.segment_index is not None:
                            await self._redis.hdel("sv2:recovery:segment_pending", candidate.item_id)
                        continue
                    clf_input = await self._build_classifier_input(candidate)
                    phases[phase] += time.monotonic() - started
                    phase, started = "classify", time.monotonic()
                    decision = classify(clf_input)
                    self._bump_decision_counter(decision.decision_type, counts)
                    phases[phase] += time.monotonic() - started
                    phase, started = "execute", time.monotonic()
                    await recovery_executor.execute_decision(self._redis, self._blackboard, self._event_emitter,
                                                             decision, candidate)
            except Exception:
                counts["errors"] += 1
                logger.warning("RecoveryWorker: %s failed for %s", phase, candidate.item_id, exc_info=True)
            finally:
                phases[phase] += time.monotonic() - started
            if candidate.segment_index is not None:
                await asyncio.wait_for(self._redis.hdel("sv2:recovery:segment_pending", candidate.item_id), 5)
        return counts, phases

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

        # DONE overlays still need reconciliation when their file disappears.
        chunk_candidates_keys: list[str] = []
        lanes_by_job: dict[str, list[str]] = {}
        chunk_filter_fields = ["queue_state", "runtime_state", "stt_state", "translate_state"]
        for ci in range(0, len(chunk_keys), 500):
            batch = chunk_keys[ci : ci + 500]
            active_batch = [k for k in batch if (not active_jobs or k.split(":")[1] in active_jobs)]
            if not active_batch:
                continue
            pipe = self._redis.pipeline()
            if hasattr(pipe, "hmget"):
                for jid in {key.split(":", 2)[1] for key in active_batch} - lanes_by_job.keys():
                    lanes_by_job[jid] = normalize_target_languages(await self._blackboard.get_job_fields(jid))
                for ck in active_batch:
                    lanes = lanes_by_job[ck.split(":", 2)[1]]
                    pipe.hmget(ck, chunk_filter_fields + [
                        lang_field(field, lang) for lang in lanes for field in ("overlay_chunk_state", "overlay_chunk_path")
                    ])
                results = await pipe.execute()
                for ck, d in zip(active_batch, results):
                    vals = [v.decode() if isinstance(v, bytes) else (v or "") for v in d]
                    queue_state, runtime_state, stt_state, translate_state, *overlays = vals
                    overlay_pairs = list(zip(overlays[::2], overlays[1::2]))
                    if any(state == "done" and (not path or not Path(path).is_file()) for state, path in overlay_pairs):
                        chunk_candidates_keys.append(ck)
                        continue
                    stage_states = [stt_state, translate_state, *overlays[::2]]
                    # Include if any state is failed, retry_scheduled, running,
                    # or queue_state is queued.
                    dominated = {"done", "pending", "none", ""}
                    if any(v not in dominated for v in [queue_state, runtime_state, *stage_states]):
                        chunk_candidates_keys.append(ck)
                        continue
                    # Pending without a queue item is a recoverable queue gap.
                    if queue_state != "queued" and "pending" in stage_states:
                        pending = [stage for stage, state in zip(("stt", "translate"), (stt_state, translate_state))
                                   if state == "pending"]
                        pending.extend("overlay_chunk" if lane == "vi" else f"overlay_chunk:{lane}"
                                       for lane, (state, _) in zip(lanes_by_job[ck.split(":", 2)[1]], overlay_pairs)
                                       if state == "pending")
                        for stage in pending:
                            if not await self._cached_queue_contains(stage, ck):
                                chunk_candidates_keys.append(ck)
                                break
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
                for jid in {key.split(":", 2)[1] for key in active_batch} - lanes_by_job.keys():
                    lanes_by_job[jid] = normalize_target_languages(await self._blackboard.get_job_fields(jid))
                lane_fields = []
                for sk in active_batch:
                    lanes = lanes_by_job[sk.split(":", 2)[1]]
                    fields = [(lang_field("tts_state", lang), lang_field("audio_path", lang)) for lang in lanes]
                    lane_fields.append(fields)
                    pipe.hmget(sk, [field for pair in fields for field in pair])
                results = await pipe.execute()
                for sk, fields, values in zip(active_batch, lane_fields, results):
                    # A sibling's audio never proves all target lanes finished.
                    if all(values[j] in {b"done", "done"} and values[j + 1] for j in range(0, len(fields) * 2, 2)):
                        continue
                    seg_candidates_keys.append(sk)
            else:
                seg_candidates_keys.extend(active_batch)

        pending_key = "sv2:recovery:segment_pending"
        pending = await self._redis.hgetall(pending_key)
        if pending:
            for raw in pending.values():
                row = json.loads(raw)
                row["queue_state"], row["runtime_state"] = QueueState(row["queue_state"]), RuntimeState(row["runtime_state"])
                candidates.append(RecoveryCandidate(**row))
        else:
            segment_keys = sorted(seg_candidates_keys + gap_keys)
            cursor_key = "sv2:recovery:segment_cursor"
            last = await self._redis.get(cursor_key) or ""
            offset = bisect_right(segment_keys, last.decode() if isinstance(last, bytes) else last)
            collected = 0
            deadline = time.monotonic() + getattr(self, "_segment_scan_timeout", 30.0)
            for key in segment_keys[offset:] + segment_keys[:offset]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                candidate = None
                try:
                    async with asyncio.timeout(remaining):
                        candidate = await self._builder.build_candidate(key, stages=SEGMENT_STAGES)
                except TimeoutError:
                    await self._redis.set(cursor_key, key)
                    break  # skip the wedged key for this rotation; retry on the next rotation
                except Exception as exc:
                    logger.warning("scan_blackboard: error reading segment key %s -- %s", key, exc)
                if candidate is not None:
                    # Write candidate before moving the cursor. Death between the two may repeat
                    # discovery, but cannot drop work. Drain this slice before scanning the next.
                    await self._redis.hset(pending_key, candidate.item_id, json.dumps(asdict(candidate)))
                    candidates.append(candidate)
                    collected += 1
                await self._redis.set(cursor_key, key)
                if collected >= max(1, getattr(self, "_candidate_batch", 64) // 2):
                    break

        deduped: dict[tuple[str, str], RecoveryCandidate] = {}
        for candidate in candidates:
            deduped[(candidate.stage, candidate.item_id)] = candidate
        filtered = self._filter_shadowed_candidates(list(deduped.values()))
        kept = {(candidate.stage, candidate.item_id) for candidate in filtered}
        for identity, candidate in deduped.items():
            if candidate.segment_index is not None and identity not in kept:
                await self._redis.hdel(pending_key, candidate.item_id)
        return filtered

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
        snapshot = await RecoverySnapshotBuilder(
            self._redis, self._blackboard, queue_cache=getattr(self, "_queue_cache", None),
        ).build_for_candidate(candidate)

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

        candidate.observed_revision = snapshot.job_fields.get(f"revision:{snapshot.stage.partition(':')[0]}", "0")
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
    ) -> bool:
        """Return the executor's terminal-failure admission result."""
        return await recovery_executor._mark_candidate_terminal_failure(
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
