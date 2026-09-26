"""Tests for the Series Dependency Doctor module."""

from __future__ import annotations

import json
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from sever.core.blackboard import BlackboardClient
from sever.core.enums import (
    JobStatus,
    StageState,
)
from sever.core.keys import (
    chunk_key,
    job_key,
    segment_key,
    series_episodes_key,
)
from sever.recovery.series_doctor import (
    SeriesDoctorDecision,
    diagnose_series_blocker,
    heal_series_blocker,
    check_and_heal_series_dependency,
)
from sever.tests.test_blackboard import _FakeRedis


# --------------- helpers ---------------

def _bb(redis: _FakeRedis) -> BlackboardClient:
    return BlackboardClient(redis)


async def _make_job(redis: _FakeRedis, job_id: str, fields: dict[str, str]) -> None:
    await redis.hset(job_key(job_id), mapping=fields)
    await redis.sadd("jobs:all", job_id)
    await redis.sadd("jobs:active", job_id)


# --------------- diagnose tests ---------------

@pytest.mark.asyncio
async def test_diagnose_missing_job_returns_prune() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    diag = await diagnose_series_blocker(bb, redis, "ghost-job", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.UNBLOCK_PRUNE
    assert "ghost" in diag.reason.lower() or "missing" in diag.reason.lower()


@pytest.mark.asyncio
async def test_diagnose_cancelled_returns_prune() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {"status": "cancelled", "episode_number": "3"})
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.UNBLOCK_PRUNE
    assert diag.episode_number == 3


@pytest.mark.asyncio
async def test_diagnose_done_returns_already_done() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {"status": "uploaded", "episode_number": "5"})
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.ALREADY_DONE


@pytest.mark.asyncio
async def test_diagnose_active_inflight_returns_wait(monkeypatch) -> None:
    import sever.recovery.series_doctor as sd
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {"status": "running", "episode_number": "2"})
    # Simulate inflight key existence
    await redis.hset("inflight:tts:job-1:chunk:0:segment:5", mapping={"worker": "w1"})
    monkeypatch.setattr(sd, "_has_active_inflight", AsyncMock(return_value=(True, "tts")))
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.WAIT_ACTIVE
    assert "tts" in diag.reason


@pytest.mark.asyncio
async def test_diagnose_final_video_exists_returns_resume(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    fv = tmp_path / "final.mp4"
    fv.write_bytes(b"x" * 200_000)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "final_video_path": str(fv),
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.RESUME
    assert diag.target_stage == "publish"
    assert diag.final_video_valid is True


@pytest.mark.asyncio
async def test_diagnose_video_missing_with_source_url_returns_clean_restart() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": "/nonexistent/video.mp4",
        "source_url": "https://bilibili.com/video/BVxyz",
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.CLEAN_RESTART
    assert diag.target_stage == "download"
    assert "missing" in diag.reason.lower() or "corrupted" in diag.reason.lower()


@pytest.mark.asyncio
async def test_diagnose_video_missing_no_source_url_returns_prune() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": "/nonexistent/video.mp4",
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.UNBLOCK_PRUNE


@pytest.mark.asyncio
async def test_diagnose_video_valid_stuck_at_translate_returns_resume(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": str(vid),
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.DONE.value,
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.FAILED.value,
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.RESUME
    assert diag.video_valid is True


@pytest.mark.asyncio
async def test_diagnose_cooldown_active() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await redis.setex("series:doctor:cooldown:job-1", 30, "1")
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.COOLDOWN


@pytest.mark.asyncio
async def test_diagnose_max_heals_exceeded_with_source_url(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": str(vid),
        "source_url": "https://bilibili.com/video/BVxyz",
        "translate_state": StageState.FAILED.value,
    })
    await redis.set("series:doctor:attempts:job-1", "5")
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.CLEAN_RESTART
    assert diag.target_stage == "download"


@pytest.mark.asyncio
async def test_diagnose_already_in_queue(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": str(vid),
        "translate_state": StageState.FAILED.value,
    })
    # Place in queue
    await redis.rpush(
        "queue:translate",
        json.dumps({"job_id": "job-1", "item_id": "job-1", "chunk_index": 0}),
    )
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.IN_QUEUE


