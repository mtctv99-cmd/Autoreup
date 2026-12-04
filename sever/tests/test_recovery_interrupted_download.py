import json
from unittest.mock import AsyncMock, patch

import pytest

from sever.core.blackboard import BlackboardClient
from sever.recovery import recovery_executor as executor
from sever.recovery.classifier import ClassifierDecisionType, ClassifierInput, classify
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.tests.test_blackboard import _FakeRedis


def _candidate():
    return RecoveryCandidate(
        "interrupted-download", "interrupted-download", "download",
        QueueState.NONE, RuntimeState.PROCESSING, 0, 0, None, None, None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, "pending", "running", "failed", "retry_scheduled"])
@pytest.mark.parametrize("action_type", ["retry_same_stage", "rollback"])
async def test_unfinished_download_cannot_advance_from_persisted_source(tmp_path, state, action_type):
    redis = _FakeRedis()
    board = BlackboardClient(redis)
    source = tmp_path / "complete.speed0.85.mp4"
    source.write_bytes(b"source persisted before subtitle erasure")
    fields = {"video_path": str(source)}
    if state is not None:
        fields["download_state"] = state
    await redis.hset("job:interrupted-download", mapping=fields)
    action = RecoveryAction(_candidate(), action_type, "download", "interrupted stage")

    refined = await executor._refine_action_with_artifacts(redis, board, action)

    assert refined is action
    assert await board.get_job_fields("interrupted-download") == fields
    assert source.read_bytes() == b"source persisted before subtitle erasure"


@pytest.mark.asyncio
async def test_completed_download_still_reuses_source_for_watermark(tmp_path):
    redis = _FakeRedis()
    board = BlackboardClient(redis)
    source = tmp_path / "complete.mp4"
    source.write_bytes(b"complete source")
    await redis.hset("job:interrupted-download", mapping={
        "download_state": "done", "video_path": str(source),
    })
    action = RecoveryAction(_candidate(), "retry_same_stage", "download", "existing artifact")

    refined = await executor._refine_action_with_artifacts(redis, board, action)

    assert refined.target_stage == "watermark"
    assert refined.action_type == "rollback"


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_interrupted_persist_done_uses_canonical_download_retry_and_parent_hold(tmp_path, held):
    redis = _FakeRedis()
    board = BlackboardClient(redis)
    source = tmp_path / "complete.speed0.85.mp4"
    source.write_bytes(b"complete source is retained")
    fields = {
        "status": "interrupted", "download_state": "running",
        "video_path": str(source), "output_dir": str(tmp_path),
        "video_url": "offline-placeholder", "runtime_state": "processing",
        "queue_state": "none", "retry_count": "0",
    }
    if held:
        fields.update({"recovery_terminal": "true", "recovery_terminal_stage": "download"})
    await redis.hset("job:interrupted-download", mapping=fields)
    await redis.sadd("jobs:all", "interrupted-download")
    await redis.sadd("jobs:active", "interrupted-download")
    for i in range(38):
        await board.enqueue_stage_item("download", {"job_id": f"queued-{i}", "item_id": f"queued-{i}"})
    before = await redis.lrange("queue:download", 0, -1)
    decision = classify(ClassifierInput(
        "interrupted-download", "interrupted-download", "download", "job", "interrupted",
        stage_state="running", inflight_valid=False, readiness_ready=True,
    ))
    assert decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE

    with patch.object(executor, "write_audit_trail", new=AsyncMock()):
        await executor.execute_decision(redis, board, None, decision, _candidate())

    after = await redis.lrange("queue:download", 0, -1)
    actual = await board.get_job_fields("interrupted-download")
    assert after[:38] == before
    assert await redis.lrange("queue:watermark", 0, -1) == []
    assert source.read_bytes() == b"complete source is retained"
    if held:
        assert actual == fields
        assert after == before
        assert await redis.get("retry:attempt:interrupted-download") is None
        assert await redis.get("retry:hold:interrupted-download") is None
    else:
        assert len(after) == 39
        assert json.loads(after[-1])["job_id"] == "interrupted-download"
        assert actual["download_state"] == "pending"
        assert actual["watermark_state"] == "pending"
        assert actual["status"] == "running"
        assert actual["queue_state"] == "queued"
        assert actual["retry_count"] == "1"
        assert actual["retry_count_current_stage"] == "1"
        assert "recovery_deferred" not in actual
        assert await redis.get("retry:attempt:interrupted-download") in ("1", b"1")
        assert await redis.get("retry:hold:interrupted-download") in ("1", b"1")
