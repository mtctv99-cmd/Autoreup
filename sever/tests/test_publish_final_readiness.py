"""Queued publish must not consume an unfinished language's final artifact."""
from unittest.mock import AsyncMock

import pytest

from sever.core.inflight import InflightService
from sever.core.keys import job_key, lang_field
from sever.core.stage_readiness import StageNotReadyError
from sever.tests.test_blackboard import _FakeRedis
from sever.tests.test_publish_worker import _worker
from sever.workers.final_concat_worker import FinalConcatOutput, FinalConcatWorker
from sever.workers.publish_worker import PublishOutput


@pytest.mark.asyncio
async def test_done_final_with_corrupt_media_does_not_publish(tmp_path):
    _, worker = await _setup(tmp_path, final_concat_state="done")
    from sever.core.ffmpeg import FFmpegRunner
    worker._ffmpeg = FFmpegRunner()
    item = {"job_id": "job", "item_id": "job:vi", "language": "vi"}
    with pytest.raises(StageNotReadyError, match="invalid final media"):
        await worker.validate_preconditions(await worker.load_input(item))


async def _setup(tmp_path, **fields):
    redis = _FakeRedis()
    vi_video = tmp_path / "final_vi.mp4"
    th_video = tmp_path / "final_th.mp4"
    vi_video.write_bytes(b"vi-final")
    th_video.write_bytes(b"th-final")
    await redis.hset(job_key("job"), mapping={
        "status": "running", "final_video_path": str(vi_video),
        "final_video_path:th": str(th_video), "target_channels": '["target"]',
        "target_languages": '["vi", "th"]',
        "publish_state": "pending", "publish_state:th": "pending",
        "retry_count": "7", **fields,
    })
    worker = _worker(redis)
    worker.worker_id = "test-publish"
    worker._inflight_ttl = 60
    worker._claim_backoff = 0
    worker._inflight = AsyncMock(wraps=InflightService(worker._blackboard))
    worker._metrics = AsyncMock()
    worker._queue_consumer = AsyncMock()
    worker._find_unready_earlier_series_episode = AsyncMock(return_value=(None, None))
    return redis, worker


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "item_id"), [("vi", "job"), ("vi", "job:vi"), ("th", "job:th")])
@pytest.mark.parametrize("final_state", [None, "pending", "running", "retry_scheduled", "failed"])
@pytest.mark.parametrize("artifact", ["present", "missing_path", "missing_file"])
async def test_prequeued_publish_defers_unfinished_final_without_spending_budget(
    tmp_path, language, item_id, final_state, artifact,
):
    field = lang_field("final_concat_state", language)
    other_language = "th" if language == "vi" else "vi"
    fields = {lang_field("final_concat_state", other_language): "done"}
    if final_state is not None:
        fields[field] = final_state
    redis, worker = await _setup(tmp_path, **fields)
    video_field = lang_field("final_video_path", language)
    if artifact == "missing_path":
        await redis.hdel(job_key("job"), video_field)
    elif artifact == "missing_file":
        await redis.hset(job_key("job"), video_field, str(tmp_path / "unfinished.mp4"))
    worker.execute_stage = AsyncMock(return_value=PublishOutput("job", [], language))
    item = {"job_id": "job", "item_id": item_id, "language": language}

    await worker._process_item(item)

    worker.execute_stage.assert_not_awaited()
    state = await worker._blackboard.get_job_fields("job")
    assert state[lang_field("publish_state", language)] == "retry_scheduled"
    assert state[lang_field("publish_state", other_language)] == "pending"
    assert state["status"] == "running"
    assert state.get(field) == final_state
    assert state["retry_count"] == "7"
    assert "waiting_for_dependency" not in state
    assert state["error_code"] == "StageNotReadyError"
    assert not worker._service.calls
    assert not redis._lists
    worker._queue_consumer.enqueue.assert_not_awaited()
    worker._inflight.release.assert_awaited_once_with("publish", f"job:{language}")


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
@pytest.mark.parametrize("status", ["running", "uploading"])
async def test_done_lane_publishes_its_own_artifact_while_other_final_retries(tmp_path, monkeypatch, language, status):
    other_language = "th" if language == "vi" else "vi"
    fields = {"status": status, lang_field("final_concat_state", language): "done",
              lang_field("final_concat_state", other_language): "retry_scheduled"}
    redis, worker = await _setup(tmp_path, **fields)
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(return_value={
        "platform": "youtube", "language": language,
    }))

    await worker._process_item({"job_id": "job", "item_id": f"job:{language}", "language": language})

    assert len(worker._service.calls) == 1
    assert worker._service.calls[0]["video_path"] == str(tmp_path / f"final_{language}.mp4")
    assert worker._service.calls[0]["language"] == language
    state = await worker._blackboard.get_job_fields("job")
    assert state[lang_field("publish_state", language)] == "done"
    assert state[lang_field("publish_state", other_language)] == "pending"
    assert state["status"] == status
    assert state["retry_count"] == "7"
    assert not redis._lists
    worker._queue_consumer.enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", [None, "", "  ", " VI "])