# --------------- heal tests ---------------

@pytest.mark.asyncio
async def test_heal_resume_enqueues_and_resets(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)
    await _make_job(redis, "job-1", {
        "status": "failed",
        "episode_number": "2",
        "video_path": str(vid),
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.DONE.value,
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.FAILED.value,
        "error_code": "SomeError",
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.RESUME

    result = await heal_series_blocker(bb, redis, diag)
    assert result is True

    # Check error fields cleared
    job = await redis.hgetall(job_key("job-1"))
    job_decoded = {k.decode(): v.decode() for k, v in job.items()}
    assert "error_code" not in job_decoded or job_decoded.get("error_code", "") == ""

    # Check cooldown set
    assert await redis.exists("series:doctor:cooldown:job-1")
    # Check attempts incremented
    assert int((await redis.get("series:doctor:attempts:job-1")).decode()) == 1


@pytest.mark.asyncio
async def test_heal_clean_restart_wipes_artifacts(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "partial.mp4").write_bytes(b"partial")
    (out_dir / "audio.wav").write_bytes(b"audio")
    (out_dir / "subs.ass").write_bytes(b"subs")

    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": "/nonexistent/video.mp4",
        "source_url": "https://bilibili.com/video/BVxyz",
        "output_dir": str(out_dir),
    })

    # Create chunk keys
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": "done"})
    await redis.hset(chunk_key("job-1", 1), mapping={"stt_state": "failed"})

    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.CLEAN_RESTART

    result = await heal_series_blocker(bb, redis, diag)
    assert result is True

    # Artifact files cleaned
    assert not (out_dir / "partial.mp4").exists()
    assert not (out_dir / "audio.wav").exists()
    assert not (out_dir / "subs.ass").exists()

    # Chunk keys cleaned from Redis
    assert await redis.hgetall(chunk_key("job-1", 0)) == {}
    assert await redis.hgetall(chunk_key("job-1", 1)) == {}

    # Stage states reset
    job = await redis.hgetall(job_key("job-1"))
    job_decoded = {k.decode(): v.decode() for k, v in job.items()}
    assert job_decoded.get("download_state") == StageState.PENDING.value
    assert job_decoded.get("series_doctor_tried_clean") == "true"


@pytest.mark.asyncio
async def test_heal_prune_removes_from_zset() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {"status": "failed"})
    zkey = series_episodes_key("s-key-1")
    await redis.zadd(zkey, {"job-1": 3.0, "job-2": 4.0})

    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.UNBLOCK_PRUNE

    # The real job is still 'failed' status with no source_url
    # (would be UNBLOCK_PRUNE in the diagnose flow because no source_url)
    diag2 = SeriesDoctorDecision.UNBLOCK_PRUNE
    from sever.recovery.series_doctor import SeriesBlockerDiagnosis
    prune_diag = SeriesBlockerDiagnosis(
        blocker_job_id="job-1",
        series_key="s-key-1",
        episode_number=3,
        waiting_job_id="job-2",
        decision=SeriesDoctorDecision.UNBLOCK_PRUNE,
        target_stage=None,
        reason="test prune",
    )

    result = await heal_series_blocker(bb, redis, prune_diag)
    assert result is True

    # Confirm job-1 removed from series ZSET
    members = await redis.zrangebyscore(zkey, "-inf", "+inf")
    member_ids = [m.decode() if isinstance(m, bytes) else m for m in members]
    assert "job-1" not in member_ids
    assert "job-2" in member_ids


# --------------- check_and_heal convenience ---------------

