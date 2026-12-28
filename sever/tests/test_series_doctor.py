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
from sever.core.stage_readiness import StageReadiness
from sever.recovery.series_doctor import (
    SeriesBlockerDiagnosis,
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
@pytest.mark.parametrize("code", ["TranslationProviderWait", "TranslationProviderReview"])
async def test_series_doctor_does_not_replay_upstream_of_provider_hold(tmp_path, code):
    redis = _FakeRedis()
    bb = _bb(redis)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"x" * 200_000)
    await _make_job(redis, "job-1", {"status": "running", "video_path": str(source),
                                   "error_code": code, "translate_state": "retry_scheduled"})
    diagnosis = await diagnose_series_blocker(bb, redis, "job-1", "series")
    assert diagnosis.decision in {SeriesDoctorDecision.COOLDOWN, SeriesDoctorDecision.NEEDS_REVIEW}
    stale = SeriesBlockerDiagnosis("job-1", "series", 1, None, SeriesDoctorDecision.RESUME, "job_init", "stale")
    assert not await heal_series_blocker(bb, redis, stale)
    assert not await redis.llen("queue:job_init")
    assert (await bb.get_job_fields("job-1"))["error_code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("is_video", [True, False])
async def test_diagnose_final_video_requires_playable_stream(tmp_path, monkeypatch, is_video) -> None:
    if is_video:
        monkeypatch.setattr("sever.core.ffmpeg.FFmpegRunner.has_video_stream", AsyncMock(return_value=True))
    redis = _FakeRedis()
    bb = _bb(redis)
    fv = tmp_path / "final.mp4"
    fv.write_bytes(b"x" * 200_000)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(fv),
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == (SeriesDoctorDecision.RESUME if is_video else SeriesDoctorDecision.NEEDS_REVIEW)
    assert diag.target_stage == ("publish" if is_video else None)
    assert diag.final_video_valid is is_video
    assert fv.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_diagnose_keeps_downstream_work_when_source_missing_and_budget_exhausted(tmp_path, queued):
    redis = _FakeRedis()
    bb = _bb(redis)
    overlay = tmp_path / "overlay.mp4"
    overlay.write_bytes(b"overlay")
    await _make_job(redis, "job-1", {
        "status": "running",
        "source_url": "https://example.test/video",
        "num_chunks": "1",
        "updated_at": "2024-01-01T00:00:00Z",
    })
    await redis.hset(chunk_key("job-1", 0), mapping={
        "overlay_chunk_state": "done", "overlay_chunk_path": str(overlay),
    })
    await redis.set("series:doctor:attempts:job-1", "5")
    if queued:
        await redis.rpush("queue:final_concat", json.dumps({"job_id": "job-1", "language": "vi"}))

    diagnosis = await diagnose_series_blocker(bb, redis, "job-1", "series")
    assert diagnosis.decision == (SeriesDoctorDecision.IN_QUEUE if queued else SeriesDoctorDecision.RESUME)
    assert diagnosis.target_stage == "final_concat"
    assert overlay.read_bytes() == b"overlay"


@pytest.mark.asyncio
async def test_diagnose_video_missing_with_source_url_needs_review() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": "/nonexistent/video.mp4",
        "source_url": "https://bilibili.com/video/BVxyz",
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.NEEDS_REVIEW
    assert diag.target_stage is None
    assert "missing" in diag.reason.lower() or "corrupted" in diag.reason.lower()


@pytest.mark.asyncio
async def test_diagnose_video_missing_no_source_url_needs_review() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {
        "status": "running",
        "episode_number": "2",
        "video_path": "/nonexistent/video.mp4",
    })
    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.NEEDS_REVIEW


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
    assert diag.decision == SeriesDoctorDecision.NEEDS_REVIEW
    assert diag.target_stage is None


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
        "status": "running",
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
async def test_heal_does_not_reset_after_worker_claims(tmp_path):
    redis = _FakeRedis()
    bb = _bb(redis)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"v" * 500_000)
    await _make_job(redis, "job-1", {"status": "running", "video_path": str(source)})
    diagnosis = await diagnose_series_blocker(bb, redis, "job-1", "series")
    assert diagnosis.decision == SeriesDoctorDecision.RESUME
    await redis.set("inflight:job_init:job-1", "worker", ex=60)

    assert not await heal_series_blocker(bb, redis, diagnosis)
    assert not await redis.exists("series:doctor:attempts:job-1")