async def test_default_language_uses_base_final_state_only(tmp_path, language):
    _, worker = await _setup(tmp_path, **{"final_concat_state:vi": "done", "final_concat_state:th": "done"})
    stage_input = await worker.load_input({"job_id": "job", "language": language})
    assert stage_input.language == "vi"
    with pytest.raises(StageNotReadyError, match="final_concat_state must be done"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_legacy_bare_publish_item_cannot_bypass_live_language_lease(tmp_path):
    redis, worker = await _setup(tmp_path, **{"final_concat_state:th": "done"})
    assert await worker._blackboard.create_inflight("publish", "job:th", "other", 60, {"lease_token": "owner"})
    await worker._process_item({"job_id": "job", "item_id": "job", "language": "th"})
    assert (await worker._blackboard.get_job_fields("job"))["publish_state:th"] == "pending"
    assert await redis.exists("inflight:publish:job:th")
    assert not worker._service.calls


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


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
async def test_deferred_lane_publishes_after_final_emits_without_blocking_ready_sibling(tmp_path, monkeypatch, language):
    other_language = "th" if language == "vi" else "vi"
    redis, worker = await _setup(tmp_path, **{
        lang_field("final_concat_state", language): "running",
        lang_field("final_concat_state", other_language): "done",
    })
    await redis.hdel(job_key("job"), lang_field("final_video_path", language))
    target = AsyncMock(return_value={"platform": "youtube", "language": other_language})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", target)
    early_item = {"job_id": "job", "item_id": "job" if language == "vi" else "job:th", "language": language}

    await worker._process_item(early_item)
    assert not worker._service.calls
    state = await worker._blackboard.get_job_fields("job")
    assert state["status"] == "running"
    assert state[lang_field("publish_state", language)] == "retry_scheduled"
    worker._queue_consumer.enqueue.assert_not_awaited()

    await worker._process_item({"job_id": "job", "item_id": f"job:{other_language}", "language": other_language})
    assert len(worker._service.calls) == 1
    assert worker._service.calls[0]["video_path"] == str(tmp_path / f"final_{other_language}.mp4")
    state = await worker._blackboard.get_job_fields("job")
    assert state[lang_field("publish_state", other_language)] == "done"
    assert state["status"] == "running"
    worker._queue_consumer.enqueue.assert_not_awaited()

    final_path = str(tmp_path / f"final_{language}.mp4")
    await worker._blackboard.set_job_fields("job", {
        lang_field("final_video_path", language): final_path,
        lang_field("final_concat_state", language): "done",
    })
    final_worker = FinalConcatWorker.__new__(FinalConcatWorker)
    final_worker._queue_consumer = worker._queue_consumer
    await final_worker.emit_next(FinalConcatOutput("job", final_path, language=language))
    emitted_item = worker._queue_consumer.enqueue.call_args.args[1]
    assert emitted_item == {"job_id": "job", "item_id": f"job:{language}", "language": language}
    target.return_value = {"platform": "youtube", "language": language}

    await worker._process_item(emitted_item)

    assert len(worker._service.calls) == 2
    assert worker._service.calls[1]["video_path"] == final_path
    assert worker._service.calls[1]["language"] == language
    state = await worker._blackboard.get_job_fields("job")
    assert state["publish_state"] == state["publish_state:th"] == "done"
    assert state["status"] == "ready_for_upload"
    assert state["retry_count"] == "7"
    assert not state.get("error_code")
    assert not redis._lists
    worker._queue_consumer.enqueue.assert_awaited_once_with("queue:publish", emitted_item)
    worker._inflight.release.assert_awaited_with("publish", f"job:{language}")


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
@pytest.mark.parametrize("artifact", ["missing_path", "missing_file"])
async def test_done_final_with_broken_own_artifact_defers_for_recovery(tmp_path, language, artifact):
    redis, worker = await _setup(tmp_path, final_concat_state="done", **{"final_concat_state:th": "done"})
    video_field = lang_field("final_video_path", language)
    if artifact == "missing_path":
        await redis.hdel(job_key("job"), video_field)
    else:
        await redis.hset(job_key("job"), video_field, str(tmp_path / "missing.mp4"))

    await worker._process_item({"job_id": "job", "item_id": f"job:{language}", "language": language})

    state = await worker._blackboard.get_job_fields("job")
    other_language = "th" if language == "vi" else "vi"
    # DONE final with a broken artifact must defer (no retry spend, job not
    # terminal) so recovery can roll back to final_concat and recreate it.
    assert state[lang_field("publish_state", language)] == "retry_scheduled"
    assert state[lang_field("publish_state", other_language)] == "pending"
    assert state["status"] == "running"
    assert state["retry_count"] == "7"
    assert state["error_code"] == "StageNotReadyError"
    assert not worker._service.calls
    assert not redis._lists
    worker._queue_consumer.enqueue.assert_not_awaited()
    worker._inflight.release.assert_awaited_once_with("publish", f"job:{language}")


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
@pytest.mark.parametrize("problem", ["empty_channels", "unknown_target"])
async def test_ready_publish_keeps_configuration_errors_permanent(tmp_path, monkeypatch, language, problem):
    fields = {"target_channels": "[]"} if problem == "empty_channels" else {}
    redis, worker = await _setup(tmp_path, final_concat_state="done", **{"final_concat_state:th": "done", **fields})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(return_value=None))

    await worker._process_item({"job_id": "job", "item_id": f"job:{language}", "language": language})

    state = await worker._blackboard.get_job_fields("job")
    assert state[lang_field("publish_state", language)] == "failed"
    assert state["status"] == "failed"
    assert state["retry_count"] == "7"
    assert state["error_code"] == "ValueError"
    marker = "no target_channels configured" if problem == "empty_channels" else "Upload target not found"
    assert marker in state["error_message"]
    assert not worker._service.calls
    assert not redis._lists
    worker._queue_consumer.enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "th"])
