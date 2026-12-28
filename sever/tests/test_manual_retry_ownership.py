import json
from unittest.mock import AsyncMock

import pytest

from sever.api.services.actions import enqueue_manual_retry
from sever.core.blackboard import BlackboardClient
from sever.core.keys import chunk_key, pipeline_active_jobs_key
from sever.core.stage_readiness import ResumeTarget
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["TranslationProviderReview", "TranslationProviderWait"])
async def test_manual_provider_retry_preserves_cache_and_waits_for_slot(monkeypatch, code):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields("j", {"status": "running", "translate_state": "failed", "num_chunks": "1",
                                  "error_code": code, "pipeline_slot_released": "true", "retry_count": "3",
                                  "translation_wait_started_at": "1000", "translation_provider_probes": "4"})
    partial = {"stt_state": "done", "segments": '[{"text":"你好"}]', "translation_partial:vi": "kept"}
    await redis.hset(chunk_key("j", 0), mapping=partial)
    monkeypatch.setattr("sever.config.static.get_max_active_pipeline_jobs", lambda: 1)
    await redis.sadd(pipeline_active_jobs_key(), "other")
    result = await enqueue_manual_retry(redis, job_id="j", stage="translate")
    assert result["status"] == "busy"
    assert (await bb.get_job_fields("j"))["error_code"] == code
    assert not await redis.llen("queue:translate")
    assert not await redis.llen("queue:download")

    await redis.srem(pipeline_active_jobs_key(), "other")
    result = await enqueue_manual_retry(redis, job_id="j", stage="translate")
    assert result == {"status": "queued", "job_id": "j", "stage": "translate"}
    assert await redis.smembers(pipeline_active_jobs_key()) == {b"j"}
    assert await bb.get_chunk_fields("j", 0) == partial
    fields = await bb.get_job_fields("j")
    assert fields["translate_state"] == "retry_scheduled"
    assert fields["retry_count"] == "3"
    assert not fields.get("error_code")
    assert not fields.get("translation_wait_started_at")
    assert [json.loads(raw)["item_id"] for raw in await redis.lrange("queue:translate", 0, -1)] == ["j:translate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["final_concat", "publish"])
async def test_manual_language_retry_late_owner_preserves_terminal_metadata(monkeypatch, stage):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    fields = {"status": "failed", f"{stage}_state:km": "running",
              "recovery_terminal": "true", "error_code": "owner-error"}
    await bb.set_job_fields("j", fields)
    await redis.set("series:doctor:attempts:j", "4")
    monkeypatch.setattr("sever.api.services.actions.choose_artifact_resume_target",
                        AsyncMock(return_value=ResumeTarget(stage, "job", "requested")))
    original = BlackboardClient.schedule_stage_recovery

    async def late_claim(self, *args, **kwargs):
        await bb.create_inflight(stage, "j:km", "owner", 60, {})
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(BlackboardClient, "schedule_stage_recovery", late_claim)
    result = await enqueue_manual_retry(redis, job_id="j", stage=stage, item_id="j:km")
    assert result["status"] == "busy"
    assert await bb.get_job_fields("j") == fields
    assert await redis.exists("series:doctor:attempts:j")
    assert await redis.lrange(f"queue:{stage}", 0, -1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,item", [("final_concat:km", "j"), ("publish", "j:km"),
                                       ("final_concat", "j"), (None, "j")])