@pytest.mark.asyncio
async def test_heal_vietnamese_publish_resume_preserves_english_lane(tmp_path, monkeypatch) -> None:
    import sever.recovery.series_doctor as sd

    redis = _FakeRedis()
    bb = _bb(redis)
    vi_path = tmp_path / "vi.mp4"
    en_path = tmp_path / "en.mp4"
    vi_path.write_bytes(b"v" * 200_000)
    en_path.write_bytes(b"e" * 200_000)
    await _make_job(redis, "job-1", {
        "status": "running",
        "target_languages": json.dumps(["vi", "en"]),
        "final_concat_state": "done",
        "final_video_path": str(vi_path),
        "final_concat_state:en": "done",
        "final_video_path:en": str(en_path),
        "publish_state": "pending",
        "publish_state:en": "done",
    })
    en_payload = {"job_id": "job-1", "item_id": "job-1:en", "language": "en"}
    await redis.rpush("queue:publish", json.dumps(en_payload))
    readiness = AsyncMock(return_value=StageReadiness(True))
    monkeypatch.setattr(sd, "check_stage_readiness", readiness)
    monkeypatch.setattr(sd.FFmpegRunner, "has_video_stream", AsyncMock(return_value=True))

    diagnosis = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diagnosis.target_stage == "publish"
    assert diagnosis.target_language == "vi"
    assert await heal_series_blocker(bb, redis, diagnosis) is True

    job = await redis.hgetall(job_key("job-1"))
    assert job[b"publish_state:en"] == b"done"
    assert job[b"publish_state"] == b"pending"
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:publish", 0, -1)]
    assert en_payload in queued
    assert {"job_id": "job-1", "item_id": "job-1:vi", "language": "vi"} in queued
    readiness.assert_awaited_once_with(bb, "job-1", "publish")


@pytest.mark.asyncio
async def test_heal_needs_review_preserves_multilingual_job(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    out_dir = tmp_path / "output-multi"
    out_dir.mkdir()
    partial = out_dir / "partial.mp4"
    partial.write_bytes(b"partial")
    await _make_job(redis, "job-multi", {
        "status": "running",
        "target_languages": json.dumps(["vi", "en"]),
        "video_path": "/nonexistent/video.mp4",
        "source_url": "https://example.test/video",
        "output_dir": str(out_dir),
        "publish_state:en": "done",
    })
    await redis.hset(chunk_key("job-multi", 0), mapping={"stt_state": "done"})
    diagnosis = await diagnose_series_blocker(bb, redis, "job-multi", "s-key-multi")
    assert diagnosis.decision == SeriesDoctorDecision.NEEDS_REVIEW

    assert await heal_series_blocker(bb, redis, diagnosis) is False
    assert partial.read_bytes() == b"partial"
    assert await redis.hget(chunk_key("job-multi", 0), "stt_state") == b"done"
    job = await redis.hgetall(job_key("job-multi"))
    assert job[b"publish_state:en"] == b"done"
    assert b"series_doctor_tried_clean" not in job


@pytest.mark.asyncio
async def test_missing_source_keeps_partial_artifacts_and_series_order(tmp_path) -> None:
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

    zkey = series_episodes_key("s-key-1")
    await redis.zadd(zkey, {"job-1": 2.0})
    diag = await check_and_heal_series_dependency(bb, redis, "job-1", "s-key-1")
    assert diag.decision.value == "needs_review"
    assert (out_dir / "partial.mp4").read_bytes() == b"partial"
    assert (out_dir / "audio.wav").read_bytes() == b"audio"
    assert (out_dir / "subs.ass").read_bytes() == b"subs"
    assert await redis.hget(chunk_key("job-1", 0), "stt_state") == b"done"
    assert await redis.hget(chunk_key("job-1", 1), "stt_state") == b"failed"
    assert await redis.zrangebyscore(zkey, "-inf", "+inf") == [b"job-1"]
    assert await redis.hget(job_key("job-1"), "series_doctor_last_action") == b"needs_review"


@pytest.mark.asyncio
async def test_heal_prune_removes_from_zset() -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    await _make_job(redis, "job-1", {"status": "cancelled"})
    zkey = series_episodes_key("s-key-1")
    await redis.zadd(zkey, {"job-1": 3.0, "job-2": 4.0})

    diag = await diagnose_series_blocker(bb, redis, "job-1", "s-key-1")
    assert diag.decision == SeriesDoctorDecision.UNBLOCK_PRUNE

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
        "status": "running",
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
    """When choose_artifact_resume_target returns a chunk/segment stage, fallback to job_init."""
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
    # Fallback to safe job_init routing (reuses cached chunks)
    assert diag.target_stage == "job_init"


@pytest.mark.asyncio
async def test_recovery_worker_reconcile_series_stalls(monkeypatch) -> None:
    """RecoveryWorker._reconcile_series_stalls heals unready upstream episode when downstream is done."""
    from sever.recovery.recovery_worker import RecoveryWorker
    import sever.recovery.recovery_worker as recovery_worker
    import sever.recovery.series_doctor as sd

    monkeypatch.setattr(recovery_worker, "FFmpegRunner", lambda: MagicMock())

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



@pytest.mark.asyncio
async def test_diagnose_cached_audio_chunks_resumes_through_job_init(tmp_path) -> None:
    redis = _FakeRedis()
    bb = _bb(redis)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"v" * 500_000)
    audio = tmp_path / "audio_chunk_0.wav"
    audio.write_bytes(b"audio")
    await _make_job(redis, "job-cached", {
        "status": "running",
        "episode_number": "30",
        "job_init_state": StageState.DONE.value,
        "metadata_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.FAILED.value,
        "translate_state": StageState.DONE.value,
        "video_path": str(source),
        "num_chunks": "1",
    })
    await redis.hset(chunk_key("job-cached", 0), mapping={
        "audio_segment_path": str(audio),
        "stt_state": StageState.DONE.value,
        "segments": "[{\"text\": \"x\"}]",
    })

    diag = await diagnose_series_blocker(bb, redis, "job-cached", "s-cached")

    assert diag.decision == SeriesDoctorDecision.RESUME
    assert diag.target_stage == "job_init"
    assert "cached audio chunks" in diag.reason