@pytest.mark.parametrize("initial_artifact", ["missing", "stale"])
async def test_final_completion_between_load_and_validation_refreshes_own_artifact(tmp_path, language, initial_artifact):
    redis, worker = await _setup(tmp_path, **{lang_field("final_concat_state", language): "running"})
    video_field = lang_field("final_video_path", language)
    if initial_artifact == "missing":
        await redis.hdel(job_key("job"), video_field)
    stage_input = await worker.load_input({"job_id": "job", "language": language})
    completed_video = tmp_path / f"completed_{language}.mp4"
    completed_video.write_bytes(b"completed-final")
    await worker._blackboard.set_job_fields("job", {
        video_field: str(completed_video),
        lang_field("final_concat_state", language): "done",
    })

    await worker.validate_preconditions(stage_input)

    assert stage_input.video_path == str(completed_video)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "completed"])
async def test_publish_still_skips_terminal_jobs_with_ready_finals(tmp_path, status):
    redis, worker = await _setup(tmp_path, status=status, final_concat_state="done", **{"final_concat_state:th": "done"})
    worker.load_input = AsyncMock(wraps=worker.load_input)
    worker.execute_stage = AsyncMock()

    await worker._process_item({"job_id": "job", "item_id": "job:vi", "language": "vi"})

    state = await worker._blackboard.get_job_fields("job")
    assert state["status"] == status
    assert state["publish_state"] == state["publish_state:th"] == "pending"
    assert state["retry_count"] == "7"
    worker.load_input.assert_not_awaited()
    worker.execute_stage.assert_not_awaited()
    worker._queue_consumer.enqueue.assert_not_awaited()
    worker._inflight.release.assert_awaited_once_with("publish", "job:vi")
    assert not worker._service.calls
    assert not redis._lists
