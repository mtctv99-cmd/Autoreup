"""Unit tests for state transition validation (Task 2.3).

Feature: sever-v2-rewrite
Tests: Requirements 1.6, 1.9
"""

from __future__ import annotations

import pytest

from sever.core.enums import JobStatus, StageState
from sever.core.transitions import (
    InvalidTransitionError,
    validate_job_transition,
    validate_stage_transition,
)


class TestStageStateTransitions:
    """Test StageState transition matrix validation."""

    def test_valid_transitions_pass(self) -> None:
        """All valid stage transitions should pass without raising."""
        valid_cases = [
            # From PENDING
            (StageState.PENDING, StageState.RUNNING),
            (StageState.PENDING, StageState.FAILED),
            (StageState.PENDING, StageState.SKIPPED),
            (StageState.PENDING, StageState.RETRY_SCHEDULED),
            # From RUNNING
            (StageState.RUNNING, StageState.DONE),
            (StageState.RUNNING, StageState.FAILED),
            (StageState.RUNNING, StageState.RETRY_SCHEDULED),
            # From FAILED
            (StageState.FAILED, StageState.RETRY_SCHEDULED),
            (StageState.FAILED, StageState.SKIPPED),
            # From RETRY_SCHEDULED
            (StageState.RETRY_SCHEDULED, StageState.RUNNING),
            (StageState.RETRY_SCHEDULED, StageState.FAILED),
            (StageState.RETRY_SCHEDULED, StageState.SKIPPED),
        ]
        
        for current, next_state in valid_cases:
            # Should not raise
            validate_stage_transition(current, next_state)

    def test_invalid_transitions_raise(self) -> None:
        """Invalid stage transitions should raise InvalidTransitionError."""
        invalid_cases = [
            # From DONE (terminal — no outgoing transitions)
            (StageState.DONE, StageState.PENDING),
            (StageState.DONE, StageState.RUNNING),
            (StageState.DONE, StageState.FAILED),
            # From SKIPPED (terminal)
            (StageState.SKIPPED, StageState.PENDING),
            (StageState.SKIPPED, StageState.RUNNING),
            # Invalid from PENDING
            (StageState.PENDING, StageState.DONE),
            # Invalid from RUNNING
            (StageState.RUNNING, StageState.PENDING),
            (StageState.RUNNING, StageState.SKIPPED),
            # Invalid from FAILED
            (StageState.FAILED, StageState.PENDING),
            (StageState.FAILED, StageState.RUNNING),
            (StageState.FAILED, StageState.DONE),
        ]
        
        for current, next_state in invalid_cases:
            with pytest.raises(InvalidTransitionError) as exc_info:
                validate_stage_transition(current, next_state)
            assert exc_info.value.current == current.value
            assert exc_info.value.next_state == next_state.value

    def test_done_to_pending_rejected(self) -> None:
        """Requirement 1.6: done→pending must be rejected."""
        with pytest.raises(InvalidTransitionError) as exc_info:
            validate_stage_transition(StageState.DONE, StageState.PENDING)
        assert "done" in exc_info.value.current
        assert "pending" in exc_info.value.next_state

    def test_done_to_running_rejected(self) -> None:
        """Requirement 1.6: done→running must be rejected (unless explicit retry-from-scratch)."""
        with pytest.raises(InvalidTransitionError) as exc_info:
            validate_stage_transition(StageState.DONE, StageState.RUNNING)
        assert "done" in exc_info.value.current
        assert "running" in exc_info.value.next_state