async def test_manual_retry_canonical_language_queue_and_atomic_reactivation(monkeypatch, stage, item):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    language = "vi" if stage == "final_concat" else "km"
    base = "publish" if stage == "publish" else "final_concat"
    field = f"{base}_state" + (f":{language}" if language != "vi" else "")
    await bb.set_job_fields("j", {"status": "failed", field: "failed",
                                  "recovery_terminal": "true",
                                  "recovery_terminal_stage": "final_concat:km"})
    await redis.set("series:doctor:attempts:j", "4")
    await redis.set("series:doctor:cooldown:j", "1")
    monkeypatch.setattr("sever.api.services.actions.choose_artifact_resume_target",
                        AsyncMock(return_value=ResumeTarget(base, "job", "requested")))
    result = await enqueue_manual_retry(redis, job_id="j", stage=stage, item_id=item)
    assert result["status"] == "queued"
    queued = [json.loads(raw) for raw in await redis.lrange(f"queue:{base}", 0, -1)]
    assert queued == [{"job_id": "j", "item_id": f"j:{language}", "language": language}]
    fields = await bb.get_job_fields("j")
    assert fields[field] == "retry_scheduled"
    assert fields["status"] == "running"
    assert "recovery_terminal" not in fields
    assert not await redis.exists("series:doctor:attempts:j")
    assert not await redis.exists("series:doctor:cooldown:j")


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["legacy_vi", "state_conflict", "status_conflict"])
async def test_manual_retry_guard_rejects_concurrent_changes(monkeypatch, claim):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields("j", {"status": "failed", "final_concat_state": "failed",
                                  "recovery_terminal": "true"})
    monkeypatch.setattr("sever.api.services.actions.choose_artifact_resume_target",
                        AsyncMock(return_value=ResumeTarget("final_concat", "job", "requested")))
    original = BlackboardClient.schedule_stage_recovery

    async def concurrent_change(self, *args, **kwargs):
        if claim == "legacy_vi":
            await bb.create_inflight("final_concat", "j", "legacy-owner", 60, {})
        elif claim == "state_conflict":
            await bb.set_job_fields("j", {"final_concat_state": "done"})
        else:
            await redis.hset("job:j", mapping={"status": "cancelled"})
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(BlackboardClient, "schedule_stage_recovery", concurrent_change)
    result = await enqueue_manual_retry(redis, job_id="j", stage="final_concat")
    assert result["status"] == "busy"
    assert (await bb.get_job_fields("j"))["recovery_terminal"] == "true"
    assert await redis.lrange("queue:final_concat", 0, -1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("language,km_final,km_translated,expected", [
    ("km", False, True, "final_concat"),
    ("km", True, True, "publish"),
    ("km", False, False, "audio_chunk"),
    ("vi", False, False, "publish"),
])
async def test_manual_retry_selects_only_requested_language_artifacts(
    tmp_path, language, km_final, km_translated, expected,
):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    source = tmp_path / "source.mp4"
    final = tmp_path / "final.mp4"
    source.write_bytes(b"source")
    final.write_bytes(b"final")
    fields = {"status": "running", "video_path": str(source),
              "final_video_path": str(final), "translate_state": "done",
              "final_concat_state:km": "done" if km_final else "failed",
              "final_concat_state": "done"}
    if km_final:
        fields["final_video_path:km"] = str(final)
    if km_translated:
        fields["translate_state:km"] = "done"
    await bb.set_job_fields("j", fields)
    result = await enqueue_manual_retry(redis, job_id="j", stage="final_concat", item_id=f"j:{language}")
    assert result["status"] == "queued"
    queued = [json.loads(raw) for raw in await redis.lrange(f"queue:{expected}", 0, -1)]
    assert len(queued) == 1
    if expected in {"final_concat", "publish"}:
        assert queued[0]["language"] == language
        assert queued[0]["item_id"] == f"j:{language}"
    if expected != "publish":
        assert await redis.lrange("queue:publish", 0, -1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["final_concat", "publish"])
@pytest.mark.parametrize("language", ["vi", "km"])
@pytest.mark.parametrize("state,active,expected", [
    ("failed", True, "busy"), ("retry_scheduled", True, "busy"),
    ("failed", False, "final_concat"), ("done", False, "publish"),
])
async def test_manual_existing_final_requires_exact_lane_done(
    tmp_path, stage, language, state, active, expected,
):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    final = tmp_path / "final.mp4"
    final.write_bytes(b"final")
    suffix = "" if language == "vi" else f":{language}"
    fields = {"status": "failed", "recovery_terminal": "true",
              "final_concat_state": "done", "publish_state": "failed",
              f"final_video_path{suffix}": str(final),
              f"final_concat_state{suffix}": state}
    await bb.set_job_fields("j", fields)
    if active:
        await bb.create_inflight("final_concat", f"j:{language}", "owner", 60, {})
    result = await enqueue_manual_retry(redis, job_id="j", stage=stage, item_id=f"j:{language}")
    if expected == "busy":
        assert result["status"] == "busy"
        assert await bb.get_job_fields("j") == fields
        assert await redis.lrange("queue:final_concat", 0, -1) == []
        assert await redis.lrange("queue:publish", 0, -1) == []
    else:
        assert result["status"] == "queued"
        queued = [json.loads(raw) for raw in await redis.lrange(f"queue:{expected}", 0, -1)]
        assert queued == [{"job_id": "j", "item_id": f"j:{language}", "language": language}]
        other = "publish" if expected == "final_concat" else "final_concat"
        assert await redis.lrange(f"queue:{other}", 0, -1) == []


@pytest.mark.asyncio
async def test_chooser_requires_final_done_even_when_a_file_exists(tmp_path):
    from sever.core.stage_readiness import choose_artifact_resume_target
    redis = _FakeRedis()
    final = tmp_path / "final.mp4"
    final.write_bytes(b"final")
    await BlackboardClient(redis).set_job_fields("j", {"final_concat_state": "failed", "final_video_path": str(final)})
    target = await choose_artifact_resume_target(redis, job_id="j", current_stage="final_concat")
    # A final file alone no longer authorizes publish; final ownership must be DONE.
    assert target.stage == "final_concat"
