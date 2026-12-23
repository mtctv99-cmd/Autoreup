"""Recovery Classifier — pure decision logic for recovery/startup resume.

Produces a :class:`ClassifierDecision` for a given :class:`ClassifierInput`
without performing any Redis mutation.  Execution functions consume the
decision and perform the necessary writes.

Design rule:
    Recovery coordinates exceptional flow. Workers own business truth.
    The classifier must NEVER recommend setting a business stage to ``done``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional

from sever.core.contracts import PIPELINE_STAGES, QUEUE_ITEM_SCHEMAS, QueueItemScope
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState


_SCOPE_RANK: dict[QueueItemScope, int] = {
    QueueItemScope.JOB: 0,
    QueueItemScope.CHUNK: 1,
    QueueItemScope.SEGMENT: 2,
}


class ClassifierDecisionType(str, Enum):
    """Decision produced by the recovery classifier."""

    SKIP = "skip"
    REQUEUE_SAME_STAGE = "requeue_same_stage"
    ROLLBACK_TO_STAGE = "rollback_to_stage"
    DEFER_WAITING_PREREQUISITE = "defer_waiting_prerequisite"
    TERMINAL_FAILURE = "terminal_failure"
    CLEANUP_STALE_QUEUE_STATE = "cleanup_stale_queue_state"
    PROMOTE_FROM_DEPENDENCY = "promote_from_dependency"


@dataclass
class ClassifierInput:
    """All signals the classifier needs to produce a decision.

    Attributes:
        job_id: Unique job identifier.
        item_id: Composite item identifier (e.g. ``"job:abc:chunk:0:segment:1"``).
        stage: Current pipeline stage the item is stuck at.
        scope: ``"job"``, ``"chunk"``, or ``"segment"``.
        job_status: Raw job status string (e.g. ``"running"``, ``"pending"``).
        stage_state: Raw stage state for *stage* (e.g. ``"pending"``, ``"failed"``).
        queue_state: Raw queue_state field value (``"queued"`` / ``"none"``).
        queue_contains_item: Whether the real Redis queue actually contains this item.
        inflight_valid: Whether a non-expired inflight key exists.
        readiness_ready: Whether the stage's prerequisites are satisfied.
        retry_count: Current retry counter for the owning scope.
        attempt: Executor-level retry attempt count (from ``retry:attempt:*`` key).
        recovery_terminal: Whether ``recovery_terminal=true`` is set.
        recovery_deferred: Whether ``recovery_deferred=true`` is set.
        recovery_deferred_stage: The deferred stage name (if deferred).
        chunk_index: Zero-based chunk index, or ``None`` for job-level.
        segment_index: Zero-based segment index, or ``None``.
        error_code: Exception class name, if any.
        error_message: Exception message, if any.
        has_translated_text: Whether the segment already carries translated
            text.  When true, a TTS segment failure must never roll back to
            the job-scoped translate stage (text already exists) nor escalate
            the whole job to terminal failure.
    """

    job_id: str
    item_id: str
    stage: str
    scope: str  # "job" | "chunk" | "segment"
    job_status: str
    stage_state: Optional[str] = None
    queue_state: str = "none"
    queue_contains_item: bool = False
    inflight_valid: bool = False
    readiness_ready: bool = False
    readiness_missing: tuple[str, ...] = field(default_factory=tuple)
    readiness_reason: str = ""
    retry_count: int = 0
    attempt: int = 0
    recovery_terminal: bool = False
    recovery_deferred: bool = False
    recovery_deferred_stage: Optional[str] = None
    chunk_index: Optional[int] = None
    segment_index: Optional[int] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    has_translated_text: bool = False
    # Counts actual recovery escalations; distinct from stage retry_count.
    job_escalation_count: int = 0
    blocked_by_terminal_dependency: bool = False
    terminal_dependency: Optional[str] = None
    # ── Series order / dependency wait ─────────────────────────────────
    waiting_for_dependency: bool = False
    waiting_for_reason: Optional[str] = None
    waiting_for_job_id: Optional[str] = None
    dependency_target_status: Optional[str] = None
    translation_retry_waiting: bool = False
    stage_retry_waiting: bool = False
    translation_revision: str | None = None


@dataclass
class ClassifierDecision:
    """A pure decision produced by the classifier — no Redis mutation yet.

    Attributes:
        decision_type: The classification result.
        stage: The target stage for the decision (may differ from input stage
            on rollback).
        reason: Human-readable explanation.
        rollback_target: When decision is ROLLBACK_TO_STAGE, the upstream
            stage to roll back to.
    """

    decision_type: ClassifierDecisionType
    stage: str
    reason: str
    rollback_target: Optional[str] = None
    translation_revision: str | None = None


# ---------------------------------------------------------------------------
# Retry-budget constants (stage-specific, per the spec)
# ---------------------------------------------------------------------------

# Retry budgets now live in sever.config.static so production can tune them
# via SEVER_STAGE_RETRY_BUDGETS without a code change. Keep the exported name
# for tests/diagnostics; get_stage_retry_budget() reads the live config.
from sever.config.static import (
    DEFAULT_STAGE_RETRY_BUDGETS as RETRY_BUDGETS,
    get_max_escalation_count,
    get_stage_retry_budget as _static_get_stage_retry_budget,
)

# Max times recovery can escalate (rollback) for a single job before
# declaring terminal failure. Prevents infinite rollback loops when the root
# cause (e.g. corrupted source video) cannot be fixed by re-running stages.
MAX_ESCALATION_COUNT = get_max_escalation_count()

# Max recovery-level same-stage retries for a TTS segment before the
# classifier gives up and SKIPs it (overlay_chunk tolerates a missing
# segment silently — a single bad segment out of thousands must not reset
# or kill the whole job).
MAX_TTS_SEGMENT_RECOVERY_ATTEMPTS = 5


def _base_stage(stage: str) -> str:
    """Return the base stage name, stripping a ``:lang`` suffix."""
    return stage.split(":", 1)[0] if ":" in stage else stage


def get_stage_retry_budget(stage: str) -> int:
    """Return the configured same-stage retry budget for *stage*."""
    return _static_get_stage_retry_budget(_base_stage(stage))


ROLLBACK_FLOOR = "audio_chunk"  # inclusive lower bound — cannot rollback past this


def _rollback_target(stage: str) -> Optional[str]:
    """Return the previous pipeline stage for *stage*, or None if at floor.

    Scope hierarchy: JOB (widest) < CHUNK < SEGMENT (narrowest).
    A candidate cannot target a narrower-scope stage because ``_target_candidate``
    needs fields (e.g. ``segment_index``) the candidate does not possess.
    We skip targets whose scope is narrower than *stage*'s scope.
    """
    if stage not in PIPELINE_STAGES:
        return None
    idx = PIPELINE_STAGES.index(stage)
    floor_idx = PIPELINE_STAGES.index(ROLLBACK_FLOOR)
    current_schema = QUEUE_ITEM_SCHEMAS.get(stage)
    current_rank = _SCOPE_RANK.get(current_schema.scope) if current_schema else None
    for target_idx in range(idx - 1, floor_idx - 1, -1):
        target_stage = PIPELINE_STAGES[target_idx]
        target_schema = QUEUE_ITEM_SCHEMAS.get(target_stage)
        if target_schema is None or current_rank is None:
            return target_stage
        target_rank = _SCOPE_RANK.get(target_schema.scope, 0)
        if target_rank <= current_rank:
            return target_stage
    return None


# ---------------------------------------------------------------------------
# Classifier entry point
# ---------------------------------------------------------------------------


def classify(input: ClassifierInput) -> ClassifierDecision:  # noqa: A002
    """Determine the recovery action for a job/chunk/segment item.

    Pure function — no I/O, no Redis access, no side effects.
    Consumed by both ``RecoveryWorker`` and ``startup_resume``.

    Args:
        input: A :class:`ClassifierInput` populated by the caller.

    Returns:
        A :class:`ClassifierDecision` describing what to do.
    """
    if input.job_status == JobStatus.UPLOADING:
        if input.scope != "job" or _base_stage(input.stage) not in {"final_concat", "publish"}:
            return ClassifierDecision(
                ClassifierDecisionType.SKIP, input.stage,
                "uploading jobs only permit job-scoped final/publish sibling recovery",
            )
        if (
            input.error_code == "QueueGap"
            and input.stage_state is None
            and input.readiness_ready
            and not input.inflight_valid
            and not input.queue_contains_item
            and input.queue_state != "queued"
        ):
            # Older language lanes may have no state field. Discovery only
            # reports QueueGap after lane readiness; preserve that evidence
            # without treating arbitrary unknown states as recoverable.
            input = replace(input, stage_state=StageState.PENDING.value)
        decision = _classify(input)
        target = decision.rollback_target or decision.stage
        if _base_stage(target) not in {"final_concat", "publish"}:
            # Retry exhaustion or missing prerequisites must not reopen an
            # earlier pipeline stage underneath an active platform upload.
            return ClassifierDecision(
                ClassifierDecisionType.DEFER_WAITING_PREREQUISITE, input.stage,
                f"uploading sibling cannot recover upstream stage {target}",
            )
        return decision
    return _classify(input)


def _classify(input: ClassifierInput) -> ClassifierDecision:  # noqa: A002
    # ── Dependency wait (e.g. publish series order) ────────────────────
    # The publish worker writes ``waiting_for_dependency=true`` when an
    # earlier series episode has not finished uploading yet. Recovery is
    # responsible for promoting the job back into ``queue:publish`` once the
    # dependency is satisfied — workers must not sleep-and-requeue.
    #
    # This branch must run BEFORE both the recovery-terminal and terminal-job
    # branches. A job that was cascade-marked terminal (recovery_terminal=true)
    # while its dependency target was failed, then re-enters the wait once the
    # target recovers: the stale terminal marker must not swallow the promote
    # signal. Without this ordering, publish jobs stuck in the wait stay
    # permanently dead even after their dependency completes.
    if input.waiting_for_dependency and input.stage == "publish":
        target_status = (input.dependency_target_status or "").lower()
        target_id = input.waiting_for_job_id or "<unknown>"
        if target_status in {"uploaded", "ready_for_upload", "completed", "done", "cancelled", "deleted"}:
            return ClassifierDecision(
                ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY,
                input.stage,
                (
                    f"dependency target {target_id} reached terminal state "
                    f"({target_status}) — promoting {input.stage}"
                ),
            )
        if target_status in {"failed", "upload_failed"}:
            # Do not cascade-kill downstream episodes immediately.
            # Keep downstream in retry_scheduled / waiting so recovery or user retry
            # of the target can unblock the series, preventing mass cascading failure.
            return ClassifierDecision(
                ClassifierDecisionType.SKIP,
                input.stage,
                (
                    f"dependency target {target_id} is in {target_status} "
                    f"— waiting for target recovery before proceeding"
                ),
            )
        # Target still running / pending / unknown — keep waiting silently.
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            (
                f"waiting for dependency target {target_id} "
                f"(status={target_status or 'unknown'}) — skipping"
            ),
        )

    # ── Recovery-terminal marker ──────────────────────────────────────
    if input.recovery_terminal:
        return ClassifierDecision(
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
            input.stage,
            f"recovery_terminal=true for stage {input.stage} — removing stale queue item and skipping",
        )

    # ── Terminal job ──────────────────────────────────────────────────
    if input.job_status in TERMINAL_JOB_STATUSES and input.job_status != JobStatus.UPLOADING:
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"job status {input.job_status!r} is terminal — skipping",
        )

    if _base_stage(input.stage) == "translate" and input.translation_retry_waiting:
        return ClassifierDecision(ClassifierDecisionType.SKIP, input.stage, "translation provider retry not due")

    if _base_stage(input.stage) == "translate":
        if input.error_code == "TranslationProviderReview":
            return ClassifierDecision(ClassifierDecisionType.SKIP, input.stage, "translation provider requires review")
        if input.error_code in {"TranslationProviderWait", "TranslationProviderProbeQueued"} and input.stage_state in {
            StageState.RETRY_SCHEDULED.value, StageState.RUNNING.value,
        }:
            if input.queue_contains_item or input.inflight_valid or not input.readiness_ready:
                return ClassifierDecision(ClassifierDecisionType.SKIP, input.stage, "provider retry already owned or inputs unavailable")
            return ClassifierDecision(ClassifierDecisionType.REQUEUE_SAME_STAGE, input.stage, "translation provider probe due",
                                      translation_revision=input.translation_revision)

    if input.stage_retry_waiting:
        return ClassifierDecision(ClassifierDecisionType.SKIP, input.stage, f"{input.stage} cooldown retry not due")

    # ── Artifact reconciliation ────────────────────────────────────────
    if input.error_code == "ArtifactMissing":
        # Retry budget: if recovery keeps requeueing this item and the
        # artifact never materializes, we get an infinite loop — recovery
        # rolls back → cleanup resets retry_count=0 → worker re-runs →
        # artifact still missing → ArtifactMissing fires again. As a
        # circuit-breaker, escalate to terminal failure when the
        # stage-specific budget is exhausted.
        if input.retry_count >= get_stage_retry_budget(input.stage):
            if input.job_status == JobStatus.UPLOADING:
                # The upload lane may already own a platform-side result; a
                # missing local artifact cannot prove failure. Failing the job
                # (or touching DONE stage state) only re-audits every scan, so
                # park it for manual reconciliation instead.
                return ClassifierDecision(
                    ClassifierDecisionType.SKIP,
                    input.stage,
                    f"artifact still missing ({input.error_message}) while job is uploading "
                    "— manual reconciliation required",
                )
            return ClassifierDecision(
                ClassifierDecisionType.TERMINAL_FAILURE,
                input.stage,
                f"stage {input.stage} exhausted retry budget ({input.retry_count} >= {get_stage_retry_budget(input.stage)}) "
                f"with artifact still missing ({input.error_message}) — terminal failure",
            )
        return ClassifierDecision(
            ClassifierDecisionType.ROLLBACK_TO_STAGE,
            input.stage,
            input.error_message or f"stage {input.stage} marked done but required artifact is missing — redoing stage",
            rollback_target=input.stage,
        )

    if input.error_code == "ArtifactPresentOnFailed":
        return ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE,
            input.stage,
            input.error_message or f"stage {input.stage} failed but output artifact exists — requeue for worker verification",
        )

    # ── Permanent configuration error: publish target channel missing ──────
    # The upload target channel no longer exists. Re-running publish or
    # rolling back to final_concat cannot recreate it — fail fast instead of
    # churning the self-retry loop up to the publish budget (999).
    if input.stage == "publish" and "Upload target not found" in (input.error_message or ""):
        return ClassifierDecision(
            ClassifierDecisionType.TERMINAL_FAILURE,
            input.stage,
            input.error_message or "publish target channel not found — terminal failure",
        )

    # ── Running with valid inflight ────────────────────────────────────
    if input.stage_state == StageState.RUNNING.value and input.inflight_valid:
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"stage {input.stage} is running with valid inflight — skipping",
        )

    # ── Running without valid inflight (stale/interrupted) ─────────────
    if input.stage_state == StageState.RUNNING.value and not input.inflight_valid:
        return ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE,
            input.stage,
            f"stage {input.stage} is running without valid inflight — requeue same stage",
        )

    # Exhausted translation failures must not bypass the budget through stale
    # queue flags or deferred-ready recovery. Ready STT input cannot be
    # repaired by replaying source-media stages, so park for manual action.
    if (
        _base_stage(input.stage) == "translate"
        and input.stage_state in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value}
        and input.readiness_ready
        and input.retry_count >= get_stage_retry_budget(input.stage)
    ):
        return _classify_failed_ready(input)

    # A worker may hold a translation lease before its running state is visible,
    # and a useful queued retry may outlive its queue-state flag. Preserve that
    # work before considering the remaining retry paths.
    if (
        _base_stage(input.stage) == "translate"
        and input.stage_state in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value}
        and (input.inflight_valid or input.queue_contains_item)
    ):
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"stage {input.stage} has valid inflight or an existing queue item — skipping",
        )

    # ── retry_scheduled with queue item present ────────────────────────
    if input.stage_state == StageState.RETRY_SCHEDULED.value and input.queue_contains_item:
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"stage {input.stage} is retry_scheduled and item exists in queue — skipping",
        )

    # ── retry_scheduled but prerequisites missing ───────────────────────
    if input.stage_state == StageState.RETRY_SCHEDULED.value and not input.readiness_ready:
        upstream_target = _upstream_target_for_missing_prerequisite(input)
        if upstream_target:
            return ClassifierDecision(
                ClassifierDecisionType.ROLLBACK_TO_STAGE,
                upstream_target,
                _missing_prerequisite_reason(input, upstream_target),
                rollback_target=upstream_target,
            )

    # ── retry_scheduled with item missing from queue ───────────────────
    if input.stage_state == StageState.RETRY_SCHEDULED.value and not input.queue_contains_item:
        # If queue_state=queued but item is missing from queue, the item was
        # likely drained by sanitize (which removes items with retry_count > 5).
        # In this case, requeue without applying budget checks to avoid false
        # terminal failures for items that were cleaned up at startup.
        if input.queue_state == "queued":
            return ClassifierDecision(
                ClassifierDecisionType.REQUEUE_SAME_STAGE,
                input.stage,
                f"stage {input.stage} is retry_scheduled, queue_state=queued but item missing from queue (likely drained by sanitize) — requeue",
            )
        if input.readiness_ready:
            return _classify_failed_ready(input)
        return ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE,
            input.stage,
            f"stage {input.stage} is retry_scheduled but item missing from queue — requeue",
        )

    # ── queue_state=queued and item exists in queue ────────────────────
    if input.queue_state == "queued" and input.queue_contains_item:
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"queue_state=queued and item exists in queue:{input.stage} — skipping",
        )

    # ── queue_state=queued and item missing from queue ─────────────────
    if input.queue_state == "queued" and not input.queue_contains_item:
        return ClassifierDecision(
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
            input.stage,
            f"queue_state=queued but item missing from queue:{input.stage} — cleaning up stale queue state",
        )

    # ── Downstream stage is blocked by an upstream terminal item ─────────
    if input.blocked_by_terminal_dependency:
        dependency = input.terminal_dependency or "unknown dependency"
        return ClassifierDecision(
            ClassifierDecisionType.TERMINAL_FAILURE,
            input.stage,
            f"stage {input.stage} blocked by terminal dependency {dependency} — terminal failure",
        )

    # ── Deferred item becoming ready ───────────────────────────────────
    if input.recovery_deferred and input.readiness_ready:
        return ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE,
            input.stage,
            f"deferred item for stage {input.stage} now ready — requeue",
        )

    # ── Deferred item still not ready ──────────────────────────────────
    if input.recovery_deferred and not input.readiness_ready:
        return ClassifierDecision(
            ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
            input.stage,
            f"deferred item for stage {input.stage} still not ready — defer",
        )

    # ── Failed and target ready ────────────────────────────────────────
    if input.stage_state in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value} and input.readiness_ready:
        return _classify_failed_ready(input)

    # ── Failed and target not ready ─────────────────────────────────────
    if input.stage_state == StageState.FAILED.value and not input.readiness_ready:
        upstream_target = _upstream_target_for_missing_prerequisite(input)
        if upstream_target:
            return ClassifierDecision(
                ClassifierDecisionType.ROLLBACK_TO_STAGE,
                upstream_target,
                _missing_prerequisite_reason(input, upstream_target),
                rollback_target=upstream_target,
            )
        return ClassifierDecision(
            ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
            input.stage,
            f"stage {input.stage} is failed but prerequisites not ready — defer",
        )

    # ── Pending + readiness ready + no queue item → queue-gap ──────────
    if input.stage_state == StageState.PENDING.value and input.readiness_ready and not input.queue_contains_item:
        return ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE,
            input.stage,
            f"stage {input.stage} is pending and ready but missing from queue:{input.stage} — queue-gap requeue",
        )

    # ── Pending + missing prerequisites ────────────────────────────────
    if input.stage_state == StageState.PENDING.value and not input.readiness_ready:
        if input.recovery_deferred:
            return ClassifierDecision(
                ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
                input.stage,
                f"stage {input.stage} is pending with missing prerequisites and deferred marker — defer",
            )
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"stage {input.stage} is pending with missing prerequisites — skip for now",
        )

    # Fallback: skip unknown / unclassified state
    return ClassifierDecision(
        ClassifierDecisionType.SKIP,
        input.stage,
        f"unclassified state for stage {input.stage} (stage_state={input.stage_state}) — skipping",
    )


# ---------------------------------------------------------------------------
# Failed-and-ready classification (retry budget + rollback logic)
# ---------------------------------------------------------------------------


def _has_segment_index(input: ClassifierInput) -> bool:
    """Check if the input references a segment-level item."""
    item_id = getattr(input, "item_id", "") or ""
    return "segment:" in item_id


def _classify_failed_ready(input: ClassifierInput) -> ClassifierDecision:
    """Classify a failed item whose prerequisites are ready."""
    budget = get_stage_retry_budget(input.stage)
    is_tts_segment = _base_stage(input.stage) == "tts" and _has_segment_index(input)

    if is_tts_segment:
        # A single TTS segment must never reset or kill the whole job.
        # TTS failures are usually transient (remote provider timeouts) and
        # overlay_chunk handles a missing segment silently. When the segment
        # already carries translated text, rolling back to the job-scoped
        # translate stage cannot help and would reset/re-run the entire job —
        # instead retry the segment itself, then skip once recovery-level
        # retries are exhausted.
        if input.attempt >= MAX_TTS_SEGMENT_RECOVERY_ATTEMPTS:
            return ClassifierDecision(
                ClassifierDecisionType.SKIP,
                input.stage,
                f"tts segment retry exhausted (attempt={input.attempt}) — skipping",
            )
        if input.has_translated_text:
            return ClassifierDecision(
                ClassifierDecisionType.REQUEUE_SAME_STAGE,
                input.stage,
                f"tts segment has translated text (retry_count={input.retry_count}, "
                f"attempt={input.attempt}) — retrying same stage",
            )
        if input.retry_count < budget:
            return ClassifierDecision(
                ClassifierDecisionType.REQUEUE_SAME_STAGE,
                input.stage,
                f"stage {input.stage} is failed and ready (retry_count={input.retry_count}, budget={budget}) — redoing same stage",
            )
        # Genuine missing translated text — re-running translate is the only
        # remedy. Escalate to terminal only when the job is truly stuck.
        if input.job_escalation_count > MAX_ESCALATION_COUNT:
            return ClassifierDecision(
                ClassifierDecisionType.TERMINAL_FAILURE,
                input.stage,
                f"job_escalation_count={input.job_escalation_count} exceeded escalation budget {MAX_ESCALATION_COUNT} — terminal failure",
            )
        return ClassifierDecision(
            ClassifierDecisionType.ROLLBACK_TO_STAGE,
            "translate",
            f"tts segment missing translated text (retry_count={input.retry_count}) — rolling back to translate",
            rollback_target="translate",
        )

    if _base_stage(input.stage) == "overlay_chunk":
        if input.retry_count < budget:
            return ClassifierDecision(
                ClassifierDecisionType.REQUEUE_SAME_STAGE,
                input.stage,
                f"overlay chunk failed (retry_count={input.retry_count}, budget={budget}) — retrying the same chunk",
            )
        return ClassifierDecision(
            ClassifierDecisionType.TERMINAL_FAILURE,
            input.stage,
            f"overlay chunk exhausted retry budget ({input.retry_count} >= {budget}) — terminal failure; upstream rollback cannot repair the render",
        )

    if input.retry_count < budget:
        return ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE,
            input.stage,
            f"stage {input.stage} is failed and ready (retry_count={input.retry_count}, budget={budget}) — redoing same stage",
        )

    # Exhausted retry budget — look for a rollback target or fail terminal
    if _base_stage(input.stage) == "translate":
        return ClassifierDecision(
            ClassifierDecisionType.SKIP,
            input.stage,
            f"translation exhausted retry budget ({input.retry_count} >= {budget}) with ready inputs "
            "- manual remediation required; upstream replay cannot repair translation",
        )

    if input.job_escalation_count > MAX_ESCALATION_COUNT:
        return ClassifierDecision(
            ClassifierDecisionType.TERMINAL_FAILURE,
            input.stage,
            f"job_escalation_count={input.job_escalation_count} exceeded escalation budget {MAX_ESCALATION_COUNT} — terminal failure",
        )

    rollback_target = _rollback_target(input.stage)
    if rollback_target is not None:
        return ClassifierDecision(
            ClassifierDecisionType.ROLLBACK_TO_STAGE,
            rollback_target,
            f"stage {input.stage} exhausted retry budget ({input.retry_count}>={budget}, strict) — rolling back to {rollback_target}",
            rollback_target=rollback_target,
        )

    # At pipeline floor with no rollback target — keep retrying the same
    # stage indefinitely. The only terminal escape from a floor stage is
    # ``job_escalation_count`` exceeding ``MAX_ESCALATION_COUNT`` (handled above).
    return ClassifierDecision(
        ClassifierDecisionType.REQUEUE_SAME_STAGE,
        input.stage,
        f"stage {input.stage} exhausted retry budget ({input.retry_count}>={budget}, strict) but at pipeline floor — requeueing same stage",
    )


def _upstream_target_for_missing_prerequisite(input: ClassifierInput) -> Optional[str]:
    """Map missing prerequisite signals to the worker stage that owns them."""
    missing = set(input.readiness_missing)
    message = input.error_message or ""

    if input.stage == "watermark":
        if "video_path" in missing:
            return "download"
        if "output_dir" in missing:
            return "metadata"

    if input.stage == "audio_chunk":
        if "audio_source" in missing:
            return "watermark"
        if "output_dir" in missing:
            return "metadata"

    if input.stage == "stt":
        if "audio_segment_path" in missing or "Audio file not found" in message:
            return "audio_chunk"

    if input.stage == "translate":
        if {"stt_state", "segments"} & missing:
            return "stt"

    if _base_stage(input.stage) == "tts":
        if input.has_translated_text and "translate_state" in missing:
            # The segment already carries translated text — the job-level
            # translate_state gate only tracks translate *completion*.
            # Rolling back to job-scoped translate would reset the whole job
            # for a segment whose input is already present.
            return None
        if {"translated", "translate_state"} & missing:
            return "translate"
        if "Empty translated text" in message or "No translated segment found" in message:
            return "translate"
        if "output_dir" in missing:
            return "metadata"

    if input.stage == "overlay_chunk":
        if any(item.endswith(":video_chunk_path") for item in missing):
            return "audio_chunk"
        if any(item.endswith(":tts_state") or item.endswith(":audio_path") or item.endswith(":tts_duration_ms") for item in missing):
            return "translate"
        if any(item.endswith(":segments") for item in missing):
            return "stt"

    if input.stage == "final_concat":
        if {"total_chunks"} & missing:
            return "audio_chunk"
        if any(item.endswith(":overlay_chunk_state") or item.endswith(":overlay_chunk_path") for item in missing):
            return "overlay_chunk"

    if input.stage == "publish":
        if {"final_concat_state", "final_video_path"} & missing:
            return "final_concat"

    return None


def _missing_prerequisite_reason(input: ClassifierInput, upstream_target: str) -> str:
    missing = ", ".join(input.readiness_missing) or input.readiness_reason or "unknown prerequisite"
    return (
        f"stage {input.stage} is missing prerequisite ({missing}) "
        f"owned by {upstream_target} — rolling back to {upstream_target}"
    )
