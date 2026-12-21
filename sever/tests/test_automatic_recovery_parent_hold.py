"""A parent operator hold must protect cached descendants from recovery."""
from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.recovery.candidate_builder import CandidateBuilder
from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.recovery import recovery_executor as executor
from sever.recovery import series_doctor as doctor
from sever.tests.test_blackboard import _FakeRedis


async def _seed(*, held=True):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("legacy"), mapping={
        "status": "running", "recovery_terminal": "true" if held else "false",
        "recovery_terminal_stage": "audio_chunk", "retry_count": "1008",
        "recovery_terminal_reason": "operator_cached_downstream_review:test",
        "num_chunks": "1", "target_languages": '["vi"]',
    })
    await redis.hset(chunk_key("legacy", 0), mapping={
        "stt_state": "done", "translate_state": "failed",
        "segments": '[{"index":0,"text":"source"}]',
        "translated_segments": '[{"index":0,"translated":"cached"}]',
        "runtime_state": "failed", "queue_state": "none", "retry_count": "43",
    })
    await redis.hset(segment_key("legacy", 0, 0), mapping={
        "tts_state": "failed", "translated": "cached", "audio_path": "preserved.mp3",
        "runtime_state": "failed", "queue_state": "none", "retry_count": "7",
    })
    await redis.sadd("jobs:all", "legacy")
    await redis.sadd("jobs:active", "legacy")
    await redis.set("inflight:tts:other-job:chunk:0:segment:0", "live-owner", ex=300)
    await redis.rpush("queue:tts", '{"item_id":"job:legacy:chunk:0:segment:0","job_id":"legacy","chunk_index":0,"segment_index":0}')
    return redis, bb


def _state(redis):
    return copy.deepcopy((redis._hashes, redis._strings, redis._lists,
                          redis._sets, redis._zsets, redis._expires_at))


def _candidate(scope="segment"):
    chunk = None if scope == "job" else 0
    segment = 0 if scope == "segment" else None
    item = (segment_key("legacy", 0, 0) if segment is not None else
            chunk_key("legacy", 0) if chunk is not None else job_key("legacy"))
    return RecoveryCandidate(
        job_id="legacy", item_id=item, stage="tts" if segment is not None else "translate",
        queue_state=QueueState.NONE, runtime_state=RuntimeState.FAILED,
        retry_count=43, recovery_level=0, last_success_stage="stt",
        chunk_index=chunk, segment_index=segment,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["job", "chunk", "segment"])
async def test_candidate_parent_hold_preserves_all_cached_scope_state(scope):
    redis, bb = await _seed()
    before = _state(redis)
    candidate = _candidate(scope)
    assert await CandidateBuilder(redis, bb, None).build_candidate(
        candidate.item_id, stages=(candidate.stage,),
    ) is None
    assert _state(redis) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["chunk", "segment"])
@pytest.mark.parametrize("failure", ["missing", "read_error"])
async def test_descendant_candidate_missing_or_unreadable_parent_is_not_cleaned(scope, failure):
    redis, bb = await _seed(held=False)
    if failure == "missing":
        await redis.delete(job_key("legacy"))
    else:
        bb.get_job_fields = AsyncMock(side_effect=ConnectionError("test error"))
    before = _state(redis)
    candidate = _candidate(scope)
    assert await CandidateBuilder(redis, bb, None).build_candidate(
        candidate.item_id, stages=(candidate.stage,),
    ) is None
    assert _state(redis) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["job", "chunk", "segment"])
@pytest.mark.parametrize("kind", list(ClassifierDecisionType))
async def test_prebuilt_classifier_decision_stops_on_fresh_parent_hold(scope, kind):
    redis, bb = await _seed()
    before = _state(redis)
    candidate = _candidate(scope)
    decision = ClassifierDecision(kind, candidate.stage, "waiting for dependency target other", "audio_chunk")
    await executor.execute_decision(redis, bb, None, decision, candidate)
    assert _state(redis) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["execute", "promote", "terminal"])
