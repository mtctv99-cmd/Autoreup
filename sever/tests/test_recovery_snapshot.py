from __future__ import annotations

import json

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import chunk_key, job_key, queue_key, segment_key
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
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
