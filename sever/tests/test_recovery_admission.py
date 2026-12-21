"""Fake-Redis regressions for atomic recovery admission and ownership."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import (
    active_jobs_key,
    chunk_key,
    inflight_key,
    job_key,
    pipeline_active_jobs_key,
    queue_key,
)
from sever.core.revisions import ObsoleteRevision, revision_context
from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType
from sever.recovery.models import (
    QueueState,
    RecoveryAction,
    RecoveryCandidate,
    RuntimeState,
)
from sever.tests.test_blackboard import _FakeRedis


_JOB_ID = "admission-job"


def _candidate(
    stage: str = "translate",
    *,
    item_id: str | None = None,
    chunk_index: int | None = None,
    segment_index: int | None = None,
    language: str = "vi",
    error_code: str | None = None,
) -> RecoveryCandidate:
    return RecoveryCandidate(
        job_id=_JOB_ID,
        item_id=item_id or _JOB_ID,
        stage=stage,
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=chunk_index,
        segment_index=segment_index,
        error_code=error_code,
        language=language,
    )


def _ready(monkeypatch) -> None:
    monkeypatch.setattr(
        "sever.recovery.recovery_executor.check_stage_readiness",
        AsyncMock(return_value=type("Ready", (), {"ready": True})()),
    )


async def _seed_parent(redis: _FakeRedis, *, status: str = "running", **fields: str) -> None:
    await redis.hset(job_key(_JOB_ID), mapping={"status": status, **fields})


@pytest.mark.asyncio
async def test_late_claim_blocks_parking_without_wildcard_keys(monkeypatch):
    fakeredis = pytest.importorskip("fakeredis.aioredis")
    async with fakeredis.FakeRedis() as redis:
        bb = BlackboardClient(redis)
        await _seed_parent(redis, translate_state="failed")
        await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)
        scan = redis.scan_iter

        async def claim_at_scan_boundary(*args, **kwargs):
            async for key in scan(*args, **kwargs):
                yield key
            if not await bb.get_inflight("translate", f"{_JOB_ID}:translate"):
                assert await bb.create_inflight("translate", f"{_JOB_ID}:translate", "owner", 60,
                                                {"job_id": _JOB_ID, "lease_token": "owner"})

        monkeypatch.setattr(redis, "scan_iter", claim_at_scan_boundary)
        assert not await bb.park_pipeline_slot(_JOB_ID, {"translate_state": "failed"})
        assert await bb.get_inflight("translate", f"{_JOB_ID}:translate")
        assert await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
        assert not (await bb.get_job_fields(_JOB_ID)).get("pipeline_slot_released")


@pytest.mark.asyncio
async def test_parked_job_worker_cannot_claim_before_recovery_restores_slot():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, pipeline_slot_released="true")
    assert not await bb.create_inflight("translate", _JOB_ID, "worker", 60, {"job_id": _JOB_ID, "lease_token": "claim"})
    assert not await redis.exists(inflight_key("translate", _JOB_ID))


@pytest.mark.asyncio
async def test_obsolete_provider_decision_does_not_admit_new_revision():
    from sever.recovery.classifier import classify
    from sever.recovery.recovery_executor import execute_decision
    from sever.recovery.snapshot import RecoverySnapshotBuilder

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="retry_scheduled", error_code="TranslationProviderWait",
                       translation_retry_at=str(time.time() - 1), num_chunks="1")
    await redis.hset(chunk_key(_JOB_ID, 0), mapping={"stt_state": "done", "segments": '[]'})
    candidate = _candidate(error_code="TranslationProviderWait")
    snapshot = await RecoverySnapshotBuilder(redis, bb).build_for_candidate(candidate)
    decision = classify(snapshot.to_classifier_input())
    await bb.set_job_fields(_JOB_ID, {"revision:translate": "1"})
    await execute_decision(redis, bb, None, decision, candidate)
    assert not await redis.llen("queue:translate")
    assert (await bb.get_job_fields(_JOB_ID))["error_code"] == "TranslationProviderWait"


@pytest.mark.asyncio
@pytest.mark.parametrize(("due", "owned", "expected_queue"), [(True, False, 1), (True, True, 0), (False, False, 0)])
async def test_due_provider_probe_survives_blackboard_scan_timeout(monkeypatch, due, owned, expected_queue):
    from sever.recovery.recovery_worker import RecoveryWorker

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    worker = RecoveryWorker(redis, bb, None, scan_interval=0)
    monkeypatch.setattr(redis, "ping", AsyncMock(return_value=True), raising=False)
    worker._running = True
    await _seed_parent(redis, translate_state="retry_scheduled", error_code="TranslationProviderWait",
                       translation_retry_at=str(time.time() + (-1 if due else 3600)), translation_provider_probes="4",
                       retry_count="3", num_chunks="1")
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.hset(chunk_key(_JOB_ID, 0), mapping={"stt_state": "done", "segments": '[]'})
    if owned:
        assert await bb.create_inflight("translate", f"{_JOB_ID}:translate", "owner", 60,
                                        {"job_id": _JOB_ID, "lease_token": "owner"})

    async def timed_out_scan():
        worker._running = False
        raise TimeoutError

    monkeypatch.setattr(worker, "scan_blackboard", timed_out_scan)
    await worker.run()

    assert await redis.llen(queue_key("translate")) == expected_queue
    state = await bb.get_job_fields(_JOB_ID)
    assert state["error_code"] == ("TranslationProviderProbeQueued" if expected_queue else "TranslationProviderWait")
    assert state["translation_provider_probes"] == "4"
    assert state["retry_count"] == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", [None, "chunk", "lease", "late_lease", "operator_hold", "published", "manifest", "capacity"])
async def test_recovery_replays_missing_audio_in_new_directory_without_touching_cache(tmp_path, monkeypatch, blocker):
    from sever.recovery.recovery_worker import RecoveryWorker

    fakeredis = pytest.importorskip("fakeredis.aioredis")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"original input")
    cache = tmp_path / "stt" / "chunk_0_segments.jsonl"
    cache.parent.mkdir()
    cache.write_bytes(b"legacy cache must survive")
    monkeypatch.setattr("sever.config.static.get_max_active_pipeline_jobs", lambda: 1)
    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        worker = RecoveryWorker(redis, bb, None, scan_interval=0)
        worker._running = True
        parent = dict(status="running", download_state="done", watermark_state="done", audio_chunk_state="failed",
                      recovery_terminal="true", recovery_terminal_stage="audio_chunk", retry_count="2",
                      recovery_terminal_reason="operator_cached_downstream_review:audio_chunk_replay",
                      error_code="CachedAudioReviewRequired", num_chunks="2", video_path=str(source),
                      output_dir=str(tmp_path), translate_state="pending", publish_state="pending")
        if blocker == "operator_hold":
            parent["recovery_terminal_reason"] = "operator_hold"
        if blocker == "published":
            parent["publish_state:km"] = "done"
        await redis.hset(job_key(_JOB_ID), mapping=parent)
        await redis.sadd(active_jobs_key(), _JOB_ID)
        if blocker == "chunk":
            await redis.hset(chunk_key(_JOB_ID, 1), mapping={"stt_state": "done"})
        if blocker == "lease":
            assert await bb.create_inflight("stt", f"{_JOB_ID}:chunk:1", "owner", 60,
                                            {"job_id": _JOB_ID, "lease_token": "owner"})
        if blocker == "capacity":
            await redis.sadd(pipeline_active_jobs_key(), "other")
        if blocker == "manifest":
            monkeypatch.chdir(tmp_path)
            manifest = tmp_path / "data" / "upload_queue" / "channel" / "done" / f"{_JOB_ID}_vi"
            manifest.mkdir(parents=True)
            (manifest / "manifest.json").write_text("{}", encoding="utf-8")
        if blocker == "late_lease":
            scan = redis.scan_iter

            async def scan_with_late_claim(*args, **kwargs):
                async for key in scan(*args, **kwargs):
                    yield key
                if kwargs["match"].startswith("inflight:*:job:"):
                    assert await bb.create_inflight("stt", f"{_JOB_ID}:chunk:1", "owner", 60,
                                                    {"job_id": _JOB_ID, "lease_token": "late"})

            monkeypatch.setattr(redis, "scan_iter", scan_with_late_claim)

        async def timed_out_scan():
            worker._running = False
            raise TimeoutError

        monkeypatch.setattr(worker, "scan_blackboard", timed_out_scan)
        await worker.run()
        state = await bb.get_job_fields(_JOB_ID)
        assert cache.read_bytes() == b"legacy cache must survive"
        assert source.read_bytes() == b"original input"
        if blocker:
            assert await redis.llen(queue_key("audio_chunk")) == 0
            assert state == ({**parent, "pipeline_lease_seq": "1"} if blocker in {"lease", "late_lease"} else parent)
        else:
            rows = await redis.lrange(queue_key("audio_chunk"), 0, -1)
            assert len(rows) == 1 and json.loads(rows[0])["job_id"] == _JOB_ID
            assert json.loads(rows[0])["revision"] == state["revision:audio_chunk"] == "1"
            assert state["audio_chunk_state"] == "pending"
            assert state["retry_count"] == "2"
            assert not state.get("recovery_terminal") and not state.get("num_chunks")
            assert state["video_path"] == str(source)
            assert state["output_dir"] != str(tmp_path)
            assert await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
            assert state.get("updated_at")
            await redis.srem(pipeline_active_jobs_key(), _JOB_ID)
            await redis.hset(job_key(_JOB_ID), mapping={"pipeline_slot_released": "true", "queue_state": "none"})
            await redis.rpush(queue_key("audio_chunk"), json.dumps({
                "job_id": _JOB_ID, "item_id": _JOB_ID, "revision": "1",
            }))
            worker._running = True
            await worker.run()
            assert await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
            assert not (await bb.get_job_fields(_JOB_ID)).get("pipeline_slot_released")
            restored = [json.loads(raw) for raw in await redis.lrange(queue_key("audio_chunk"), 0, -1)]
            assert len(restored) == 1
            assert restored[0]['audio_replay_admission'] != json.loads(rows[0])['audio_replay_admission']
            assert {k: v for k, v in restored[0].items() if k != 'audio_replay_admission'} == {
                k: v for k, v in json.loads(rows[0]).items() if k != 'audio_replay_admission'
            }


@pytest.mark.asyncio
async def test_provider_probe_reclaims_released_slot_without_exceeding_capacity(monkeypatch):
    from sever.recovery.recovery_executor import _execute_recovery

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="retry_scheduled", error_code="TranslationProviderWait",
                       translation_retry_at=str(time.time() - 1), pipeline_slot_released="true")
    await redis.sadd(pipeline_active_jobs_key(), "other")
    monkeypatch.setattr("sever.config.static.get_max_active_pipeline_jobs", lambda: 1)
    _ready(monkeypatch)
    candidate = _candidate(error_code="TranslationProviderWait")
    action = RecoveryAction(candidate, "retry_same_stage", "translate", "provider due")
    await _execute_recovery(redis, bb, None, action)
    assert await redis.llen(queue_key("translate")) == 0
    await redis.srem(pipeline_active_jobs_key(), "other")
    await _execute_recovery(redis, bb, None, action)
    assert await redis.llen(queue_key("translate")) == 1
    assert await redis.smembers(pipeline_active_jobs_key()) == {_JOB_ID.encode()}
    assert not (await bb.get_job_fields(_JOB_ID)).get("pipeline_slot_released")


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
async def test_lost_provider_probe_requeues_without_spending_content_budget(monkeypatch, claimed):
    from sever.recovery.classifier import classify
    from sever.recovery.recovery_executor import execute_decision
    from sever.recovery.snapshot import RecoverySnapshotBuilder
    from sever.tests.test_translate_worker import _worker

    redis = _FakeRedis()
    worker = _worker(redis)
    worker.stage = "translate"
    bb = worker._blackboard
    item_id = f"{_JOB_ID}:translate"
    item = {"job_id": _JOB_ID, "item_id": item_id, "language": "vi"}
    await _seed_parent(redis, translate_state="retry_scheduled", error_code="TranslationProviderProbeQueued",
                       translation_retry_at=str(time.time() - 1), translation_provider_probes="4",
                       retry_count="3", num_chunks="1")
    await redis.hset(chunk_key(_JOB_ID, 0), mapping={"stt_state": "done", "segments": '[]'})
    if claimed:
        assert await worker._mark_stage_running(item)
    candidate = _candidate(item_id=item_id, error_code="TranslationProviderProbeQueued")
    snapshot = RecoverySnapshotBuilder(redis, bb)
    decision = classify((await snapshot.build_for_candidate(candidate)).to_classifier_input())
    await execute_decision(redis, bb, None, decision, candidate)

    assert await redis.llen("queue:translate") == 1
    state = await bb.get_job_fields(_JOB_ID)
    assert state["retry_count"] == "3"
    assert state["translation_provider_probes"] == "4"
    assert not await redis.keys("retry:attempt:*")


@pytest.mark.asyncio
async def test_retry_execution_uses_max_alias_count_and_migrates_canonical_budget(monkeypatch):
    from sever.recovery.recovery_executor import _execute_recovery

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(
        redis,
        translate_state="failed",
        target_languages=json.dumps(["vi", "fr", "ja"]),
    )
    monkeypatch.setattr("sever.config.static.get_recovery_item_retry_attempts", lambda: 9)
    monkeypatch.setattr("sever.config.static.get_retry_attempt_ttl_seconds", lambda: 4321)
    _ready(monkeypatch)

    # Historical language aliases overlap; the largest value wins, never their sum.
    await redis.set("retry:attempt:admission-job:translate", "1")
    await redis.set("retry:attempt:admission-job:ja", "5")
    await redis.set("retry:attempt:admission-job:translate:ja", "4")
    await redis.set("retry:attempt:admission-job:fr", "corrupt")
    # A persistent alias must keep the canonical cooldown persistent after migration.
    await redis.set("retry:hold:admission-job:ja", "1")

    calls = []
    original = bb.schedule_stage_recovery

    async def record_schedule(*args, **kwargs):
        calls.append((args, kwargs.copy()))
        return await original(*args, **kwargs)

    bb.schedule_stage_recovery = record_schedule
    candidate = _candidate("translate", item_id=f"{_JOB_ID}:fr")
    await _execute_recovery(
        redis, bb, None,
        RecoveryAction(candidate, "retry_same_stage", "translate", "retry"),
    )

    canonical = "retry:attempt:admission-job:translate"
    assert redis._strings[canonical] == "6"
    assert redis._expires_at[canonical] - time.monotonic() > 4200
    assert "retry:attempt:admission-job:ja" not in redis._strings
    assert "retry:attempt:admission-job:translate:ja" not in redis._strings
    assert "retry:attempt:admission-job:fr" not in redis._strings
    canonical_hold = "retry:hold:admission-job:translate"
    assert redis._strings[canonical_hold] == "1"
    assert canonical_hold not in redis._expires_at
    assert "retry:hold:admission-job:ja" not in redis._strings

    assert len(calls) == 1
    assert calls[0][1]["payload"] == {
        "job_id": _JOB_ID,
        "item_id": _JOB_ID,
    }
    assert calls[0][1]["automatic_parent"] is True
    assert calls[0][1]["retry_item_id"] == f"{_JOB_ID}:fr"
    queued = [json.loads(row) for row in await redis.lrange(queue_key("translate"), 0, -1)]
    assert queued == [{"job_id": _JOB_ID, "item_id": _JOB_ID}]


@pytest.mark.asyncio
async def test_retry_scheduler_keeps_longest_and_subsecond_cooldowns(monkeypatch):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(
        redis,
        translate_state="failed",
        target_languages=json.dumps(["vi", "ja"]),
    )
    monkeypatch.setattr("sever.config.static.get_retry_attempt_ttl_seconds", lambda: 900)

    longer = "retry:hold:admission-job:ja"
    subsecond = "retry:hold:admission-job:translate:ja"
    await redis.set(longer, "1")
    old_deadline = time.monotonic() + 75
    redis._expires_at[longer] = old_deadline
    redis._strings[subsecond] = "1"
    redis._expires_at[subsecond] = time.monotonic() + 0.25

    accepted = await bb.schedule_stage_recovery(
        _JOB_ID,
        "translate",
        StageState.FAILED,
        payload={"job_id": _JOB_ID, "item_id": _JOB_ID},
        retry_item_id=f"{_JOB_ID}:ja",
        retry_limit=8,
    )

    canonical_hold = "retry:hold:admission-job:translate"
    assert accepted
    assert redis._expires_at[canonical_hold] >= old_deadline
    assert longer not in redis._strings
    assert subsecond not in redis._strings


@pytest.mark.asyncio
@pytest.mark.parametrize("late_change", ["parent_hold", "parent_status", "lease", "stage_cas"])
async def test_retry_rejection_at_script_boundary_preserves_budget_and_queue(monkeypatch, late_change):
    from sever.recovery.recovery_executor import _execute_recovery

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(
        redis,
        translate_state="failed",
        target_languages=json.dumps(["vi", "ja"]),
        runtime_state="idle",
        error_code="keep-me",
    )
    await redis.set("retry:attempt:admission-job:translate", "2")
    await redis.set("retry:attempt:admission-job:ja", "1")
    await redis.set("retry:hold:admission-job:ja", "1")
    _ready(monkeypatch)
    audit = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.write_audit_trail", audit)

    original = bb._recovery_schedule

    async def change_before_script(*, keys, args):
        if late_change == "parent_hold":
            await redis.hset(job_key(_JOB_ID), "recovery_terminal", "true")
        elif late_change == "parent_status":
            await redis.hset(job_key(_JOB_ID), "status", "failed")
        elif late_change == "lease":
            await bb.create_inflight("translate", f"{_JOB_ID}:translate", "worker", 60, {})
        elif late_change == "stage_cas":
            await redis.hset(job_key(_JOB_ID), "translate_state", "done")
        return await original(keys=keys, args=args)

    bb._recovery_schedule = change_before_script
    candidate = _candidate("translate", item_id=f"{_JOB_ID}:ja")
    await _execute_recovery(
        redis, bb, None,
        RecoveryAction(candidate, "retry_same_stage", "translate", "stale observation"),
    )

    fields = await bb.get_job_fields(_JOB_ID)
    assert fields["translate_state"] == ("done" if late_change == "stage_cas" else "failed")
    assert fields["runtime_state"] == "idle"
    assert fields["error_code"] == "keep-me"
    if late_change == "parent_hold":
        assert fields["recovery_terminal"] == "true"
    if late_change == "parent_status":
        assert fields["status"] == "failed"
    assert redis._strings["retry:attempt:admission-job:translate"] == "2"
    assert redis._strings["retry:attempt:admission-job:ja"] == "1"
    assert redis._strings["retry:hold:admission-job:ja"] == "1"
    assert await redis.lrange(queue_key("translate"), 0, -1) == []
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_done_retry_candidate_does_not_consume_budget(monkeypatch):
    from sever.recovery.recovery_executor import _execute_recovery

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(
        redis,
        translate_state="done",
        target_languages=json.dumps(["vi", "ja"]),
        runtime_state="done",
    )
    await redis.set("retry:attempt:admission-job:translate", "3")
    await redis.set("retry:attempt:admission-job:ja", "5")
    _ready(monkeypatch)
    audit = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.write_audit_trail", audit)

    candidate = _candidate("translate", item_id=f"{_JOB_ID}:ja")
    await _execute_recovery(
        redis, bb, None,
        RecoveryAction(candidate, "retry_same_stage", "translate", "stale done"),
    )

    assert redis._strings["retry:attempt:admission-job:translate"] == "3"
    assert redis._strings["retry:attempt:admission-job:ja"] == "5"
    assert await redis.lrange(queue_key("translate"), 0, -1) == []
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("revision_case", ["owner", "payload"])
async def test_revision_rejection_does_not_admit_recovery(monkeypatch, revision_case):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="failed", **{"revision:translate": "5"})
    token = None
    payload = {"job_id": _JOB_ID, "item_id": _JOB_ID}
    if revision_case == "owner":
        token = revision_context.set((_JOB_ID, "translate", 4))
    else:
        payload["revision"] = 4

    try:
        with pytest.raises(ObsoleteRevision):
            await bb.schedule_stage_recovery(
                _JOB_ID,
                "translate",
                StageState.FAILED,
                payload=payload,
                retry_item_id=_JOB_ID,
                retry_limit=8,
            )
    finally:
        if token is not None:
            revision_context.reset(token)

    assert (await bb.get_job_fields(_JOB_ID))["translate_state"] == "failed"
    assert await redis.lrange(queue_key("translate"), 0, -1) == []
    assert redis._strings == {}


@pytest.mark.asyncio
async def test_direct_historical_child_translate_terminal_failure_stays_child_scoped(monkeypatch):
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="running")
    await redis.hset(chunk_key(_JOB_ID, 0), mapping={"translate_state": "running"})
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)
    telemetry = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.track", telemetry)
    candidate = _candidate(
        "translate", item_id=f"job:{_JOB_ID}:chunk:0", chunk_index=0,
    )

    accepted = await _mark_candidate_terminal_failure(redis, bb, candidate, "bad input")

    assert accepted
    child = await redis.hgetall(chunk_key(_JOB_ID, 0))
    assert child[b"translate_state"] == b"running"
    assert child[b"status"] == b"failed"
    parent = await bb.get_job_fields(_JOB_ID)
    assert parent["status"] == "running"
    assert "recovery_terminal" not in parent
    assert await redis.sismember(active_jobs_key(), _JOB_ID)
    assert await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
    # Child-scoped terminal failure must not report a parent job failure.
    telemetry.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatcher_terminal_failure_fails_parent_and_cleans_both_indexes(monkeypatch):
    from sever.recovery.recovery_executor import execute_decision

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="running")
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)
    telemetry = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.track", telemetry)
    monkeypatch.setattr("sever.recovery.recovery_executor.write_audit_trail", audit)
    candidate = _candidate("translate")

    await execute_decision(
        redis,
        bb,
        None,
        ClassifierDecision(ClassifierDecisionType.TERMINAL_FAILURE, "translate", "fatal"),
        candidate,
    )

    fields = await bb.get_job_fields(_JOB_ID)
    assert fields["status"] == "failed"
    assert fields["recovery_terminal"] == "true"
    assert fields["recovery_terminal_stage"] == "translate"
    assert not await redis.sismember(active_jobs_key(), _JOB_ID)
    assert not await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
    telemetry.assert_awaited_once()
    audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_rejected_dispatcher_terminal_has_no_telemetry_audit_or_index_cleanup(monkeypatch):
    from sever.recovery.recovery_executor import execute_decision

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="running")
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)
    telemetry = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.track", telemetry)
    monkeypatch.setattr("sever.recovery.recovery_executor.write_audit_trail", audit)
    original = bb._recovery_schedule

    async def complete_before_script(*, keys, args):
        await redis.hset(job_key(_JOB_ID), "status", "completed")
        return await original(keys=keys, args=args)

    bb._recovery_schedule = complete_before_script
    await execute_decision(
        redis,
        bb,
        None,
        ClassifierDecision(ClassifierDecisionType.TERMINAL_FAILURE, "translate", "stale terminal"),
        _candidate("translate"),
    )

    fields = await bb.get_job_fields(_JOB_ID)
    assert fields["status"] == "completed"
    assert fields["translate_state"] == "running"
    assert "recovery_terminal" not in fields
    assert await redis.sismember(active_jobs_key(), _JOB_ID)
    assert await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
    telemetry.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_terminal_cleanup_preserves_sibling_final_language_queue_row(monkeypatch):
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(
        redis,
        final_concat_state="running",
        **{
            "final_concat_state:km": "running",
            "target_languages": json.dumps(["vi", "km"]),
        },
    )
    vi_row = json.dumps({"job_id": _JOB_ID, "item_id": f"{_JOB_ID}:vi", "language": "vi"})
    km_row = json.dumps({"job_id": _JOB_ID, "item_id": f"{_JOB_ID}:km", "language": "km"})
    await redis.rpush(queue_key("final_concat"), vi_row, km_row)
    candidate = _candidate("final_concat:vi", language="vi")

    accepted = await _mark_candidate_terminal_failure(redis, bb, candidate, "final failed")

    assert accepted
    assert await redis.lrange(queue_key("final_concat"), 0, -1) == [km_row.encode()]


@pytest.mark.asyncio
async def test_upstream_rollback_keeps_completed_publish_lane(monkeypatch):
    from sever.recovery.recovery_executor import _execute_recovery

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, download_state="done", video_path="cached.mp4",
                       final_concat_state="done", publish_state="done", target_languages='["vi", "en"]')
    _ready(monkeypatch)
    await _execute_recovery(redis, bb, None, RecoveryAction(
        _candidate("publish:en", language="en"), "rollback", "download", "source missing",
    ))
    fields = await bb.get_job_fields(_JOB_ID)
    assert fields["publish_state"] == fields["final_concat_state"] == "done"
    assert fields["video_path"] == "cached.mp4"
    assert await redis.llen("queue:download") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("enqueue_result,accepted", [(0, False), (-1, False), (2, True)])
async def test_rollback_respects_enqueue_admission_before_cleanup(monkeypatch, enqueue_result, accepted):
    from sever.recovery.recovery_executor import _execute_recovery

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(
        redis,
        video_path="preserve-source.mp4",
        download_state="done",
        watermark_state="done",
        target_languages=json.dumps(["vi"]),
    )
    _ready(monkeypatch)
    audit = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.write_audit_trail", audit)
    enqueue = AsyncMock(return_value=enqueue_result)
    bb.enqueue_stage_item = enqueue
    candidate = _candidate("publish")

    await _execute_recovery(
        redis,
        bb,
        None,
        RecoveryAction(candidate, "rollback", "download", "source invalid"),
    )

    fields = await bb.get_job_fields(_JOB_ID)
    enqueue.assert_awaited_once()
    assert ("video_path" not in fields) is accepted
    if accepted:
        assert fields["download_state"] == "pending"
        audit.assert_awaited_once()
    else:
        assert fields["download_state"] == "done"
        assert fields["watermark_state"] == "done"
        audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_terminal_helper_rejects_done_candidate_without_telemetry(monkeypatch):
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, translate_state="done")
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)
    telemetry = AsyncMock()
    monkeypatch.setattr("sever.recovery.recovery_executor.track", telemetry)

    accepted = await _mark_candidate_terminal_failure(redis, bb, _candidate("translate"), "stale")

    assert not accepted
    fields = await bb.get_job_fields(_JOB_ID)
    assert fields["status"] == "running"
    assert "recovery_terminal" not in fields
    assert await redis.sismember(active_jobs_key(), _JOB_ID)
    assert await redis.sismember(pipeline_active_jobs_key(), _JOB_ID)
    telemetry.assert_not_awaited()

@pytest.mark.asyncio
async def test_chunk_terminal_failure_keeps_parent_running_while_other_chunks_pending():
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await _seed_parent(redis, status="running", target_languages=json.dumps(["vi"]))
    await redis.hset(chunk_key(_JOB_ID, 0), mapping={"overlay_chunk_state": "failed"})
    await redis.hset(chunk_key(_JOB_ID, 1), mapping={"overlay_chunk_state": "pending"})

    candidate = _candidate(
        "overlay_chunk", item_id=f"{_JOB_ID}:chunk:0", chunk_index=0
    )
    assert await _mark_candidate_terminal_failure(
        redis, bb, candidate, "retry storm", fail_parent=True
    )
    assert await redis.hget(job_key(_JOB_ID), "status") == b"running"
    assert await redis.hget(chunk_key(_JOB_ID, 0), "recovery_terminal") == b"true"

    # Once no other chunk is runnable, the last terminal chunk fails the parent.
    await redis.hset(chunk_key(_JOB_ID, 1), mapping={"overlay_chunk_state": "done"})
    await redis.hset(chunk_key(_JOB_ID, 2), mapping={"overlay_chunk_state": "failed"})
    last = _candidate("overlay_chunk", item_id=f"{_JOB_ID}:chunk:2", chunk_index=2)
    assert await _mark_candidate_terminal_failure(
        redis, bb, last, "retry storm", fail_parent=True
    )
    assert await redis.hget(job_key(_JOB_ID), "status") == b"failed"

@pytest.mark.asyncio
async def test_terminal_failure_marks_done_final_concat_when_artifact_missing(tmp_path):
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    missing = tmp_path / "missing.mp4"
    await _seed_parent(
        redis,
        final_concat_state="done",
        final_video_path=str(missing),
        target_languages=json.dumps(["vi"]),
    )
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)

    candidate = _candidate("final_concat", error_code="ArtifactMissing")
    accepted = await _mark_candidate_terminal_failure(
        redis, bb, candidate, "retry budget exhausted with artifact missing"
    )

    assert accepted
    fields = await bb.get_job_fields(_JOB_ID)
    assert fields["status"] == "failed"
    assert fields["recovery_terminal"] == "true"
    assert fields["recovery_terminal_stage"] == "final_concat"

@pytest.mark.asyncio
async def test_terminal_failure_vetoes_done_final_concat_when_artifact_now_exists(tmp_path):
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    present = tmp_path / "present.mp4"
    present.write_bytes(b"video")
    await _seed_parent(
        redis,
        final_concat_state="done",
        final_video_path=str(present),
        target_languages=json.dumps(["vi"]),
    )
    await redis.sadd(active_jobs_key(), _JOB_ID)
    await redis.sadd(pipeline_active_jobs_key(), _JOB_ID)

    accepted = await _mark_candidate_terminal_failure(
        redis, bb, _candidate("final_concat", error_code="ArtifactMissing"), "stale"
    )

    assert not accepted
    assert (await bb.get_job_fields(_JOB_ID))["status"] == "running"
