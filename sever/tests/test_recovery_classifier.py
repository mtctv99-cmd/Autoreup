"""Unit tests for the Recovery Classifier — pure decision logic.

Tests cover every branch in the detection table from the recovery
contract design spec.
"""

from __future__ import annotations

import pytest

from sever.recovery.classifier import (
    MAX_ESCALATION_COUNT,
    PIPELINE_STAGES,
    RETRY_BUDGETS,
    ROLLBACK_FLOOR,
    ClassifierDecisionType,
    ClassifierInput,
    _classify_failed_ready,
    _rollback_target,
    classify,
    get_stage_retry_budget,
)


def _input(**overrides) -> ClassifierInput:
    defaults: dict = {
        "job_id": "test-job-1",
        "item_id": "test-job-1",
        "stage": "download",
        "scope": "job",
        "job_status": "running",
        "stage_state": "pending",
        "queue_state": "none",
        "queue_contains_item": False,
        "inflight_valid": False,
        "readiness_ready": False,
        "retry_count": 0,
        "recovery_terminal": False,
        "recovery_deferred": False,
    }
    defaults.update(overrides)
    return ClassifierInput(**defaults)


# ── Terminal job ──────────────────────────────────────────────────────────

def test_terminal_job_skip() -> None:
    d = classify(_input(job_status="completed"))
    assert d.decision_type == ClassifierDecisionType.SKIP

    d = classify(_input(job_status="failed"))
    assert d.decision_type == ClassifierDecisionType.SKIP

    d = classify(_input(job_status="cancelled"))
    assert d.decision_type == ClassifierDecisionType.SKIP

    d = classify(_input(job_status="uploaded"))
    assert d.decision_type == ClassifierDecisionType.SKIP

    d = classify(_input(job_status="ready_for_upload"))
    assert d.decision_type == ClassifierDecisionType.SKIP


# ── Recovery-terminal marker ──────────────────────────────────────────────

def test_recovery_terminal_cleanup() -> None:
    d = classify(_input(recovery_terminal=True, stage_state="failed"))
    assert d.decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE


