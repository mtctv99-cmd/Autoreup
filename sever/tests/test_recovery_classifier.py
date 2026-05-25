"""Unit tests for the Recovery Classifier — pure decision logic.

Tests cover every branch in the detection table from the recovery
contract design spec.
"""

from __future__ import annotations

from sever.recovery.classifier import (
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
        job_retry_count=6,
    ))

    assert d.decision_type == ClassifierDecisionType.TERMINAL_FAILURE
    assert "job_retry_count" in d.reason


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


# ── Failed ready stages redo same stage even after budget ────────────────

def test_retry_budget_exhausted_requeues_same_stage() -> None:
    budget = get_stage_retry_budget("translate")
    d = classify(_input(
        stage="translate",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=budget,
    ))
    assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert d.stage == "translate"


def test_output_owner_stage_exhausted_with_ready_inputs_requeues() -> None:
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
        assert d.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
        assert d.stage == stage


# ── Retry budget exhausted at floor still requeues ───────────────────────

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
    assert _rollback_target("translate") == "stt"
    assert _rollback_target("tts") == "translate"
    assert _rollback_target("overlay_chunk") == "translate"
    assert _rollback_target("final_concat") == "audio_chunk"
    assert _rollback_target("publish") == "final_concat"


def test_exhausted_overlay_chunk_rolls_back_to_chunk_scope_stage() -> None:
    d = classify(_input(
        stage="overlay_chunk",
        scope="chunk",
        stage_state="failed",
        readiness_ready=True,
        retry_count=get_stage_retry_budget("overlay_chunk") + 1,
    ))

    assert d.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert d.rollback_target == "translate"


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
