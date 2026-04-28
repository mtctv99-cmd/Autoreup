"""Unit tests for StageWorkerBase.

Tests the core lifecycle and error handling of the pipeline stage worker.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sever.core.enums import StageState
from sever.core.stage_worker_base import StageWorkerBase


class ConcreteTestWorker(StageWorkerBase):
    """Concrete implementation of StageWorkerBase for testing."""

    async def load_input(self, item: dict) -> Any:
        return item

    async def validate_preconditions(self, stage_input: Any) -> None:
        if stage_input.get("fail_precondition"):
            raise ValueError("Precondition failed")

    async def execute_stage(self, stage_input: Any) -> Any:
        if stage_input.get("fail_execution"):
            raise RuntimeError("Execution failed")
        return {"result": "ok"}

    async def persist_done(self, output: Any) -> None:
        pass

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: Any) -> None:
        pass


@pytest.fixture
def mock_deps():
    return {
        "redis": AsyncMock(),
        "blackboard": AsyncMock(),
        "queue_consumer": AsyncMock(),
        "heartbeat": AsyncMock(),
        "inflight": AsyncMock(),
        "metrics": AsyncMock(),
        "event_emitter": AsyncMock(),
    }


@pytest.fixture
def worker(mock_deps):
    return ConcreteTestWorker(
        redis=mock_deps["redis"],
        blackboard=mock_deps["blackboard"],
        queue_consumer=mock_deps["queue_consumer"],
        heartbeat=mock_deps["heartbeat"],
        inflight=mock_deps["inflight"],
        metrics=mock_deps["metrics"],
        stage="translate",  # Use a valid stage name from contracts.py
        queue_name="queue:translate",
        worker_id="worker-1",
        event_emitter=mock_deps["event_emitter"],
    )


@pytest.mark.asyncio
async def test_process_item_success(worker, mock_deps):
    """Test full successful item processing lifecycle."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0}
    mock_deps["inflight"].claim.return_value = True

    # Mock internal helpers
    worker._mark_stage_running = AsyncMock()
    worker._mark_stage_done = AsyncMock()
    worker.load_input = AsyncMock(return_value="input")
    worker.validate_preconditions = AsyncMock()
    worker.execute_stage = AsyncMock(return_value="output")
    worker.persist_done = AsyncMock()
    worker.emit_next = AsyncMock()

    await worker._process_item(item)

    # Verify lifecycle steps
    mock_deps["inflight"].claim.assert_called_once()
    worker._mark_stage_running.assert_called_once_with(item)
    worker.load_input.assert_called_once_with(item)
    worker.validate_preconditions.assert_called_once_with("input")
    worker.execute_stage.assert_called_once_with("input")
    worker.persist_done.assert_called_once_with("output")
    worker._mark_stage_done.assert_called_once_with(item)
    worker.emit_next.assert_called_once_with("output")
    mock_deps["metrics"].record_stage_duration.assert_called_once()
    mock_deps["inflight"].release.assert_called_once_with("translate", "item-1")


@pytest.mark.asyncio
async def test_process_item_claim_fails(worker, mock_deps):
    """Test that item is skipped if inflight claim fails."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0}
    mock_deps["inflight"].claim.return_value = False
    
    worker._mark_stage_running = AsyncMock()

    await worker._process_item(item)

    mock_deps["inflight"].claim.assert_called_once()
    worker._mark_stage_running.assert_not_called()


@pytest.mark.asyncio
async def test_process_item_precondition_failure(worker, mock_deps):
    """Test error handling when validate_preconditions fails."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "fail_precondition": True}
    mock_deps["inflight"].claim.return_value = True
    
    # We want to test handle_controlled_error is called
    worker.handle_controlled_error = AsyncMock()

    await worker._process_item(item)

    worker.handle_controlled_error.assert_called_once()
    args = worker.handle_controlled_error.call_args[0]
    assert args[0] == item
    assert isinstance(args[1], ValueError)
    assert str(args[1]) == "Precondition failed"


@pytest.mark.asyncio
async def test_process_item_execution_failure(worker, mock_deps):
    """Test error handling when execute_stage fails."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "fail_execution": True}
    mock_deps["inflight"].claim.return_value = True
    
    worker.handle_controlled_error = AsyncMock()

    await worker._process_item(item)

    worker.handle_controlled_error.assert_called_once()
    args = worker.handle_controlled_error.call_args[0]
    assert args[0] == item
    assert isinstance(args[1], RuntimeError)
    assert str(args[1]) == "Execution failed"


@pytest.mark.asyncio
async def test_handle_controlled_error_steps(worker, mock_deps):
    """Test the 5-step error protocol in handle_controlled_error."""
    item = {"item_id": "item-1", "job_id": "job-1"}
    error = ValueError("boom")
    
    # Setup mocks for blackboard state checks
    mock_deps["blackboard"].get_stage_state.return_value = StageState.RUNNING
    worker._mark_stage_failed = AsyncMock()
    worker._write_error_fields = AsyncMock()
    worker._emit_event = AsyncMock()

    await worker.handle_controlled_error(item, error)

    # Step 1: Release inflight
    mock_deps["inflight"].release.assert_called_with("translate", "item-1")
    
    # Step 2: Mark failed
    worker._mark_stage_failed.assert_called_once_with(item)
    
    # Step 3: Write error fields
    worker._write_error_fields.assert_called_once_with(item, error)
    
    # Step 4: Emit event
    worker._emit_event.assert_called_once()
    
    # Step 5: Metrics recorded
    mock_deps["metrics"].record_stage_error.assert_called_once_with("translate", "ValueError")


@pytest.mark.asyncio
async def test_worker_run_loop_termination(worker, mock_deps):
    """Test that the worker loop terminates when _running is False."""
    mock_deps["queue_consumer"].dequeue.side_effect = [
        {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0},
        None
    ]
    
    worker._process_item = AsyncMock()
    
    # We want to stop the worker after it processes one item
    async def side_effect(*args, **kwargs):
        await worker.stop()
        
    worker._process_item.side_effect = side_effect
    
    # Use start() instead of run() to ensure signal handlers are "installed" (though mocked here)
    # But start() calls run() which we want to test.
    await worker.start()
    
    assert worker._process_item.call_count >= 1
    mock_deps["heartbeat"].start.assert_called_once()
    mock_deps["heartbeat"].stop.assert_called_once()


@pytest.mark.asyncio
async def test_mark_stage_helpers(worker, mock_deps):
    """Test that stage state helpers call the correct blackboard methods."""
    # Job scope
    item_job = {"job_id": "job-1"}
    await worker._mark_stage_running(item_job)
    mock_deps["blackboard"].set_job_stage_state.assert_called_with(
        "job-1", "translate", StageState.PENDING, StageState.RUNNING
    )

    # Chunk scope
    item_chunk = {"job_id": "job-1", "chunk_index": "2"}
    await worker._mark_stage_done(item_chunk)
    mock_deps["blackboard"].set_chunk_stage_state.assert_called_with(
        "job-1", 2, "translate", StageState.RUNNING, StageState.DONE
    )

    # Segment scope
    item_segment = {"job_id": "job-1", "chunk_index": "2", "segment_index": "3"}
    await worker._mark_stage_failed(item_segment)
    mock_deps["blackboard"].set_segment_stage_state.assert_called_with(
        "job-1", 2, 3, "translate", StageState.RUNNING, StageState.FAILED
    )
