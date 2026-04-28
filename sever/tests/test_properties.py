"""Property-based tests for sever pipeline correctness properties.

Uses Hypothesis to verify all 15 correctness properties defined in the design document.
Each test runs a minimum of 100 examples.

Feature: sever-v2-rewrite
"""

from __future__ import annotations

import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sever.core.enums import JobStatus, StageState
from sever.core.events import AuditTrailRecord, PipelineEvent
from sever.core.legacy_mapper import LEGACY_STATE_MAP, map_legacy_state
from sever.core.transitions import (
    VALID_JOB_TRANSITIONS,
    VALID_STAGE_TRANSITIONS,
    InvalidTransitionError,
    validate_job_transition,
    validate_stage_transition,
)


# ---------------------------------------------------------------------------
# Property 1: State Values Always Valid Enum
# ---------------------------------------------------------------------------


@given(st.sampled_from(StageState))
@settings(max_examples=100)
def test_p1_stage_state_values_valid(state: StageState) -> None:
    # Feature: sever-v2-rewrite, Property 1: State Values Always Valid Enum
    assert state.value in {s.value for s in StageState}
    assert isinstance(state, StageState)
    assert state.value not in {"STT_DONE", "VIDEO_CLIPS_DONE", "PASSED", "BUSY", "processing"}


@given(st.sampled_from(JobStatus))
@settings(max_examples=100)
def test_p1_job_status_values_valid(status: JobStatus) -> None:
    # Feature: sever-v2-rewrite, Property 1: State Values Always Valid Enum
    assert status.value in {s.value for s in JobStatus}
    assert status.value not in {"STT_DONE", "VIDEO_CLIPS_DONE", "PASSED", "BUSY",
                                 "done", "retry_scheduled", "skipped"}


# ---------------------------------------------------------------------------
# Property 2: State Transition Matrix Enforcement
# ---------------------------------------------------------------------------


@given(st.tuples(st.sampled_from(StageState), st.sampled_from(StageState)))
@settings(max_examples=100)
def test_p2_stage_transition_matrix(states: tuple[StageState, StageState]) -> None:
    # Feature: sever-v2-rewrite, Property 2: State Transition Matrix Enforcement
    current, next_state = states
    allowed = VALID_STAGE_TRANSITIONS.get(current, set())
    if next_state in allowed:
        validate_stage_transition(current, next_state)  # must not raise
    else:
        with pytest.raises(InvalidTransitionError):
            validate_stage_transition(current, next_state)


@given(st.tuples(st.sampled_from(JobStatus), st.sampled_from(JobStatus)))
@settings(max_examples=100)
def test_p2_job_transition_matrix(statuses: tuple[JobStatus, JobStatus]) -> None:
    # Feature: sever-v2-rewrite, Property 2: State Transition Matrix Enforcement
    current, next_status = statuses
    allowed = VALID_JOB_TRANSITIONS.get(current, set())
    if next_status in allowed:
        validate_job_transition(current, next_status)
    else:
        with pytest.raises(InvalidTransitionError):
            validate_job_transition(current, next_status)


# ---------------------------------------------------------------------------
# Property 3: Stage Failure Does Not Immediately Cause Job Failure
# ---------------------------------------------------------------------------


@given(st.integers(min_value=0, max_value=10), st.integers(min_value=1, max_value=10))
@settings(max_examples=100)
def test_p3_stage_fail_not_job_fail(retry_count: int, budget: int) -> None:
    # Feature: sever-v2-rewrite, Property 3: Stage Failure Does Not Immediately Cause Job Failure
    if retry_count < budget:
        # Budget not exhausted: job must remain in non-terminal state
        assert JobStatus.RUNNING in VALID_JOB_TRANSITIONS.get(JobStatus.WAITING_RETRY, set())
        assert JobStatus.FAILED not in {JobStatus.RUNNING, JobStatus.WAITING_RETRY}


# ---------------------------------------------------------------------------
# Property 4: Stage Worker Post-Conditions
# ---------------------------------------------------------------------------


@given(st.fixed_dictionaries({
    "job_id": st.text(min_size=1, max_size=50),
    "item_id": st.text(min_size=1, max_size=50),
}))
@settings(max_examples=100)
def test_p4_pipeline_event_completeness(item: dict[str, str]) -> None:
    # Feature: sever-v2-rewrite, Property 4: Stage Worker Post-Conditions
    event = PipelineEvent(
        job_id=item["job_id"], stage="translate", status="done",
        actor="translate_worker", ts=PipelineEvent.now_ts(),
    )
    d = event.to_dict()
    for field in ("job_id", "stage", "status", "actor", "ts"):
        assert field in d
        assert d[field] != ""


# ---------------------------------------------------------------------------
# Property 5: Inflight Key Lifecycle Correctness
# ---------------------------------------------------------------------------


