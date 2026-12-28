from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import chunk_key, inflight_key, job_key, queue_key, segment_key
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
from sever.recovery.recovery_worker import RecoveryWorker
from sever.recovery.snapshot import RecoverySnapshotBuilder
from sever.tests.test_blackboard import _FakeRedis


def _candidate(
    *,
    job_id: str = "job-1",
    stage: str = "tts",
    chunk_index: int | None = 0,
    segment_index: int | None = 1,
) -> RecoveryCandidate:
    item_id = (
        segment_key(job_id, chunk_index, segment_index)
        if chunk_index is not None and segment_index is not None
        else chunk_key(job_id, chunk_index)
        if chunk_index is not None
        else job_id
    )
    return RecoveryCandidate(
        job_id=job_id,
        item_id=item_id,
        stage=stage,
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )


@pytest.mark.asyncio
async def test_recovery_snapshot_collects_segment_queue_inflight_readiness_and_artifacts(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    audio_path = tmp_path / "seg.mp3"
    audio_path.write_bytes(b"audio")

    await redis.sadd("jobs:all", "job-1")
    await redis.sadd("jobs:active", "job-1")
    await redis.hset(
        job_key("job-1"),
        mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path)},
    )
    await redis.hset(job_key("job-1"), mapping={"translate_state": StageState.DONE.value})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"total_segments": "2"},
    )
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={
            "tts_state": StageState.FAILED.value,
            "audio_path": str(audio_path),
            "translated": "hello",
            "retry_count": "2",
            "queue_state": QueueState.QUEUED.value,
            "error_code": "RuntimeError",
            "error_message": "TTS failed for segment 1",
        },
    )
    await redis.rpush(
        queue_key("tts"),
        json.dumps({"job_id": "job-1", "item_id": segment_key("job-1", 0, 1), "chunk_index": 0, "segment_index": 1}),
    )

    snapshot = await RecoverySnapshotBuilder(redis, blackboard).build_for_candidate(_candidate())

    assert snapshot.scope == "segment"
    assert snapshot.job_is_active is True
    assert snapshot.queue_contains_item is True
    assert snapshot.readiness.ready is True
    assert snapshot.retry_count == 2
    assert snapshot.error_message == "TTS failed for segment 1"
    assert {artifact.name: artifact.present for artifact in snapshot.artifacts}["tts_audio"] is True
    assert snapshot.to_classifier_input().queue_contains_item is True


@pytest.mark.asyncio
async def test_recovery_snapshot_warns_when_authoritative_job_is_missing_from_active() -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    await redis.sadd("jobs:all", "job-1")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})

    snapshot = await RecoverySnapshotBuilder(redis, blackboard).build_for_candidate(
        _candidate(stage="download", chunk_index=None, segment_index=None)
    )

    assert snapshot.job_is_authoritative is True
    assert snapshot.job_is_active is False
    assert "job is in jobs:all and non-terminal but missing from jobs:active" in snapshot.warnings


@pytest.mark.asyncio
async def test_recovery_snapshot_separates_job_escalations_from_retry_count() -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    await redis.sadd("jobs:all", "job-1")
    await redis.sadd("jobs:active", "job-1")
    await redis.hset(job_key("job-1"), mapping={
        "status": JobStatus.RUNNING.value,
        "retry_count": "22",
        "recovery_escalation_count": "2",
    })
    await redis.hset(chunk_key("job-1", 0), mapping={"overlay_chunk_state": StageState.FAILED.value, "retry_count": "5"})
    await redis.set("retry:attempt:job:job-1:chunk:0", "1")

    snapshot = await RecoverySnapshotBuilder(redis, blackboard).build_for_candidate(
        _candidate(stage="overlay_chunk", chunk_index=0, segment_index=None)
    )

    assert snapshot.retry_count == 5
    assert snapshot.job_escalation_count == 2
    assert snapshot.to_classifier_input().attempt == 1


@pytest.mark.asyncio
async def test_recovery_snapshot_detects_overlay_chunk_blocked_by_terminal_segment(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.sadd("jobs:all", "job-1")
    await redis.sadd("jobs:active", "job-1")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "watermark_state": StageState.DONE.value,
            "final_concat_state": StageState.FAILED.value,
            "total_chunks": "1",
            "video_path": str(video),
        },
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"overlay_chunk_state": StageState.FAILED.value, "total_segments": "1", "video_chunk_path": str(video)},
    )
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={
            "tts_state": StageState.FAILED.value,
            "recovery_terminal": "true",
            "recovery_terminal_stage": "tts",
        },
    )

    snapshot = await RecoverySnapshotBuilder(redis, blackboard).build_for_candidate(
        _candidate(stage="overlay_chunk", chunk_index=0, segment_index=None)
    )

    assert snapshot.readiness.ready is False
    assert snapshot.blocked_by_terminal_dependency is True
    assert snapshot.terminal_dependency == "chunk:0:segment:0"
    assert snapshot.to_classifier_input().blocked_by_terminal_dependency is True


def _translate_candidate(item_id: str = "job-1", stage: str = "translate") -> RecoveryCandidate:
    return replace(
        _candidate(stage=stage, chunk_index=None, segment_index=None), item_id=item_id
    )


def _identity_worker(redis: _FakeRedis) -> RecoveryWorker:
    # Exercise only identity readers/wrappers; no worker lifecycle or runner.
    worker = RecoveryWorker.__new__(RecoveryWorker)
    worker._redis = redis
    worker._blackboard = BlackboardClient(redis)
    return worker