@pytest.mark.parametrize("failure", ["held", "missing", "read_error"])
async def test_direct_stale_executor_entry_is_fenced(entry, failure):
    redis, bb = await _seed(held=failure == "held")
    if failure == "missing":
        await redis.delete(job_key("legacy"))
    elif failure == "read_error":
        bb.get_job_fields = AsyncMock(side_effect=ConnectionError("test error"))
    before = _state(redis)
    candidate = _candidate()
    if entry == "execute":
        await executor._execute_recovery(redis, bb, None, RecoveryAction(candidate, "rollback", "audio_chunk", "old plan"))
    elif entry == "promote":
        await executor._promote_from_dependency(redis, bb, candidate,
            ClassifierDecision(ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY, "publish", "old plan"))
    else:
        await executor._mark_candidate_terminal_failure(redis, bb, candidate, "old plan")
    assert _state(redis) == before


@pytest.mark.asyncio
async def test_unheld_classifier_cleanup_still_runs():
    redis, bb = await _seed(held=False)
    candidate = _candidate()
    await executor.execute_decision(redis, bb, None, ClassifierDecision(
        ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE, "tts", "stale queue"), candidate)
    # Missing-at-snapshot cleanup never deletes a live queue row; it leaves queue_state intact when present.
    assert (await bb.get_segment_fields("legacy", 0, 0))["queue_state"] == "none"
    assert len(redis._lists["queue:tts"]) == 1
    assert (await bb.get_chunk_fields("legacy", 0))["retry_count"] == "43"


@pytest.mark.asyncio
async def test_hold_arriving_after_readiness_blocks_retry_counter_and_enqueue(monkeypatch):
    redis, bb = await _seed(held=False)
    async def readiness(*args, **kwargs):
        await redis.hset(job_key("legacy"), "recovery_terminal", "true")
        return SimpleNamespace(ready=True)
    monkeypatch.setattr(executor, "check_stage_readiness", readiness)
    before = copy.deepcopy(redis._lists)
    await executor._execute_recovery(redis, bb, None, RecoveryAction(_candidate(), "retry_same_stage", "tts", "old plan"))
    assert redis._lists == before
    assert not any(k.startswith("retry:") for k in redis._strings)
    assert (await bb.get_chunk_fields("legacy", 0))["retry_count"] == "43"
    assert (await bb.get_segment_fields("legacy", 0, 0))["tts_state"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [doctor.SeriesDoctorDecision.RESUME,
    doctor.SeriesDoctorDecision.CLEAN_RESTART, doctor.SeriesDoctorDecision.UNBLOCK_PRUNE,
    doctor.SeriesDoctorDecision.MAX_HEALS_EXCEEDED])
@pytest.mark.parametrize("failure", ["held", "read_error", "waiting_held"])
async def test_series_doctor_cannot_bypass_held_blocker_or_waiter(decision, failure, tmp_path):
    redis, bb = await _seed(held=failure == "held")
    artifact = tmp_path / "cached.mp4"
    artifact.write_bytes(b"preserved cached artifact")
    if failure == "read_error":
        bb.get_job_fields = AsyncMock(side_effect=ConnectionError("test error"))
    waiting = "waiting" if failure == "waiting_held" else None
    if waiting:
        await redis.hset(job_key(waiting), mapping={"status": "running", "recovery_terminal": "true"})
    before = _state(redis)
    diagnosis = doctor.SeriesBlockerDiagnosis("legacy", "series", 1, waiting, decision,
        "download", "old diagnosis", video_path=str(artifact), source_url="test-source")
    assert await doctor.heal_series_blocker(bb, redis, diagnosis) is False
    assert _state(redis) == before
    assert artifact.read_bytes() == b"preserved cached artifact"


def _cascade(target="upstream", status="failed"):
    return f"dependency target {target} reached terminal-failure ({status}) - cascading terminal dependency"


async def _publish_wait(redis, reason, stage="publish"):
    await redis.hset(job_key("legacy"), mapping={
        "recovery_terminal_stage": stage, "recovery_terminal_reason": reason,
        stage.replace("publish", "publish_state", 1): "retry_scheduled",
        "waiting_for_dependency": "true", "waiting_for_job_id": "upstream",
        "waiting_for_reason": "series_order", "runtime_state": "failed",
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["operator_cached_downstream_review:test", "operator_hold",
    "", "unknown", _cascade("different-target"), _cascade(status="running")])
@pytest.mark.parametrize("entry", ["builder", "dispatch", "direct_promote"])
async def test_publish_dependency_wait_does_not_bypass_operator_or_unknown_marker(reason, entry):
    redis, bb = await _seed()
    await _publish_wait(redis, reason)
    before = _state(redis)
    candidate = _candidate("job")
    candidate.stage = "publish"
    decision = ClassifierDecision(ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY, "publish", "dependency resolved")
    if entry == "builder":
        assert await CandidateBuilder(redis, bb, None).build_candidate(job_key("legacy"), stages=("publish",)) is None
    elif entry == "dispatch":
        await executor.execute_decision(redis, bb, None, decision, candidate)
    else:
        await executor._promote_from_dependency(redis, bb, candidate, decision)
    assert _state(redis) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["chunk", "segment"])
