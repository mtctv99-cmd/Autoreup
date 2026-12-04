"""Queued publish must not consume an unfinished language's final artifact."""
from unittest.mock import AsyncMock

import pytest

from sever.core.keys import job_key
from sever.core.stage_readiness import StageNotReadyError
from sever.tests.test_blackboard import _FakeRedis
from sever.tests.test_publish_worker import _worker
from sever.workers.publish_worker import PublishOutput


async def _setup(tmp_path, **fields):
    redis = _FakeRedis()
    video = tmp_path / "final.mp4"
    video.write_bytes(b"existing-final")
    await redis.hset(job_key("job"), mapping={
        "status": "running", "final_video_path": str(video),
        "final_video_path:th": str(video), "target_channels": '["target"]',
        "publish_state": "pending", "publish_state:th": "pending",
        "retry_count": "7", **fields,
    })
    worker = _worker(redis)
    worker._find_unready_earlier_series_episode = AsyncMock(return_value=(None, None))
    return redis, worker


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
@pytest.mark.parametrize("final_state", [None, "pending", "running", "retry_scheduled", "failed"])
async def test_prequeued_publish_defers_unfinished_final_without_spending_budget(tmp_path, language, final_state):
    field = "final_concat_state" if language == "vi" else "final_concat_state:th"
    fields = {"final_concat_state:th" if language == "vi" else "final_concat_state": "done"}
    if final_state is not None:
        fields[field] = final_state
    redis, worker = await _setup(tmp_path, **fields)
    worker.worker_id = "test-publish"
    worker._inflight_ttl = 60
    worker._claim_backoff = 0
    worker._inflight = AsyncMock()
    worker._inflight.claim.return_value = True
    worker._metrics = AsyncMock()
    worker.execute_stage = AsyncMock(return_value=PublishOutput("job", [], language))
    item = {"job_id": "job", "item_id": "job", "language": language}

    await worker._process_item(item)

    worker.execute_stage.assert_not_awaited()
    state = await worker._blackboard.get_job_fields("job")
    publish_field = "publish_state" if language == "vi" else "publish_state:th"
    other_field = "publish_state:th" if language == "vi" else "publish_state"
    assert state[publish_field] == "retry_scheduled"
    assert state[other_field] == "pending"
    assert state["retry_count"] == "7"
    assert "waiting_for_dependency" not in state
    assert state["error_code"] == "StageNotReadyError"
    assert not worker._service.calls
    assert not redis._lists
    worker._inflight.release.assert_awaited_with("publish", "job")


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
async def test_done_lane_is_ready_while_other_final_retries(tmp_path, language):
    fields = {"final_concat_state": "done" if language == "vi" else "retry_scheduled",
              "final_concat_state:th": "done" if language == "th" else "retry_scheduled"}
    _, worker = await _setup(tmp_path, **fields)
    stage_input = await worker.load_input({"job_id": "job", "language": language})
    await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
@pytest.mark.parametrize("language", [None, "", "  ", " VI "])
async def test_default_language_uses_base_final_state_only(tmp_path, language):
    _, worker = await _setup(tmp_path, **{"final_concat_state:vi": "done", "final_concat_state:th": "done"})
    stage_input = await worker.load_input({"job_id": "job", "language": language})
    assert stage_input.language == "vi"
    with pytest.raises(StageNotReadyError, match="final_concat_state must be done"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_final_wait_defer_does_not_overwrite_concurrent_publish_completion(tmp_path):
    _, worker = await _setup(tmp_path, final_concat_state="pending")
    item = {"job_id": "job", "item_id": "job", "language": "vi"}
    stage_input = await worker.load_input(item)
    with pytest.raises(StageNotReadyError) as raised:
        await worker.validate_preconditions(stage_input)
    await worker._blackboard.set_job_fields("job", {"publish_state": "done", "error_code": "preserve"})
    await worker.handle_controlled_error(item, raised.value)
    fields = await worker._blackboard.get_job_fields("job")
    assert fields["publish_state"] == "done"
    assert fields["error_code"] == "preserve"
    assert fields["retry_count"] == "7"
    assert "waiting_for_dependency" not in fields