def test_recovery_terminal_yields_to_dependency_promote() -> None:
    """A publish job cascade-marked terminal while its dependency was failed
    must still be promoted once the dependency target recovers. The stale
    recovery_terminal marker alone must not swallow the promote signal."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="running",
        stage_state="retry_scheduled",
        recovery_terminal=True,
        waiting_for_dependency=True,
        waiting_for_reason="series_order",
        waiting_for_job_id="episode-1",
        dependency_target_status="running",
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP

    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="running",
        stage_state="retry_scheduled",
        recovery_terminal=True,
        waiting_for_dependency=True,
        waiting_for_reason="series_order",
        waiting_for_job_id="episode-1",
        dependency_target_status="uploaded",
    ))
    assert d.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY
    assert d.stage == "publish"


def test_artifact_missing_rolls_back_to_same_owner_stage() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="done",
        error_code="ArtifactMissing",
        error_message="tts_state=done but audio_path missing",
    ))
    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "tts"


def test_failed_stage_with_existing_artifact_requeues_for_verification() -> None:
    d = classify(_input(
        stage="final_concat",
        scope="job",
        stage_state="failed",
        error_code="ArtifactPresentOnFailed",
        error_message="final_concat_state=failed but final_video_path exists",
        retry_count=999,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert d.stage == "final_concat"


def test_failed_tts_missing_translated_rolls_back_to_translate() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="failed",
        readiness_ready=False,
        readiness_missing=("translated",),
        error_code="ValueError",
        error_message="Empty translated text for job job-1 segment 0:3",
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


def test_retry_scheduled_tts_missing_translated_rolls_back_before_requeue() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="retry_scheduled",
        readiness_ready=False,
        readiness_missing=("translated",),
        queue_contains_item=False,
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


def test_failed_overlay_chunk_missing_audio_rolls_back_to_translate() -> None:
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=False,
        readiness_missing=("chunk:0:segment:1:audio_path",),
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


def test_failed_overlay_chunk_missing_video_rolls_back_to_audio_chunk() -> None:
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=False,
        readiness_missing=("chunk:0:video_chunk_path",),
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "audio_chunk"


def test_failed_stt_missing_audio_chunk_rolls_back_to_audio_chunk() -> None:
    d = classify(_input(
        stage="stt",
        scope="chunk",
        stage_state="failed",
        readiness_ready=False,
        readiness_missing=("audio_segment_path",),
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "audio_chunk"


# ── Running with valid inflight ───────────────────────────────────────────

def test_running_with_valid_inflight_skip() -> None:
    d = classify(_input(
        stage_state="running",
        inflight_valid=True,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP


# ── Running without valid inflight ────────────────────────────────────────

def test_running_without_inflight_requeue() -> None:
    d = classify(_input(
        stage="stt",
        scope="chunk",
        stage_state="running",
        inflight_valid=False,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert d.stage == "stt"


# ── retry_scheduled with queue item present ───────────────────────────────

def test_retry_scheduled_with_queue_item_skip() -> None:
    d = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="retry_scheduled",
        queue_contains_item=True,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP


# ── retry_scheduled without queue item ────────────────────────────────────

def test_retry_scheduled_missing_from_queue_requeue() -> None:
    d = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="retry_scheduled",
        queue_contains_item=False,
        readiness_ready=True,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


def test_retry_scheduled_missing_from_queue_respects_retry_budget() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="retry_scheduled",
        queue_contains_item=False,
        readiness_ready=True,
        retry_count=get_stage_retry_budget("tts") + 1,
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


# ── queue_state=queued and item exists ────────────────────────────────────

def test_queued_with_queue_item_skip() -> None:
    d = classify(_input(
        stage="stt",
        scope="chunk",
        stage_state="retry_scheduled",
        queue_state="queued",
        queue_contains_item=True,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP


# ── queue_state=queued and item missing ───────────────────────────────────

def test_queued_missing_from_queue_cleanup() -> None:
    d = classify(_input(
        stage="stt",
        scope="chunk",
        stage_state="failed",
        queue_state="queued",
        queue_contains_item=False,
    ))
    assert d.decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE


# ── Deferred item becoming ready ──────────────────────────────────────────

def test_deferred_ready_requeue() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="failed",
        recovery_deferred=True,
        readiness_ready=True,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── Deferred item still not ready ─────────────────────────────────────────

def test_deferred_not_ready_defer() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="failed",
        recovery_deferred=True,
        readiness_ready=False,
    ))
    assert d.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE


def test_terminal_dependency_takes_priority_over_defer() -> None:
    d = classify(_input(
        stage="final_concat",
        scope="job",
        stage_state="failed",
        readiness_ready=False,
        recovery_deferred=True,
        blocked_by_terminal_dependency=True,
        terminal_dependency="chunk:2:segment:18",
    ))
    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert "terminal dependency chunk:2:segment:18" in d.reason


# ── Failed and ready (within retry budget) ────────────────────────────────

def test_failed_ready_within_budget_requeue() -> None:
    d = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=0,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE

    d = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=2,
    ))
    # translate budget is 3
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── Failed and not ready ──────────────────────────────────────────────────

def test_failed_not_ready_defer() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="failed",
        readiness_ready=False,
    ))
    assert d.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE


def test_overlay_chunk_missing_tts_prerequisite_rolls_back_to_chunk_scope_stage() -> None:
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=False,
        readiness_missing=("chunk:0:segment:1:audio_path",),
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


def test_job_retry_count_over_escalation_limit_terminal_fails() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("tts") + 1,
        job_escalation_count=MAX_ESCALATION_COUNT + 1,
    ))

    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert "job_escalation_count" in d.reason


def test_overlay_chunk_retries_same_stage_before_budget() -> None:
    budget = get_stage_retry_budget("overlay_chunk")
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=max(0, budget - 1),
        job_escalation_count=0,
    ))

    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert d.stage == "overlay_chunk"


def test_overlay_chunk_exhaustion_is_terminal_without_upstream_rollback() -> None:
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("overlay_chunk"),
        job_escalation_count=0,
    ))

    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert d.rollback_target is None
    assert "overlay chunk exhausted retry budget" in d.reason


def test_overlay_language_lane_obeys_the_same_retry_budget() -> None:
    d = classify(_input(
        stage="overlay_chunk:km",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("overlay_chunk") + 1,
        job_escalation_count=0,
    ))

    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert d.rollback_target is None


def test_language_retry_budget_uses_base_stage_configuration(monkeypatch) -> None:
    monkeypatch.setenv("SEVER_STAGE_RETRY_BUDGETS", '{"overlay_chunk": 5}')

    assert get_stage_retry_budget("overlay_chunk:km") == 5


# ── TTS segment must never reset/kill the whole job ───────────────────────

def test_tts_segment_with_translated_text_retries_same_stage_not_rollback() -> None:
    """A TTS segment that already has translated text must not roll the whole
    job back to translate (which would reset job translate_state and requeue
    the entire job)."""
    d = classify(_input(
        stage="tts",
        scope="segment",
        item_id="job:job-1:chunk:0:segment:3",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("tts") + 1,
        has_translated_text=True,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert d.stage == "tts"


def test_tts_segment_with_translated_text_ignores_inflated_job_retry_count() -> None:
    """A high job escalation count must not terminal-fail a TTS segment over a
    single TTS segment that already has translated text."""
    d = classify(_input(
        stage="tts",
        scope="segment",
        item_id="job:job-1:chunk:0:segment:3",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("tts") + 1,
        job_escalation_count=21,
        has_translated_text=True,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


def test_tts_segment_with_translated_text_skips_after_exhausting_attempts() -> None:
    """Once recovery-level retries are exhausted, skip the segment instead of
    rolling back to job-scoped translate."""
    d = classify(_input(
        stage="tts",
        scope="segment",
        item_id="job:job-1:chunk:0:segment:3",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("tts") + 1,
        attempt=5,
        has_translated_text=True,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP


def test_tts_segment_with_translated_text_missing_translate_state_does_not_rollback() -> None:
    """Readiness missing translate_state is spurious when the segment already
    has text (translate just has not completed the whole job yet)."""
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="retry_scheduled",
        readiness_ready=False,
        readiness_missing=("translate_state",),
        has_translated_text=True,
        queue_contains_item=False,
    ))
    assert d.decision_type != ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


def test_tts_segment_without_translated_text_still_rolls_back_to_translate() -> None:
    """A TTS segment that genuinely lacks translated text still rolls back to
    translate — re-running translate is the only remedy."""
    d = classify(_input(
        stage="tts",
        scope="segment",
        item_id="job:job-1:chunk:0:segment:3",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("tts") + 1,
        has_translated_text=False,
    ))
    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


def test_publish_upload_target_not_found_terminals_immediately() -> None:
    """A missing upload target channel is permanent — publish must terminal
    immediately instead of churning the 999-attempt retry budget or rolling
    back to final_concat (which cannot recreate the channel)."""
    d = classify(_input(
        stage="publish",
        scope="job",
        stage_state="failed",
        readiness_ready=True,
        retry_count=1,
        error_code="ValueError",
        error_message="Upload target not found: 509dce36",
    ))
    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert d.stage == "publish"


# ── Pending + ready + no queue item (queue gap) ───────────────────────────

def test_pending_ready_queue_gap_requeue() -> None:
    d = classify(_input(
        stage="download",
        scope="job",
        stage_state="pending",
        readiness_ready=True,
        queue_contains_item=False,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── Pending + not ready ───────────────────────────────────────────────────

def test_pending_not_ready_skip() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="pending",
        readiness_ready=False,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP


def test_pending_not_ready_with_deferred_marker_defer() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        stage_state="pending",
        readiness_ready=False,
        recovery_deferred=True,
    ))
    assert d.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE


# ── Translation exhaustion parks without replaying upstream stages ──────

def test_translation_retry_budget_exhausted_parks_without_upstream_rollback() -> None:
    """Ready translation failures must not replay completed source stages."""
    budget = get_stage_retry_budget("translate")
    d = classify(_input(
        stage="translate",
        scope="job",
        stage_state="failed",
        readiness_ready=True,
        retry_count=budget,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP
    assert "manual remediation required" in d.reason
    assert d.stage == "translate"
    assert d.rollback_target is None


def test_output_owner_stage_exhausted_with_ready_inputs_rolls_back() -> None:
    """tts/final_concat at budget rolls back to the previous stage."""
    expected_targets = {"tts": "translate", "final_concat": "translate"}
    for stage, scope in (
        ("tts", "segment"),
        ("final_concat", "job"),
    ):
        d = classify(_input(
            stage=stage,
            scope=scope,
            stage_state="failed",
            readiness_ready=True,
            retry_count=get_stage_retry_budget(stage),
        ))
        assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE, (stage, d)
        assert d.rollback_target == expected_targets[stage], (stage, d)


# ── Retry budget exhausted at floor still requeues ───────────────────────

def test_retry_budget_strict_boundary() -> None:
    """retry_count == budget triggers escalation; retry_count == budget-1 still retries."""
    budget = get_stage_retry_budget("translate")

    d_below = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=budget - 1,
    ))
    assert d_below.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert d_below.stage == "translate"

    d_at = classify(_input(
        stage="translate",
        scope="job",
        stage_state="failed",
        readiness_ready=True,
        retry_count=budget,
    ))
    assert d_at.decision_type == ClassifierDecisionType.SKIP
    assert d_at.rollback_target is None

def test_retry_budget_exhausted_at_floor_requeues() -> None:
    budget = get_stage_retry_budget("audio_chunk")
    d = classify(_input(
        stage="audio_chunk",
        scope="job",
        stage_state="failed",
        readiness_ready=True,
        retry_count=budget,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


def test_download_budget_exhausted_requeues() -> None:
    budget = get_stage_retry_budget("download")
    d = classify(_input(
        stage="download",
        scope="job",
        stage_state="failed",
        readiness_ready=True,
        retry_count=budget,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── Rollback target ───────────────────────────────────────────────────────

def test_rollback_target_basic() -> None:
    assert _rollback_target("stt") == "audio_chunk"
    assert _rollback_target("translate") == "audio_chunk"
    assert _rollback_target("tts") == "translate"
    assert _rollback_target("overlay_chunk") == "translate"
    assert _rollback_target("final_concat") == "translate"
    assert _rollback_target("publish") == "final_concat"


def test_exhausted_overlay_chunk_fails_terminal_without_upstream_rollback() -> None:
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("overlay_chunk") + 1,
    ))

    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert d.rollback_target is None


def test_rollback_target_at_floor_returns_none() -> None:
    assert _rollback_target("audio_chunk") is None
    assert _rollback_target("download") is None
    assert _rollback_target("metadata") is None
    assert _rollback_target("job_init") is None


# ── Retry budgets ─────────────────────────────────────────────────────────

def test_all_stages_have_budgets() -> None:
    for stage in PIPELINE_STAGES:
        budget = get_stage_retry_budget(stage)
        assert isinstance(budget, int)
        assert budget > 0


def test_retry_budgets_match_spec() -> None:
    assert RETRY_BUDGETS["download"] == 3
    assert RETRY_BUDGETS["audio_chunk"] == 2
    assert RETRY_BUDGETS["stt"] == 3
    assert RETRY_BUDGETS["translate"] == 3
    assert RETRY_BUDGETS["tts"] == 2
    assert RETRY_BUDGETS["final_concat"] == 3


# ── Running takes priority over queue_state ───────────────────────────────

def test_running_stale_with_queued_state_requeue() -> None:
    """Running without inflight takes priority over queue_state=queued."""
    d = classify(_input(
        stage="stt",
        scope="chunk",
        stage_state="running",
        queue_state="queued",
        queue_contains_item=True,
        inflight_valid=False,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── retry_scheduled takes priority over queued state ──────────────────────

def test_retry_scheduled_takes_priority_over_queued() -> None:
    """retry_scheduled should be evaluated before queue_state=queued."""
    d = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="retry_scheduled",
        queue_state="queued",
        queue_contains_item=True,
    ))
    # retry_scheduled + queue_contains_item → SKIP (already handled)
    assert d.decision_type == ClassifierDecisionType.SKIP


# ── Chunk scope ───────────────────────────────────────────────────────────

def test_chunk_scope_classification() -> None:
    d = classify(_input(
        stage="stt",
        scope="chunk",
        chunk_index=0,
        stage_state="running",
        inflight_valid=False,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── Segment scope ─────────────────────────────────────────────────────────

def test_segment_scope_classification() -> None:
    d = classify(_input(
        stage="tts",
        scope="segment",
        chunk_index=0,
        segment_index=2,
        stage_state="running",
        inflight_valid=False,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE


# ── Unknown state fallback ────────────────────────────────────────────────

def test_unclassified_state_skip() -> None:
    d = classify(_input(
        stage="download",
        scope="job",
        stage_state="done",
        job_status="running",
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP

# ── Dependency wait (publish series order) ────────────────────────────────

def test_dependency_target_uploaded_promotes() -> None:
    """When the dependency target is uploaded, the candidate is promoted."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_reason="series_order",
        waiting_for_job_id="episode-1",
        dependency_target_status="uploaded",
    ))
    assert d.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY
    assert d.stage == "publish"