@pytest.mark.asyncio
async def test_diagnose_keeps_queued_final_concat_even_when_updated_at_stale(tmp_path) -> None:
    from datetime import datetime, timedelta, timezone

    redis = _FakeRedis()
    bb = _bb(redis)
    vid = tmp_path / "source.mp4"
    vid.write_bytes(b"v" * 500_000)
    stalled_at = (datetime.now(tz=timezone.utc) - timedelta(minutes=25)).isoformat()
    await _make_job(redis, "job-fc-wait", {
        "status": "running",
        "episode_number": "49",
        "video_path": str(vid),
        "tts_state": StageState.RUNNING.value,
        "final_concat_state": StageState.RETRY_SCHEDULED.value,
        "updated_at": stalled_at,
    })
    await redis.rpush("queue:final_concat", json.dumps({"job_id": "job-fc-wait", "item_id": "job-fc-wait:vi", "language": "vi"}))

    diag = await diagnose_series_blocker(bb, redis, "job-fc-wait", "s-fc")
    assert diag.decision == SeriesDoctorDecision.IN_QUEUE
    assert diag.target_stage == "final_concat"


@pytest.mark.asyncio
@pytest.mark.parametrize("overlay_available", [True, False])
async def test_candidate_builder_uses_chunk_artifact_not_parent_done_flag(tmp_path, overlay_available) -> None:
    from sever.core.ffmpeg import FFmpegRunner
    from sever.recovery.candidate_builder import CandidateBuilder

    redis = _FakeRedis()
    bb = _bb(redis)
    overlay_file = tmp_path / "chunk_0.mp4"
    if overlay_available:
        overlay_file.write_bytes(b"o" * 2048)
    await _make_job(redis, "job-dl-gone", {
        "status": "running",
        "download_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.DONE.value,
        "final_concat_state": StageState.RETRY_SCHEDULED.value,
        "publish_state": StageState.PENDING.value,
        "num_chunks": "1",
        "video_path": str(tmp_path / "deleted.mp4"),
    })
    await redis.hset(chunk_key("job-dl-gone", 0), mapping={
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(overlay_file),
    })

    from sever.core.contracts import PIPELINE_STAGES
    builder = CandidateBuilder(redis, bb, FFmpegRunner())
    candidate = await builder.build_candidate(job_key("job-dl-gone"), stages=PIPELINE_STAGES)
    assert candidate is not None
    assert candidate.stage == ("final_concat" if overlay_available else "download")
    assert (candidate.error_code == "ArtifactMissing") is not overlay_available

