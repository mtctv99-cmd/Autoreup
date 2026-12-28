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
    blackboard = AsyncMock()
    blackboard.get_job_fields.return_value = {}
    # Default to a successful CAS so happy-path tests don't have to wire it
    # explicitly. Tests asserting stale behaviour set this to False.
    blackboard.cas_stage_state_for_item.return_value = True
    return {
        "redis": AsyncMock(),
        "blackboard": blackboard,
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
async def test_download_stage_uses_long_inflight_ttl(mock_deps):
    worker = ConcreteTestWorker(
        redis=mock_deps["redis"],
        blackboard=mock_deps["blackboard"],
        queue_consumer=mock_deps["queue_consumer"],
        heartbeat=mock_deps["heartbeat"],
        inflight=mock_deps["inflight"],
        metrics=mock_deps["metrics"],
        stage="download",
        queue_name="queue:download",
        worker_id="download-1",
        event_emitter=mock_deps["event_emitter"],
    )
    item = {"item_id": "job-1", "job_id": "job-1"}
    mock_deps["blackboard"].get_stage_state.return_value = StageState.PENDING
    mock_deps["inflight"].claim.return_value = True
    worker.load_input = AsyncMock(return_value="input")
    worker.validate_preconditions = AsyncMock()
    worker.execute_stage = AsyncMock(return_value="output")
    worker.persist_done = AsyncMock()
    worker.emit_next = AsyncMock()

    await worker._process_item(item)

    assert mock_deps["inflight"].claim.call_args.kwargs["ttl"] >= 180


@pytest.mark.asyncio
async def test_process_item_success(worker, mock_deps):
    """Test full successful item processing lifecycle."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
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
    mock_deps["inflight"].renew.assert_awaited_with("translate", "item-1", worker._inflight_ttl)
    mock_deps["inflight"].release.assert_called_once_with("translate", "item-1")


@pytest.mark.asyncio
async def test_process_item_updates_heartbeat_observability(worker, mock_deps):
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 2, "segment_index": 3, "language": '["vi"]'}
    mock_deps["inflight"].claim.return_value = True
    worker._mark_stage_running = AsyncMock(return_value=True)
    worker._mark_stage_done = AsyncMock()
    worker.load_input = AsyncMock(return_value="input")
    worker.validate_preconditions = AsyncMock()
    worker.execute_stage = AsyncMock(return_value="output")
    worker.persist_done = AsyncMock()
    worker.emit_next = AsyncMock()

    await worker._process_item(item)

    busy_call = mock_deps["heartbeat"].mark_busy.call_args_list[0]
    assert busy_call.kwargs["stage"] == "translate"
    assert busy_call.kwargs["queue"] == "queue:translate"
    assert busy_call.kwargs["item"] == item
    assert isinstance(busy_call.kwargs["claimed_at"], str)
    mock_deps["heartbeat"].mark_idle.assert_called_once_with(processed=True)


@pytest.mark.asyncio
async def test_process_item_success_clears_stale_chunk_error(worker, mock_deps):
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
    mock_deps["inflight"].claim.return_value = True

    worker._mark_stage_running = AsyncMock()
    worker._mark_stage_done = AsyncMock()
    worker.load_input = AsyncMock(return_value="input")
    worker.validate_preconditions = AsyncMock()
    worker.execute_stage = AsyncMock(return_value="output")
    worker.persist_done = AsyncMock()
    worker.emit_next = AsyncMock()

    await worker._process_item(item)

    mock_deps["blackboard"].clear_chunk_fields.assert_called_with(
        "job-1", 0, ("error_code", "error_message")
    )


@pytest.mark.asyncio
async def test_clear_error_fields_uses_segment_scope(worker, mock_deps):
    await worker._clear_error_fields({"job_id": "job-1", "chunk_index": 2, "segment_index": 3})

    mock_deps["blackboard"].clear_segment_fields.assert_called_once_with(
        "job-1", 2, 3, ("error_code", "error_message")
    )


@pytest.mark.asyncio
async def test_clear_error_fields_uses_job_scope(worker, mock_deps):
    await worker._clear_error_fields({"job_id": "job-1"})

    mock_deps["blackboard"].clear_job_fields.assert_called_once_with(
        "job-1", ("error_code", "error_message")
    )


@pytest.mark.asyncio
async def test_clear_queue_state_uses_chunk_scope(worker, mock_deps):
    await worker._clear_queue_state({"job_id": "job-1", "chunk_index": 2})

    mock_deps["blackboard"].set_chunk_fields.assert_called_once_with(
        "job-1", 2, {"queue_state": "none"}
    )


@pytest.mark.asyncio
async def test_process_item_clears_queue_state_after_dequeue(worker, mock_deps):
    """When item is already claimed by another worker, queue_state is NOT
    cleared (it belongs to the other worker's item scope)."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
    mock_deps["inflight"].claim.return_value = True
    worker._mark_stage_running = AsyncMock(return_value=False)

    await worker._process_item(item)

    mock_deps["blackboard"].set_chunk_fields.assert_not_called()
    mock_deps["inflight"].release.assert_called_once_with("translate", "item-1")


@pytest.mark.asyncio
async def test_process_item_claim_fails(worker, mock_deps):
    """Test that item is skipped if inflight claim fails."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
    mock_deps["inflight"].claim.return_value = False

    worker._mark_stage_running = AsyncMock()

    await worker._process_item(item)

    mock_deps["inflight"].claim.assert_called_once()
    mock_deps["queue_consumer"].enqueue.assert_not_awaited()
    worker._mark_stage_running.assert_not_called()


@pytest.mark.asyncio
async def test_process_item_skips_terminal_job(worker, mock_deps):
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
    mock_deps["blackboard"].get_job_fields.return_value = {"status": "ready_for_upload"}
    mock_deps["inflight"].claim.return_value = True

    worker._mark_stage_running = AsyncMock()
    worker.load_input = AsyncMock()

    await worker._process_item(item)

    mock_deps["inflight"].claim.assert_called_once()
    mock_deps["inflight"].release.assert_called_once_with("translate", "item-1")
    worker._mark_stage_running.assert_not_called()
    worker.load_input.assert_not_called()


@pytest.mark.asyncio
async def test_process_item_skips_stale_queue_item_for_done_stage(worker, mock_deps):
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
    # Both CAS attempts (PENDING, RETRY_SCHEDULED) miss because the stage is
    # already DONE — _mark_stage_running must return False and skip.
    mock_deps["blackboard"].cas_stage_state_for_item.return_value = False
    mock_deps["blackboard"].get_stage_state.return_value = StageState.DONE
    mock_deps["inflight"].claim.return_value = True

    worker.load_input = AsyncMock()

    await worker._process_item(item)

    mock_deps["inflight"].release.assert_called_once_with("translate", "item-1")
    worker.load_input.assert_not_called()


@pytest.mark.asyncio
async def test_process_item_skips_stale_queue_item_for_running_stage(worker, mock_deps):
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'}
    mock_deps["blackboard"].cas_stage_state_for_item.return_value = False
    mock_deps["blackboard"].get_stage_state.return_value = StageState.RUNNING
    mock_deps["inflight"].claim.return_value = True

    worker.load_input = AsyncMock()

    await worker._process_item(item)

    mock_deps["inflight"].release.assert_called_once_with("translate", "item-1")
    worker.load_input.assert_not_called()


@pytest.mark.asyncio
async def test_process_item_precondition_failure(worker, mock_deps):
    """Test error handling when validate_preconditions fails."""
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]', "fail_precondition": True}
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
    item = {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]', "fail_execution": True}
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
    mock_deps["blackboard"].get_chunk_fields = AsyncMock(return_value={})
    mock_deps["blackboard"].get_segment_fields = AsyncMock(return_value={})
    worker._mark_stage_retry_scheduled = AsyncMock()
    worker._write_error_fields = AsyncMock()
    worker._increment_retry_count = AsyncMock(return_value=1)
    worker._emit_event = AsyncMock()
    worker._queue_consumer.enqueue = AsyncMock()

    await worker.handle_controlled_error(item, error)

    # Step 1: Mark retry_scheduled (CAS before inflight release)
    worker._mark_stage_retry_scheduled.assert_called_once_with(item)

    # Step 2: Release inflight
    mock_deps["inflight"].release.assert_called_with("translate", "item-1")

    # Step 3: Write error fields
    worker._write_error_fields.assert_called_once_with(item, error)

    # Step 4: Increment retry_count
    worker._increment_retry_count.assert_called_once_with("job-1", chunk_index=None, segment_index=None)

    # Step 5: Re-enqueue
    worker._queue_consumer.enqueue.assert_awaited_once()

    # Step 6: Emit event
    worker._emit_event.assert_called_once()

    # Step 7: Metrics recorded
    mock_deps["metrics"].record_stage_error.assert_called_once_with("translate", "ValueError")


@pytest.mark.asyncio
async def test_handle_controlled_error_permanent_error_fails_without_requeue(worker, mock_deps):
    """A permanent-error marker must mark the stage FAILED without requeueing
    and without incrementing retry_count — recovery classifies it instead of
    churning the self-retry budget."""
    worker._PERMANENT_ERROR_MARKERS = ("boom",)
    item = {"item_id": "item-1", "job_id": "job-1"}
    error = ValueError("Upload target not found: boom-channel")

    mock_deps["blackboard"].get_stage_state.return_value = StageState.RUNNING
    worker._mark_stage_retry_scheduled = AsyncMock()
    worker._write_error_fields = AsyncMock()
    worker._increment_retry_count = AsyncMock(return_value=1)
    worker._emit_event = AsyncMock()
    worker._queue_consumer.enqueue = AsyncMock()

    await worker.handle_controlled_error(item, error)

    # No increment, no requeue
    worker._increment_retry_count.assert_not_called()
    worker._queue_consumer.enqueue.assert_not_called()
    # Marked FAILED instead of retrying
    mock_deps["blackboard"].cas_stage_state_for_item.assert_called_with(
        item, "translate", StageState.RUNNING, StageState.FAILED
    )
    # Error fields still written + event emitted
    worker._write_error_fields.assert_called_once_with(item, error)
    worker._emit_event.assert_called_once()


@pytest.mark.asyncio
async def test_worker_run_loop_termination(worker, mock_deps):
    """Test that the worker loop terminates when _running is False."""
    mock_deps["queue_consumer"].dequeue.side_effect = [
        {"item_id": "item-1", "job_id": "job-1", "chunk_index": 0, "language": '["vi"]'},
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
async def test_mark_stage_running_accepts_retry_scheduled_job(worker, mock_deps):
    """When CAS from PENDING fails but RETRY_SCHEDULED succeeds, the worker
    must still claim the item — recovery requeues land in RETRY_SCHEDULED."""
    item = {"job_id": "job-1"}
    # First CAS (PENDING) misses, second CAS (RETRY_SCHEDULED) succeeds.
    mock_deps["blackboard"].cas_stage_state_for_item.side_effect = [False, True]

    result = await worker._mark_stage_running(item)

    assert result is True
    calls = mock_deps["blackboard"].cas_stage_state_for_item.call_args_list
    assert len(calls) == 2
    assert calls[0].args == (item, "translate", StageState.PENDING, StageState.RUNNING)
    assert calls[1].args == (item, "translate", StageState.RETRY_SCHEDULED, StageState.RUNNING)


@pytest.mark.asyncio
async def test_mark_stage_helpers(worker, mock_deps):
    """Stage state helpers must reach the right CAS / set_*_state path per scope."""
    # Job scope — first CAS attempt (PENDING) succeeds.
    item_job = {"job_id": "job-1"}
    await worker._mark_stage_running(item_job)
    mock_deps["blackboard"].cas_stage_state_for_item.assert_called_with(
        item_job, "translate", StageState.PENDING, StageState.RUNNING
    )

    # Chunk scope — _mark_stage_done uses cas_stage_state_for_item, not set_chunk_stage_state.
    item_chunk = {"job_id": "job-1", "chunk_index": "2"}
    await worker._mark_stage_done(item_chunk)
    mock_deps["blackboard"].cas_stage_state_for_item.assert_called_with(
        item_chunk, "translate", StageState.RUNNING, StageState.DONE
    )

    # Segment scope — _mark_stage_failed uses cas_stage_state_for_item, not set_segment_stage_state.
    item_segment = {"job_id": "job-1", "chunk_index": "2", "segment_index": "3"}
    await worker._mark_stage_failed(item_segment)
    mock_deps["blackboard"].cas_stage_state_for_item.assert_called_with(
        item_segment, "translate", StageState.RUNNING, StageState.FAILED
    )


@pytest.mark.asyncio
async def test_no_transcript_index_zero_marks_running(mock_deps):
    """no_transcript_index=0 must still be routed correctly via CAS."""
    worker = ConcreteTestWorker(
        redis=mock_deps["redis"],
        blackboard=mock_deps["blackboard"],
        queue_consumer=mock_deps["queue_consumer"],
        heartbeat=mock_deps["heartbeat"],
        inflight=mock_deps["inflight"],
        metrics=mock_deps["metrics"],
        stage="no_transcript_render",
        queue_name="queue:no_transcript_render",
        worker_id="worker-1",
        event_emitter=mock_deps["event_emitter"],
    )

    item = {"job_id": "job-1", "chunk_index": 2, "no_transcript_index": 0}
    result = await worker._mark_stage_running(item)

    assert result is True
    mock_deps["blackboard"].cas_stage_state_for_item.assert_called_with(
        item, "no_transcript_render", StageState.PENDING, StageState.RUNNING
    )


@pytest.mark.asyncio
async def test_stage_worker_parks_transient_nvenc_error_with_stage_retry_at(monkeypatch):
    from sever.core.blackboard import BlackboardClient
    from sever.recovery.classifier import ClassifierDecisionType, classify
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.snapshot import RecoverySnapshotBuilder
    from sever.startup.resume import _resume_job
    from sever.tests.test_blackboard import _FakeRedis

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    w = ConcreteTestWorker(
        redis=redis,
        blackboard=bb,
        queue_consumer=AsyncMock(),
        heartbeat=AsyncMock(),
        inflight=AsyncMock(),
        metrics=AsyncMock(),
        stage="overlay_chunk",
        queue_name="queue:overlay_chunk",
        worker_id="w-1",
        event_emitter=AsyncMock(),
    )
    await bb.set_job_fields("job-1", {"status": "running", "num_chunks": "1"})
    await bb.set_chunk_fields("job-1", 0, {"overlay_chunk_state": "running"})
    item = {"job_id": "job-1", "chunk_index": 0, "item_id": "job:job-1:chunk:0:vi", "language": "vi"}

    await w.handle_controlled_error(item, RuntimeError("OpenEncodeSessionEx failed: incompatible client key"))

    chunk = await bb.get_chunk_fields("job-1", 0)
    assert chunk["overlay_chunk_state"] == "retry_scheduled"
    assert chunk.get("retry_count", "0") == "0"
    retry_at = float(chunk["stage_retry_at:overlay_chunk"])
    assert retry_at > time.time()
    w._queue_consumer.enqueue.assert_not_awaited()
    assert not await w._mark_stage_running(item)
    await bb.set_chunk_fields("job-1", 0, {"overlay_chunk_state:en": "pending"})
    assert await w._mark_stage_running({**item, "item_id": "job:job-1:chunk:0:en", "language": "en"})

    candidate = RecoveryCandidate("job-1", item["item_id"], "overlay_chunk", QueueState.NONE, RuntimeState.FAILED, 0, 0, None, chunk_index=0, segment_index=None)
    snap = RecoverySnapshotBuilder(redis, bb)
    assert classify((await snap.build_for_candidate(candidate)).to_classifier_input()).decision_type == ClassifierDecisionType.SKIP
    assert not await _resume_job(redis, f"job:job-1:chunk:0", "overlay_chunk", "job-1", item["item_id"], None, fields=chunk)


@pytest.mark.asyncio
async def test_expired_worker_cannot_persist_or_release_new_claim():
    from sever.core.blackboard import BlackboardClient
    from sever.core.inflight import InflightService
    from sever.tests.test_blackboard import _FakeRedis

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields("job-cas", {"status": "running", "download_state": "pending"})
    inflight = InflightService(bb)
    w = ConcreteTestWorker(
        redis=redis, blackboard=bb, queue_consumer=AsyncMock(), heartbeat=AsyncMock(),
        inflight=inflight, metrics=AsyncMock(), stage="download", queue_name="queue:download",
        worker_id="old", event_emitter=AsyncMock(),
    )

    async def replace_lease(_):
        await redis.delete("inflight:download:job-cas")
        assert await bb.create_inflight("download", "job-cas", "new", 60, {"lease_token": "new-token"})
        return {"job_id": "job-cas"}

    async def persist(_):
        await bb.set_job_fields("job-cas", {"video_path": "stale.mp4"})

    w.execute_stage = replace_lease
    w.persist_done = persist
    w.emit_next = AsyncMock()
    await w._process_item({"job_id": "job-cas", "item_id": "job-cas"})

    fields = await bb.get_job_fields("job-cas")
    assert "video_path" not in fields
    assert fields["download_state"] == "running"
    assert (await bb.get_inflight("download", "job-cas"))["worker_id"] == "new"
    w.emit_next.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_persists_cooldown_before_releasing_owned_lease():
    from sever.core.blackboard import BlackboardClient
    from sever.core.inflight import InflightService
    from sever.tests.test_blackboard import _FakeRedis

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields("job-wait", {"status": "running", "download_state": "pending"})
    w = ConcreteTestWorker(
        redis=redis, blackboard=bb, queue_consumer=AsyncMock(), heartbeat=AsyncMock(),
        inflight=InflightService(bb), metrics=AsyncMock(), stage="download", queue_name="queue:download",
        worker_id="worker", event_emitter=AsyncMock(),
    )
    w.execute_stage = AsyncMock(side_effect=RuntimeError("connection reset"))
    w._transient_retry_delay = lambda *_: 60
    await w._process_item({"job_id": "job-wait", "item_id": "job-wait"})

    fields = await bb.get_job_fields("job-wait")
    assert fields["download_state"] == "retry_scheduled"
    assert float(fields["stage_retry_at:download"]) > 0
    assert fields["error_code"] == "RuntimeError"
    assert not await redis.exists("inflight:download:job-wait")
    w._queue_consumer.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_mark_stage_done_does_not_take_ownership_back_from_recovery(tmp_path):
    from sever.core.blackboard import BlackboardClient
    from sever.core.stage_worker_base import StageCasConflict
    from sever.tests.test_blackboard import _FakeRedis

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    vid = tmp_path / "video.mp4"
    vid.write_bytes(b"x" * 2048)
    await bb.set_job_fields("job-cas", {
        "status": "running",
        "download_state": StageState.RETRY_SCHEDULED.value,
        "video_path": str(vid),
    })
    w = ConcreteTestWorker(
        redis=redis,
        blackboard=bb,
        queue_consumer=AsyncMock(),
        heartbeat=AsyncMock(),
        inflight=AsyncMock(),
        metrics=AsyncMock(),
        stage="download",
        queue_name="queue:download",
        worker_id="w-1",
        event_emitter=AsyncMock(),
    )
    with pytest.raises(StageCasConflict):
        await w._mark_stage_done({"job_id": "job-cas", "item_id": "job-cas"})
    assert (await bb.get_job_fields("job-cas"))["download_state"] == StageState.RETRY_SCHEDULED.value