class TestJobStatusTransitions:
    """Test JobStatus transition matrix validation."""

    def test_valid_transitions_pass(self) -> None:
        """All valid job transitions should pass without raising."""
        valid_cases = [
            # From PENDING
            (JobStatus.PENDING, JobStatus.RUNNING),
            (JobStatus.PENDING, JobStatus.CANCELLED),
            # From RUNNING
            (JobStatus.RUNNING, JobStatus.WAITING_RETRY),
            (JobStatus.RUNNING, JobStatus.COMPLETED),
            (JobStatus.RUNNING, JobStatus.FAILED),
            (JobStatus.RUNNING, JobStatus.CANCELLED),
            (JobStatus.RUNNING, JobStatus.INTERRUPTED),
            # From WAITING_RETRY
            (JobStatus.WAITING_RETRY, JobStatus.RUNNING),
            (JobStatus.WAITING_RETRY, JobStatus.FAILED),
            (JobStatus.WAITING_RETRY, JobStatus.CANCELLED),
            # From INTERRUPTED
            (JobStatus.INTERRUPTED, JobStatus.RUNNING),
            (JobStatus.INTERRUPTED, JobStatus.WAITING_RETRY),
            (JobStatus.INTERRUPTED, JobStatus.FAILED),
            (JobStatus.INTERRUPTED, JobStatus.CANCELLED),
        ]
        
        for current, next_status in valid_cases:
            # Should not raise
            validate_job_transition(current, next_status)

    def test_invalid_transitions_raise(self) -> None:
        """Invalid job transitions should raise InvalidTransitionError."""
        invalid_cases = [
            # From COMPLETED (terminal)
            (JobStatus.COMPLETED, JobStatus.PENDING),
            (JobStatus.COMPLETED, JobStatus.RUNNING),
            (JobStatus.COMPLETED, JobStatus.FAILED),
            # From FAILED (terminal)
            (JobStatus.FAILED, JobStatus.PENDING),
            (JobStatus.FAILED, JobStatus.RUNNING),
            (JobStatus.FAILED, JobStatus.COMPLETED),
            # From CANCELLED (terminal)
            (JobStatus.CANCELLED, JobStatus.PENDING),
            (JobStatus.CANCELLED, JobStatus.RUNNING),
            # Invalid from PENDING
            (JobStatus.PENDING, JobStatus.COMPLETED),
            (JobStatus.PENDING, JobStatus.FAILED),
            (JobStatus.PENDING, JobStatus.WAITING_RETRY),
            # Invalid from RUNNING
            (JobStatus.RUNNING, JobStatus.PENDING),
            # Invalid from WAITING_RETRY
            (JobStatus.WAITING_RETRY, JobStatus.PENDING),
            (JobStatus.WAITING_RETRY, JobStatus.COMPLETED),
            (JobStatus.WAITING_RETRY, JobStatus.INTERRUPTED),
        ]
        
        for current, next_status in invalid_cases:
            with pytest.raises(InvalidTransitionError) as exc_info:
                validate_job_transition(current, next_status)
            assert exc_info.value.current == current.value
            assert exc_info.value.next_state == next_status.value

    def test_terminal_states_have_no_outgoing_transitions(self) -> None:
        """Terminal job states (completed, failed, cancelled) should reject all transitions."""
        terminal_states = [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED]
        all_states = list(JobStatus)
        
        for terminal in terminal_states:
            for next_status in all_states:
                if next_status == terminal:
                    continue  # Same state is not a transition
                with pytest.raises(InvalidTransitionError):
                    validate_job_transition(terminal, next_status)


class TestEnumValues:
    """Test that enum values match the spec exactly."""

    def test_job_status_values(self) -> None:
        expected = {
            "pending",
            "running",
            "waiting_retry",
            "completed",
            "failed",
            "cancelled",
            "interrupted",
            "ready_for_upload",
            "uploading",
            "uploaded",
            "upload_failed",
        }
        actual = {status.value for status in JobStatus}
        assert actual == expected

    def test_stage_state_values(self) -> None:
        """StageState must have exactly 6 values as per Requirement 1.2."""
        expected = {
            "pending",
            "running",
            "done",
            "failed",
            "retry_scheduled",
            "skipped",
        }
        actual = {state.value for state in StageState}
        assert actual == expected

    def test_no_legacy_values_in_job_status(self) -> None:
        """Requirement 1.5: JobStatus must NOT contain legacy values like STT_DONE, BUSY, etc."""
        forbidden = {"STT_DONE", "VIDEO_CLIPS_DONE", "PASSED", "BUSY", "DONE"}
        actual = {status.value.upper() for status in JobStatus}
        assert actual.isdisjoint(forbidden), f"JobStatus contains forbidden legacy values: {actual & forbidden}"