async def test_known_parent_publish_cascade_never_allows_descendant_recovery(scope):
    redis, bb = await _seed()
    await _publish_wait(redis, _cascade())
    before = _state(redis)
    candidate = _candidate(scope)
    assert await CandidateBuilder(redis, bb, None).build_candidate(candidate.item_id, stages=(candidate.stage,)) is None
    await executor.execute_decision(redis, bb, None, ClassifierDecision(
        ClassifierDecisionType.REQUEUE_SAME_STAGE, candidate.stage, "retry"), candidate)
    assert _state(redis) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "upload_failed"])
@pytest.mark.parametrize("entry", ["dispatch", "direct_promote"])
async def test_exact_known_automatic_publish_cascade_still_promotes(status, entry, monkeypatch):
    redis, bb = await _seed()
    await _publish_wait(redis, _cascade(status=status))
    candidate = _candidate("job")
    candidate.stage = "publish"
    bb.get_stage_state = AsyncMock(return_value=StageState.RETRY_SCHEDULED)
    bb.enqueue_stage_item = AsyncMock()
    monkeypatch.setattr(executor, "_build_queue_payload", AsyncMock(return_value={"job_id": "legacy", "item_id": "legacy"}))
    decision = ClassifierDecision(ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY, "publish", "dependency resolved")
    if entry == "dispatch":
        await executor.execute_decision(redis, bb, None, decision, candidate)
    else:
        await executor._promote_from_dependency(redis, bb, candidate, decision)
    bb.enqueue_stage_item.assert_awaited_once_with("publish", {"job_id": "legacy", "item_id": "legacy"})
    assert "waiting_for_dependency" not in await bb.get_job_fields("legacy")
    assert (await bb.get_chunk_fields("legacy", 0))["retry_count"] == "43"


@pytest.mark.asyncio
async def test_operator_hold_replacing_cascade_during_payload_build_stops_promotion(monkeypatch):
    redis, bb = await _seed()
    await _publish_wait(redis, _cascade())
    candidate = _candidate("job")
    candidate.stage = "publish"
    bb.get_stage_state = AsyncMock(return_value=StageState.RETRY_SCHEDULED)
    bb.enqueue_stage_item = AsyncMock()
    async def payload(*args):
        await redis.hset(job_key("legacy"), "recovery_terminal_reason", "operator_hold")
        return {"job_id": "legacy", "item_id": "legacy"}
    monkeypatch.setattr(executor, "_build_queue_payload", payload)
    await executor._promote_from_dependency(redis, bb, candidate,
        ClassifierDecision(ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY, "publish", "old decision"))
    bb.enqueue_stage_item.assert_not_awaited()
    assert (await bb.get_job_fields("legacy"))["waiting_for_dependency"] == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [kind for kind in ClassifierDecisionType if kind not in {
    ClassifierDecisionType.SKIP, ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY,
}])
async def test_known_publish_cascade_does_not_authorize_other_classifier_mutations(kind):
    redis, bb = await _seed()
    await _publish_wait(redis, _cascade())
    before = _state(redis)
    candidate = _candidate("job")
    candidate.stage = "publish"
    await executor.execute_decision(redis, bb, None,
        ClassifierDecision(kind, "publish", "not a dependency promotion", "download"), candidate)
    assert _state(redis) == before


@pytest.mark.asyncio
async def test_known_publish_cascade_does_not_authorize_direct_generic_recovery():
    redis, bb = await _seed()
    await _publish_wait(redis, _cascade())
    before = _state(redis)
    candidate = _candidate("job")
    candidate.stage = "publish"
    await executor._execute_recovery(redis, bb, None,
        RecoveryAction(candidate, "rollback", "download", "not a dependency promotion"))
    assert _state(redis) == before