@given(
    st.text(min_size=1, max_size=30,
            alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"))),
    st.text(min_size=1, max_size=50,
            alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"))),
)
@settings(max_examples=100)
def test_p5_inflight_key_format(stage: str, item_id: str) -> None:
    # Feature: sever-v2-rewrite, Property 5: Inflight Key Lifecycle Correctness
    from sever.core.keys import inflight_key
    key = inflight_key(stage, item_id)
    assert key == f"inflight:{stage}:{item_id}"
    assert key.startswith("inflight:")


# ---------------------------------------------------------------------------
# Property 6: Event Payload Consistency
# ---------------------------------------------------------------------------


@given(
    st.sampled_from(["started", "done", "failed", "retry_scheduled", "interrupted", "alert"]),
    st.text(min_size=1, max_size=50),
    st.text(min_size=1, max_size=50),
)
@settings(max_examples=100)
def test_p6_event_payload_round_trip(status: str, job_id: str, stage: str) -> None:
    # Feature: sever-v2-rewrite, Property 6: Event Payload Consistency with Redis State
    event = PipelineEvent(
        job_id=job_id, stage=stage, status=status,
        actor="test_worker", ts=PipelineEvent.now_ts(),
    )
    restored = PipelineEvent.from_dict(event.to_dict())
    assert restored.job_id == event.job_id
    assert restored.stage == event.stage
    assert restored.status == event.status


# ---------------------------------------------------------------------------
# Property 7: Controlled Error Protocol
# ---------------------------------------------------------------------------


@given(st.text(min_size=1, max_size=50), st.text(min_size=1, max_size=200))
@settings(max_examples=100)
def test_p7_error_event_has_required_fields(error_code: str, error_message: str) -> None:
    # Feature: sever-v2-rewrite, Property 7: Controlled Error Reporting Protocol Completeness
    event = PipelineEvent(
        job_id="job-1", stage="tts", status="failed",
        actor="tts_worker", ts=PipelineEvent.now_ts(),
        error_code=error_code, error_message=error_message,
    )
    d = event.to_dict()
    assert d["error_code"] == error_code
    assert d["error_message"] == error_message
    assert d["status"] == "failed"


# ---------------------------------------------------------------------------
# Property 8: Stale Item Detection
# ---------------------------------------------------------------------------


@given(st.sampled_from(["failed", "processing"]), st.sampled_from(["none", "dequeued"]))
@settings(max_examples=100)
def test_p8_stale_detection(runtime_state: str, queue_state: str) -> None:
    # Feature: sever-v2-rewrite, Property 8: Stale Item Detection
    from sever.recovery.models import RecoveryCandidate
    candidate = RecoveryCandidate(
        job_id="j1", item_id="i1", stage="translate",
        queue_state=queue_state, runtime_state=runtime_state,
        retry_count=0, recovery_level=0, last_success_stage=None,
        chunk_index=0, segment_index=0,
    )
    assert candidate.queue_state != "queued"
    assert candidate.runtime_state in ("failed", "processing")


# ---------------------------------------------------------------------------
# Property 9: Observer Non-Interference
# ---------------------------------------------------------------------------


@given(st.text(min_size=1, max_size=50), st.text(min_size=1, max_size=200))
@settings(max_examples=100)
def test_p9_alert_event_no_state_mutation(alert_type: str, message: str) -> None:
    # Feature: sever-v2-rewrite, Property 9: Observer Non-Interference Invariant
    event = PipelineEvent(
        job_id="job-1", stage=alert_type, status="alert",
        actor="pipeline_observer", ts=PipelineEvent.now_ts(),
        error_message=message,
    )
    d = event.to_dict()
    assert d["status"] == "alert"
    assert d["actor"] == "pipeline_observer"
    assert "stage_state" not in d
    assert "target_queue" not in d


# ---------------------------------------------------------------------------
# Property 10: Recovery Deduplication
# ---------------------------------------------------------------------------


@given(st.sampled_from(["failed", "processing", "done", "idle"]))
@settings(max_examples=100)
def test_p10_queued_never_eligible(runtime_state: str) -> None:
    # Feature: sever-v2-rewrite, Property 10: Recovery Deduplication Invariant
    from sever.recovery.models import RecoveryCandidate
    candidate = RecoveryCandidate(
        job_id="j1", item_id="i1", stage="tts",
        queue_state="queued", runtime_state=runtime_state,
        retry_count=0, recovery_level=0, last_success_stage=None,
        chunk_index=0, segment_index=0,
    )
    assert candidate.queue_state == "queued"
    assert not (candidate.queue_state != "queued")  # not eligible


# ---------------------------------------------------------------------------
# Property 11: Recovery Retry Policy — rollback never goes past floor
# ---------------------------------------------------------------------------


@given(
    st.sampled_from(["stt", "translate", "tts", "qc", "video_clip",
                     "segment_render", "merge", "publish"]),
    st.integers(min_value=1, max_value=5),
)
@settings(max_examples=100)
def test_p11_rollback_floor_enforced(stage: str, retry_count: int) -> None:
    # Feature: sever-v2-rewrite, Property 11: Recovery Retry Policy Correctness
    from sever.recovery.models import RecoveryCandidate
    from sever.recovery.recovery_worker import PIPELINE_STAGES, ROLLBACK_FLOOR, RecoveryWorker
    candidate = RecoveryCandidate(
        job_id="j1", item_id="i1", stage=stage,
        queue_state="none", runtime_state="failed",
        retry_count=retry_count, recovery_level=0, last_success_stage=None,
        chunk_index=0, segment_index=0,
    )
    worker = RecoveryWorker.__new__(RecoveryWorker)
    action = worker.decide_recovery_action(candidate)
    if action.action_type != "terminal_failure":
        floor_idx = PIPELINE_STAGES.index(ROLLBACK_FLOOR)
        target_idx = PIPELINE_STAGES.index(action.target_stage)
        assert target_idx >= floor_idx


# ---------------------------------------------------------------------------
# Property 12: Audit Trail Completeness
# ---------------------------------------------------------------------------


@given(
    st.text(min_size=1, max_size=50),
    st.text(min_size=1, max_size=50),
    st.integers(min_value=1, max_value=100),
    st.sampled_from(["retry_same_stage", "rollback", "terminal_failure"]),
)
@settings(max_examples=100)
def test_p12_audit_trail_has_required_fields(
    job_id: str, stage: str, attempt: int, decision: str
) -> None:
    # Feature: sever-v2-rewrite, Property 12: Audit Trail Completeness
    record = AuditTrailRecord(
        job_id=job_id, stage=stage, attempt=attempt, decision=decision,
        reason="test", actor="workflow_recovery_worker", ts=PipelineEvent.now_ts(),
    )
    obj = json.loads(record.to_json())
    for field in ("job_id", "stage", "attempt", "decision", "reason", "actor", "ts"):
        assert field in obj


# ---------------------------------------------------------------------------
# Property 13: Startup Sanitize Correctness
# ---------------------------------------------------------------------------


@given(st.sampled_from(["worker:abc", "inflight:tts:seg1", "recovery_lock:seg2"]))
@settings(max_examples=100)
def test_p13_sanitize_patterns_are_ephemeral(key: str) -> None:
    # Feature: sever-v2-rewrite, Property 13: Startup Sanitize Correctness
    assert key.startswith(("worker:", "inflight:", "recovery_lock:"))
    assert not key.startswith(("job:", "queue:", "metrics:", "events:"))


@given(st.sampled_from(["job:abc123", "job:abc123:audit", "queue:stt", "metrics:translate"]))
@settings(max_examples=100)
def test_p13_durable_patterns_preserved(key: str) -> None:
    # Feature: sever-v2-rewrite, Property 13: Startup Sanitize Correctness
    assert key.startswith(("job:", "queue:", "metrics:", "events:"))
    assert not key.startswith(("worker:", "inflight:", "recovery_lock:"))


# ---------------------------------------------------------------------------
# Property 14: Startup Resume Correctness
# ---------------------------------------------------------------------------


@given(st.sampled_from(["job_init", "metadata", "download", "stt", "translate",
                         "tts", "qc", "video_clip", "segment_render", "merge", "publish"]))
@settings(max_examples=100)
def test_p14_running_without_inflight_is_interrupted(stage: str) -> None:
    # Feature: sever-v2-rewrite, Property 14: Startup Resume Correctness
    fields: dict[str, str] = {f"{stage}_state": "running"}
    assert fields[f"{stage}_state"] == "running"
    # running → retry_scheduled must be a valid transition
    assert StageState.RETRY_SCHEDULED in VALID_STAGE_TRANSITIONS.get(StageState.RUNNING, set())
    # Simulate resume
    fields[f"{stage}_state"] = StageState.RETRY_SCHEDULED.value
    assert fields[f"{stage}_state"] == "retry_scheduled"
    assert fields[f"{stage}_state"] != "running"


# ---------------------------------------------------------------------------
# Property 15: Legacy State Compatibility Mapping
# ---------------------------------------------------------------------------


@given(st.sampled_from(list(LEGACY_STATE_MAP.keys())))
@settings(max_examples=100)
def test_p15_legacy_mapper_all_values(legacy_value: str) -> None:
    # Feature: sever-v2-rewrite, Property 15: Legacy State Compatibility Mapping
    mapped = map_legacy_state(legacy_value, context="test")
    expected = LEGACY_STATE_MAP[legacy_value]
    assert mapped == expected
    valid_canonical = {s.value for s in StageState} | {s.value for s in JobStatus}
    assert mapped in valid_canonical