@pytest.mark.asyncio
async def test_check_and_heal_full_flow(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)
    await _make_job(redis, "job-blocker", {
        "status": "failed",
        "episode_number": "2",
        "video_path": str(vid),
        "translate_state": StageState.FAILED.value,
    })
    diag = await check_and_heal_series_dependency(
        bb, redis, "job-blocker", "s-key-1", waiting_job_id="job-waiting"
    )
    assert diag.decision == SeriesDoctorDecision.RESUME
    # Verify cooldown was set
    assert await redis.exists("series:doctor:cooldown:job-blocker")


@pytest.mark.asyncio
async def test_diagnose_stale_in_queue_proceeds_to_resume(tmp_path) -> None:
    """When a job item is in queue but has been inactive for > 15 minutes, do not return IN_QUEUE."""
    from datetime import datetime, timedelta, timezone
    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)

    stalled_at = (datetime.now(tz=timezone.utc) - timedelta(minutes=20)).isoformat()
    await _make_job(redis, "job-stale", {
        "status": "running",
        "episode_number": "2",
        "video_path": str(vid),
        "translate_state": StageState.PENDING.value,
        "updated_at": stalled_at,
    })
    # Put item in queue:translate
    await redis.rpush("queue:translate", json.dumps({"job_id": "job-stale"}))

    diag = await diagnose_series_blocker(bb, redis, "job-stale", "s-key-1")
    # Because inactive > 900s, stale queue is ignored -> resumes instead of IN_QUEUE
    assert diag.decision == SeriesDoctorDecision.RESUME


@pytest.mark.asyncio
async def test_safe_floor_stage_fallback_for_chunk_stages(tmp_path, monkeypatch) -> None:
    """When choose_artifact_resume_target returns a chunk/segment stage, fallback to audio_chunk."""
    from sever.core.stage_readiness import ResumeTarget
    import sever.recovery.series_doctor as sd

    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)

    await _make_job(redis, "job-chunk-test", {
        "status": "running",
        "episode_number": "2",
        "video_path": str(vid),
        "tts_state": StageState.FAILED.value,
    })

    monkeypatch.setattr(
        sd,
        "choose_artifact_resume_target",
        AsyncMock(return_value=ResumeTarget(stage="tts", scope="segment", reason="test")),
    )

    diag = await diagnose_series_blocker(bb, redis, "job-chunk-test", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.RESUME
    # Fallback to safe floor
    assert diag.target_stage == "audio_chunk"


@pytest.mark.asyncio
async def test_recovery_worker_reconcile_series_stalls(monkeypatch) -> None:
    """RecoveryWorker._reconcile_series_stalls heals unready upstream episode when downstream is done."""
    from sever.recovery.recovery_worker import RecoveryWorker
    import sever.recovery.series_doctor as sd

    redis = _FakeRedis()
    bb = _bb(redis)
    emitter = MagicMock()
    worker = RecoveryWorker(redis=redis, blackboard=bb, event_emitter=emitter)

    series_key = "series-rw-test"
    zkey = series_episodes_key(series_key)
    await redis.zadd(zkey, {"ep1-job": 1.0, "ep2-job": 2.0})

    # ep2 is done
    await _make_job(redis, "ep2-job", {
        "series_key": series_key,
        "episode_number": "2",
        "final_concat_state": "done",
    })
    # ep1 is incomplete
    await _make_job(redis, "ep1-job", {
        "series_key": series_key,
        "episode_number": "1",
        "status": "running",
        "publish_state": "pending",
    })

    worker._active_jobs = {"ep2-job", "ep1-job"}

    doctor_mock = AsyncMock()
    monkeypatch.setattr(sd, "check_and_heal_series_dependency", doctor_mock)

    await worker._reconcile_series_stalls()

    doctor_mock.assert_awaited_once()
    call_args = doctor_mock.call_args
    assert call_args[0][2] == "ep1-job"
    assert call_args[0][3] == series_key
    assert call_args[1].get("waiting_job_id") == "ep2-job"