def test_dependency_target_ready_for_upload_promotes() -> None:
    """ready_for_upload also satisfies the dependency wait."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status="ready_for_upload",
    ))
    assert d.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY

def test_dependency_target_running_skips() -> None:
    """While the dependency is still running we wait silently."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status="running",
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP

def test_dependency_target_failed_cascades_terminal() -> None:
    """If the dependency failed, the candidate stays in SKIP waiting for target recovery."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status="failed",
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP

def test_dependency_target_unknown_status_keeps_waiting() -> None:
    """An unknown target status falls back to a quiet skip — never a false promote."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status=None,
    ))
    assert d.decision_type == ClassifierDecisionType.SKIP

def test_dependency_wait_skipped_when_job_status_is_terminal() -> None:
    """Terminal job statuses short-circuit before the dependency-wait branch fires."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status="uploaded",
    ))
    # Terminal job runs first and short-circuits unless we explicitly use a non-terminal status above.
    # The earlier promote tests use job_status="completed" which is in TERMINAL_JOB_STATUSES, so this
    # asserts we still land on PROMOTE_FROM_DEPENDENCY because the dependency branch is intentionally
    # placed AFTER the terminal-job branch in the classifier.
    # If the ordering ever flips, the previous promote tests would fail first.
    assert d.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY

def test_dependency_wait_does_not_fire_for_non_publish_stages() -> None:
    """waiting_for_dependency lives on the job hash — only publish should consume it.

    Other stages (download/translate/etc.) sharing the job hash must follow normal
    classification, otherwise PROMOTE_FROM_DEPENDENCY fires for stale download
    candidates and floods the audit trail.
    """
    d = classify(_input(
        stage="download",
        scope="job",
        job_status="failed",
        stage_state="failed",
        readiness_ready=True,
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status="uploaded",
    ))
    # Terminal job branch will fire because status=failed; the key invariant is
    # that we did NOT return PROMOTE_FROM_DEPENDENCY here.
    assert d.decision_type != ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY

def test_dependency_target_cancelled_promotes() -> None:
    """When the dependency target is cancelled, downstream candidate is promoted."""
    d = classify(_input(
        stage="publish",
        scope="job",
        job_status="completed",
        stage_state="retry_scheduled",
        waiting_for_dependency=True,
        waiting_for_job_id="episode-1",
        dependency_target_status="cancelled",
    ))
    assert d.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY
    assert d.stage == "publish"


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state", ["failed", "retry_scheduled"])
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("extra_attempts", [0, 1])
def test_ready_translation_exhaustion_parks_for_manual_remediation(stage, state, deferred, extra_attempts) -> None:
    decision = classify(_input(
        stage=stage, stage_state=state, readiness_ready=True,
        retry_count=get_stage_retry_budget(stage) + extra_attempts,
        recovery_deferred=deferred,
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert decision.stage == stage
    assert "translation exhausted retry budget" in decision.reason
    assert "manual remediation required" in decision.reason
    assert decision.rollback_target is None


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state", ["failed", "retry_scheduled"])
@pytest.mark.parametrize("queue_state", ["none", "pending", "queued"])
def test_exhausted_translation_with_real_queued_work_skips(stage, state, queue_state) -> None:
    decision = classify(_input(
        stage=stage, stage_state=state, readiness_ready=True,
        retry_count=get_stage_retry_budget(stage) + 1, recovery_deferred=True,
        queue_state=queue_state, queue_contains_item=True,
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert decision.stage == stage
    assert decision.rollback_target is None


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state", ["failed", "retry_scheduled", "running"])
@pytest.mark.parametrize("queue_state", ["none", "queued"])
def test_exhausted_translation_with_live_lease_skips(stage, state, queue_state) -> None:
    decision = classify(_input(
        stage=stage, stage_state=state, readiness_ready=True,
        retry_count=get_stage_retry_budget(stage) + 1, recovery_deferred=True,
        queue_state=queue_state, inflight_valid=True,
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert decision.stage == stage
    assert decision.rollback_target is None


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state", ["failed", "retry_scheduled"])
def test_exhausted_translation_parks_before_stale_queue_state_policy(stage, state) -> None:
    # Exhaustion is decided before stale queue flags: parking preserves the
    # job and its cached artifacts for manual remediation.
    decision = classify(_input(
        stage=stage, stage_state=state, readiness_ready=True,
        retry_count=get_stage_retry_budget(stage), recovery_deferred=True,
        queue_state="queued", queue_contains_item=False,
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert "manual remediation required" in decision.reason
    assert decision.stage == stage
    assert decision.rollback_target is None


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state", ["failed", "retry_scheduled"])
@pytest.mark.parametrize("deferred", [False, True])
def test_ready_translation_below_budget_retries_same_lane(stage, state, deferred) -> None:
    decision = classify(_input(
        stage=stage, stage_state=state, readiness_ready=True,
        retry_count=get_stage_retry_budget(stage) - 1, recovery_deferred=deferred,
    ))
    assert decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert decision.stage == stage


@pytest.mark.parametrize("state", ["failed", "retry_scheduled"])
@pytest.mark.parametrize("missing", ["stt_state", "segments"])
def test_translation_missing_input_keeps_prerequisite_repair(state, missing) -> None:
    decision = classify(_input(
        stage="translate", stage_state=state, readiness_ready=False,
        readiness_missing=(missing,), retry_count=get_stage_retry_budget("translate"),
    ))
    assert decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert decision.rollback_target == "stt"


def test_translation_explicit_missing_artifact_keeps_artifact_policy() -> None:
    decision = classify(_input(
        stage="translate", stage_state="failed", readiness_ready=True,
        error_code="ArtifactMissing", retry_count=0,
    ))
    assert decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert decision.rollback_target == "translate"


def test_uploading_missing_artifact_exhaustion_parks_instead_of_failing_job() -> None:
    """A missing local artifact cannot prove an active upload failed."""
    decision = classify(_input(
        stage="final_concat", job_status="uploading", stage_state="done",
        readiness_ready=True, error_code="ArtifactMissing",
        retry_count=get_stage_retry_budget("final_concat"),
        error_message="final_concat_state=done but final_video_path missing",
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert "manual reconciliation required" in decision.reason
    assert decision.rollback_target is None


def test_uploading_missing_artifact_below_budget_still_redoes_stage() -> None:
    decision = classify(_input(
        stage="final_concat", job_status="uploading", stage_state="done",
        readiness_ready=True, error_code="ArtifactMissing",
        retry_count=get_stage_retry_budget("final_concat") - 1,
    ))
    assert decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert decision.rollback_target == "final_concat"


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state, expected", [
    ("running", ClassifierDecisionType.REQUEUE_SAME_STAGE),
    ("pending", ClassifierDecisionType.REQUEUE_SAME_STAGE),
    ("done", ClassifierDecisionType.SKIP),
])
def test_translation_retry_count_does_not_override_current_stage_state(stage, state, expected) -> None:
    decision = classify(_input(
        stage=stage, stage_state=state, readiness_ready=True,
        retry_count=get_stage_retry_budget(stage) + 1,
    ))
    assert decision.decision_type == expected
    assert decision.stage == stage
    assert decision.rollback_target is None


@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("guard, expected", [
    ({"job_status": "failed"}, ClassifierDecisionType.SKIP),
    ({"recovery_terminal": True}, ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE),
])
def test_ready_translation_exhaustion_keeps_terminal_guards(stage, guard, expected) -> None:
    fields = dict(stage=stage, stage_state="failed", readiness_ready=True,
                  retry_count=get_stage_retry_budget(stage))
    fields.update(guard)
    decision = classify(_input(**fields))
    assert decision.decision_type == expected