@pytest.mark.asyncio
@pytest.mark.parametrize("item_id", ["job-1", "job:job-1:translate", "job-1:translate:km"])
@pytest.mark.parametrize(("counters", "expected"), [
    ({}, 0),
    ({"job-1:translate": "4"}, 4),
    ({"job:job-1": "5"}, 5),
    ({"job-1": "3"}, 3),
    ({"job:job-1:translate:th": "7"}, 7),
    ({"job-1:fr": "9"}, 9),
    ({"job-1:translate": "2", "job-1": "6", "job:job-1:translate:km": "8"}, 8),
    ({"job-1:translate": "invalid", "job:job-1:translate": "5"}, 5),
])
async def test_translate_snapshot_preserves_attempt_budget_across_aliases(
    item_id: str, counters: dict[str, str], expected: int
) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={
        "status": JobStatus.RUNNING.value,
        "translate_state": StageState.FAILED.value,
        "target_languages": '["vi", "fr"]',
    })
    for identity, value in {"job-10:translate": "99", "job:job-1:chunk:0": "99", **counters}.items():
        await redis.set(f"retry:attempt:{identity}", value)
    candidate = _translate_candidate(item_id)

    snapshot = await RecoverySnapshotBuilder(redis, BlackboardClient(redis)).build_for_candidate(candidate)

    assert snapshot.attempt == expected
    assert snapshot.to_classifier_input().attempt == expected
    assert snapshot.item_id == item_id
    for identity, value in counters.items():
        assert await redis.get(f"retry:attempt:{identity}") == value.encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_id", [
    "job-1", "job:job-1", "job-1:translate", "job:job-1:translate",
    "job-1:vi", "job:job-1:translate:th", "job-1:km", "job:job-1:translate:fr",
    "job-10:translate", "job:job-1:chunk:0:translate",
])
async def test_translate_snapshot_recognizes_only_same_job_translate_leases(lease_id: str) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={
        "status": JobStatus.RUNNING.value, "target_languages": '["vi", "fr"]',
    })
    await redis.setex(inflight_key("translate", lease_id), 60, "worker")

    snapshot = await RecoverySnapshotBuilder(redis, BlackboardClient(redis)).build_for_candidate(
        _translate_candidate("job-1:translate")
    )

    assert snapshot.inflight_valid is (lease_id not in {"job-10:translate", "job:job-1:chunk:0:translate"})


@pytest.mark.asyncio
async def test_non_translate_snapshot_does_not_read_translate_alias_attempts() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.set("retry:attempt:job-1", "2")
    await redis.set("retry:attempt:job:job-1", "8")
    await redis.set("retry:attempt:job-1:translate", "9")

    snapshot = await RecoverySnapshotBuilder(redis, BlackboardClient(redis)).build_for_candidate(
        _candidate(stage="download", chunk_index=None, segment_index=None)
    )

    assert snapshot.attempt == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_id", ["job-1", "job:job-1:translate"])
@pytest.mark.parametrize("hold_id", [
    "job-1", "job:job-1", "job-1:translate", "job:job-1:translate",
    "job-1:km", "job:job-1:translate:th", "job:job-1:translate:fr",
])
async def test_translate_hold_reader_preserves_legacy_backoff(candidate_id: str, hold_id: str) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"target_languages": '["vi", "fr"]'})
    await redis.setex(f"retry:hold:{hold_id}", 120, "1")
    worker = _identity_worker(redis)

    assert 110 <= await worker._retry_hold_ttl(_translate_candidate(candidate_id)) <= 120


@pytest.mark.asyncio
async def test_translate_hold_reader_preserves_longest_and_persistent_holds() -> None:
    redis = _FakeRedis()
    worker = _identity_worker(redis)
    candidate = _translate_candidate()
    await redis.setex("retry:hold:job-1:translate", 10, "1")
    await redis.setex("retry:hold:job:job-1", 120, "1")
    assert 110 <= await worker._retry_hold_ttl(candidate) <= 120

    await redis.set("retry:hold:job:job-1:translate:th", "1")
    assert await worker._retry_hold_ttl(candidate) == -1
    assert await redis.exists("retry:hold:job:job-1:translate:th")


@pytest.mark.asyncio
async def test_translate_hold_reader_ignores_expired_and_other_scope_holds() -> None:
    redis = _FakeRedis()
    await redis.setex("retry:hold:job-1", 0, "1")
    await redis.setex("retry:hold:job-10:translate", 120, "1")
    await redis.setex("retry:hold:job:job-1:chunk:0", 120, "1")
    assert await _identity_worker(redis)._retry_hold_ttl(_translate_candidate()) == 0


@pytest.mark.asyncio
async def test_non_translate_hold_reader_keeps_exact_existing_key() -> None:
    redis = _FakeRedis()
    worker = _identity_worker(redis)
    candidate = _candidate(stage="download", chunk_index=None, segment_index=None)
    await redis.setex("retry:hold:job-1:translate", 120, "1")
    await redis.setex("retry:hold:job:job-1", 120, "1")
    assert await worker._retry_hold_ttl(candidate) == 0
    await redis.setex("retry:hold:job-1", 60, "1")
    assert 50 <= await worker._retry_hold_ttl(candidate) <= 60


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, True])
async def test_terminal_failure_wrapper_returns_executor_admission_bool(monkeypatch, result: bool) -> None:
    terminal = AsyncMock(return_value=result)
    monkeypatch.setattr(
        "sever.recovery.recovery_worker.recovery_executor._mark_candidate_terminal_failure", terminal
    )
    worker = _identity_worker(_FakeRedis())
    candidate = _translate_candidate()

    assert await worker._mark_candidate_terminal_failure(candidate, "budget exhausted") is result
    terminal.assert_awaited_once_with(worker._redis, worker._blackboard, candidate, "budget exhausted")
