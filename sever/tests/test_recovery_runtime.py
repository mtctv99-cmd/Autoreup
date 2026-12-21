from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import chunk_key, inflight_key, job_key, segment_key
from sever.recovery import recovery_executor
from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType, ClassifierInput, classify, get_stage_retry_budget
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.recovery.recovery_worker import RecoveryWorker
from sever.tests.test_blackboard import _FakeRedis


class _MediaProbe:
    def __init__(self, *, video: bool = True, audio: bool = True) -> None:
        self.video = video
        self.audio = audio

    async def has_video_stream(self, path: str) -> bool:
        return self.video

    async def has_audio_stream(self, path: str) -> bool:
        return self.audio


async def _register_job(redis: _FakeRedis, job_id: str = "job-1") -> None:
    # Registered descendant recovery requires an authoritative parent record.
    if not await redis.exists(job_key(job_id)):
        await redis.hset(job_key(job_id), mapping={"status": JobStatus.RUNNING.value})
    await redis.sadd("jobs:all", job_id)
    await redis.sadd("jobs:active", job_id)


def _worker(redis: _FakeRedis) -> RecoveryWorker:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    worker._redis = redis
    worker._blackboard = MagicMock()
    concrete_blackboard = BlackboardClient(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=False)
    worker._blackboard.acquire_lock = AsyncMock(side_effect=concrete_blackboard.acquire_lock)
    worker._blackboard.release_lock = AsyncMock(side_effect=concrete_blackboard.release_lock)
    worker._blackboard.enqueue_stage_item = AsyncMock(side_effect=concrete_blackboard.enqueue_stage_item)
    worker._blackboard.get_job_status = AsyncMock(side_effect=concrete_blackboard.get_job_status)
    worker._blackboard.get_job_fields = AsyncMock(side_effect=concrete_blackboard.get_job_fields)
    worker._blackboard.heal_corrupt_job_status = AsyncMock(side_effect=concrete_blackboard.heal_corrupt_job_status)
    worker._blackboard.job_is_active = AsyncMock(side_effect=concrete_blackboard.job_is_active)
    worker._blackboard.job_is_authoritative = AsyncMock(side_effect=concrete_blackboard.job_is_authoritative)
    worker._blackboard.get_chunk_fields = AsyncMock(side_effect=concrete_blackboard.get_chunk_fields)
    worker._blackboard.get_segment_fields = AsyncMock(side_effect=concrete_blackboard.get_segment_fields)
    worker._blackboard.set_job_status = AsyncMock(side_effect=concrete_blackboard.set_job_status)
    worker._blackboard.set_job_fields = AsyncMock(side_effect=concrete_blackboard.set_job_fields)
    worker._blackboard.set_chunk_fields = AsyncMock(side_effect=concrete_blackboard.set_chunk_fields)
    worker._blackboard.set_segment_fields = AsyncMock(side_effect=concrete_blackboard.set_segment_fields)
    worker._blackboard.clear_job_fields = AsyncMock(side_effect=concrete_blackboard.clear_job_fields)
    worker._blackboard.clear_chunk_fields = AsyncMock(side_effect=concrete_blackboard.clear_chunk_fields)
    worker._blackboard.clear_segment_fields = AsyncMock(side_effect=concrete_blackboard.clear_segment_fields)
    worker._blackboard.get_stage_state = AsyncMock(side_effect=concrete_blackboard.get_stage_state)
    worker._blackboard.set_stage_state = AsyncMock(side_effect=concrete_blackboard.set_stage_state)
    worker._blackboard.reset_stage_state_for_recovery = AsyncMock(side_effect=concrete_blackboard.reset_stage_state_for_recovery)
    worker._blackboard.set_job_stage_state_cas = AsyncMock(side_effect=concrete_blackboard.set_job_stage_state_cas)
    worker._blackboard.schedule_stage_recovery = AsyncMock(side_effect=concrete_blackboard.schedule_stage_recovery)
    worker._blackboard.clear_missing_queue_state = AsyncMock(side_effect=concrete_blackboard.clear_missing_queue_state)
    worker._blackboard.increment_retry_count = AsyncMock(side_effect=concrete_blackboard.increment_retry_count)
    worker._event_emitter = None
    worker._scan_interval = 30
    worker._running = False
    worker._ffmpeg = _MediaProbe()
    return worker


@pytest.mark.asyncio
async def test_scan_blackboard_skips_orphan_candidates() -> None:
    redis = _FakeRedis()
    await redis.hset(
        chunk_key("orphan-1", 0),
        mapping={"runtime_state": "failed", "current_stage": "stt", "stt_state": "failed"},
    )
    await redis.hset(
        segment_key("orphan-1", 0, 1),
        mapping={"runtime_state": "failed", "current_stage": "tts", "tts_state": "failed"},
    )
    worker = _worker(redis)

    assert await worker.scan_blackboard() == []


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_active_job_in_jobs_all() -> None:
    redis = _FakeRedis()
    await redis.sadd("jobs:all", "job-1")
    await redis.sadd("jobs:active", "job-1")
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "translate_state": StageState.FAILED.value,
            "error_code": "RuntimeError",
            "error_message": "translation_failed",
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == "job-1"
    assert candidates[0].stage == "translate"
    assert await redis.sismember("jobs:all", "job-1")


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_nonterminal_jobs_all_job_missing_from_active() -> None:
    redis = _FakeRedis()
    await redis.sadd("jobs:all", "job-1")
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "translate_state": StageState.FAILED.value,
            "error_code": "RuntimeError",
            "error_message": "translation_failed",
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == "job-1"
    assert candidates[0].stage == "translate"


@pytest.mark.asyncio
async def test_scan_blackboard_promotes_segment_missing_translation_to_job_translate(tmp_path) -> None:
    redis = _FakeRedis()
    await redis.sadd("jobs:all", "job-1")
    await redis.sadd("jobs:active", "job-1")
    clip_path = tmp_path / "seg_100.mp4"
    clip_path.write_bytes(b"clip")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "translate_state": StageState.FAILED.value,
        }
    )
    await redis.hset(
        chunk_key("job-1", 18),
        mapping={
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"text": "src", "start": 0, "end": 1}]),
        },
    )
    await redis.hset(
        segment_key("job-1", 18, 100),
        mapping={
            "video_clip_state": StageState.DONE.value,
            "video_clip_path": str(clip_path),
        },
    )
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.item_id == "job-1"
    assert candidate.stage == "translate"
    assert candidate.chunk_index is None
    assert candidate.segment_index is None


@pytest.mark.asyncio
async def test_scan_blackboard_includes_job_scope_candidate() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "runtime_state": "failed",
            "current_stage": "metadata",
            "metadata_state": "failed",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index is None
    assert candidate.segment_index is None
    assert candidate.stage == "metadata"


@pytest.mark.asyncio
async def test_scan_blackboard_skips_job_scope_candidate_with_live_inflight() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "runtime_state": RuntimeState.PROCESSING.value,
            "current_stage": "metadata",
            "metadata_state": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=True)

    assert await worker.scan_blackboard() == []
    worker._blackboard.is_inflight_valid.assert_awaited_with("metadata", "job-1")


@pytest.mark.asyncio
async def test_scan_blackboard_includes_chunk_scope_candidate() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 2)
    await redis.hset(
        key,
        mapping={
            "runtime_state": "failed",
            "current_stage": "stt",
            "stt_state": "failed",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index == 2
    assert candidate.segment_index is None
    assert candidate.stage == "stt"


@pytest.mark.asyncio
async def test_scan_blackboard_includes_segment_scope_candidate() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 2, 3)
    await redis.hset(
        key,
        mapping={
            "runtime_state": "failed",
            "current_stage": "tts",
            "tts_state": "failed",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index == 2
    assert candidate.segment_index == 3
    assert candidate.stage == "tts"


@pytest.mark.asyncio
async def test_slow_segment_does_not_discard_job_candidates_or_starve_next_segment(monkeypatch) -> None:
    redis = _FakeRedis()
    await _register_job(redis, "job-download")
    await _register_job(redis, "job-tts")
    await redis.hset(job_key("job-download"), mapping={"download_state": "running", "runtime_state": "idle"})
    slow, fast = (segment_key("job-tts", 0, index) for index in range(2))
    for key in (slow, fast):
        await redis.hset(key, mapping={"tts_state": "failed", "runtime_state": "failed", "current_stage": "tts"})
    worker = _worker(redis)
    worker._segment_scan_timeout = 0.01
    build_candidate = worker._builder.build_candidate

    async def build(key, *, stages):
        if key == slow:
            await asyncio.sleep(10)
        return await build_candidate(key, stages=stages)

    monkeypatch.setattr(worker._builder, "build_candidate", build)
    try:
        first = await asyncio.wait_for(worker.scan_blackboard(), timeout=0.5)
    except TimeoutError:
        first = []
    assert any(c.job_id == "job-download" and c.stage == "download" for c in first)
    second = await asyncio.wait_for(worker.scan_blackboard(), timeout=0.5)
    assert any(c.item_id == fast and c.stage == "tts" for c in second)


@pytest.mark.asyncio
async def test_scan_blackboard_redoes_done_tts_when_audio_file_missing(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(
        key,
        mapping={
            "tts_state": StageState.DONE.value,
            "audio_path": str(tmp_path / "missing.mp3"),
            "translated": "hello",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == key
    assert candidates[0].stage == "tts"
    assert candidates[0].runtime_state == RuntimeState.FAILED
    assert candidates[0].error_code == "ArtifactMissing"


@pytest.mark.asyncio
async def test_scan_blackboard_suppresses_downstream_artifacts_when_download_missing(tmp_path) -> None:
    redis = _FakeRedis()
    source_path = tmp_path / "missing-source.mp4"
    audio_path = tmp_path / "missing-audio.mp3"
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "download_state": StageState.DONE.value,
            "video_path": str(source_path),
        },
    )
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={
            "tts_state": StageState.DONE.value,
            "audio_path": str(audio_path),
            "translated": "hello",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == "job-1"
    assert candidates[0].stage == "download"
    assert candidates[0].error_code == "ArtifactMissing"


@pytest_asyncio.fixture
async def redis_pipeline():
    fakeredis = pytest.importorskip("fakeredis.aioredis")
    async with fakeredis.FakeRedis() as redis:
        yield redis


@pytest.mark.asyncio
async def test_scan_blackboard_finds_missing_english_overlay_with_valid_vi(tmp_path, redis_pipeline) -> None:
    redis = redis_pipeline
    await _register_job(redis)
    vi = tmp_path / "vi.mp4"
    vi.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"target_languages": '["vi", "en"]', "watermark_state": "done", "video_path": str(vi)})
    key = chunk_key("job-1", 0)
    await redis.hset(key, mapping={
        "overlay_chunk_state": "done", "overlay_chunk_path": str(vi), "translate_state:en": "done",
        "overlay_chunk_state:en": "done", "overlay_chunk_path:en": str(tmp_path / "missing.mp4"),
    })
    worker = _worker(redis)
    worker._ffmpeg = _MediaProbe()
    candidates = await worker.scan_blackboard()
    assert [(candidate.stage, candidate.language, candidate.error_code) for candidate in candidates] == [
        ("overlay_chunk:en", "en", "ArtifactMissing"),
    ]
    await recovery_executor._execute_recovery(redis, worker._blackboard, None, RecoveryAction(
        candidates[0], "rollback", "overlay_chunk:en", "artifact missing",
    ))
    assert await redis.hget(key, "overlay_chunk_state") == b"done"
    assert await redis.hget(key, "overlay_chunk_state:en") == b"retry_scheduled"
    assert json.loads(await redis.lpop("queue:overlay_chunk"))["language"] == "en"


@pytest.mark.asyncio
async def test_scan_blackboard_redoes_final_concat_when_done_final_file_missing(tmp_path) -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "final_concat_state": StageState.DONE.value,
            "final_video_path": str(tmp_path / "missing.mp4"),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == "job-1"
    assert candidates[0].stage == "final_concat"
    assert candidates[0].error_code == "ArtifactMissing"


@pytest.mark.asyncio
async def test_scan_blackboard_redoes_final_concat_when_done_final_has_no_video_stream(tmp_path) -> None:
    redis = _FakeRedis()
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"audio-only")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "final_concat_state": StageState.DONE.value,
            "final_video_path": str(final_path),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    worker._ffmpeg = _MediaProbe(video=False)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == "job-1"
    assert candidates[0].stage == "final_concat"
    assert candidates[0].runtime_state == RuntimeState.FAILED
    assert candidates[0].error_code == "ArtifactMissing"
    assert "no video stream" in candidates[0].error_message


@pytest.mark.asyncio
async def test_scan_blackboard_requeues_failed_final_concat_when_final_file_exists(tmp_path) -> None:
    redis = _FakeRedis()
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"rendered")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "final_concat_state": StageState.FAILED.value,
            "final_video_path": str(final_path),
            "error_code": "RuntimeError",
            "error_message": "Render failed",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].stage == "final_concat"
    assert candidates[0].error_code == "ArtifactPresentOnFailed"


@pytest.mark.asyncio
async def test_recovery_failed_download_with_existing_video_keeps_download_target(tmp_path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"download_state": StageState.FAILED.value, "video_path": str(video_path)})
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="download",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )

    action = await worker.refine_action_with_artifacts(worker.decide_recovery_action(candidate))

    assert action.target_stage == "download"
    assert action.action_type == "retry_same_stage"


@pytest.mark.asyncio
async def test_recovery_failed_download_missing_video_keeps_download_target(tmp_path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"download_state": StageState.FAILED.value, "video_path": str(tmp_path / "missing.mp4")})
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="download",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )

    action = await worker.refine_action_with_artifacts(worker.decide_recovery_action(candidate))

    assert action.target_stage == "download"


@pytest.mark.asyncio
async def test_recovery_final_concat_retries_same_stage_first() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="final_concat",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "retry_same_stage"
    assert action.target_stage == "final_concat"


@pytest.mark.asyncio
async def test_recovery_final_concat_rolls_back_after_retry_budget() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="final_concat",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "rollback"
    assert action.target_stage == "translate"


@pytest.mark.asyncio
async def test_recovery_final_concat_existing_final_video_targets_publish() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="final_concat",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=5,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_message="Final video already exists after overlay cleanup",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "retry_same_stage"
    assert action.target_stage == "publish"


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_count", [0, 1, 2])
async def test_recovery_translate_retries_same_stage_before_rollback(tmp_path, retry_count) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"video_path": str(video_path)})
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="translate",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=retry_count,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )

    action = await worker.refine_action_with_artifacts(worker.decide_recovery_action(candidate))

    assert action.target_stage == "translate"
    assert action.action_type == "retry_same_stage"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["translate", "translate:vi", "translate:km", "translate:th"])
@pytest.mark.parametrize("state", ["failed", "retry_scheduled"])
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("queue_state", ["none", "pending", "queued"])
@pytest.mark.parametrize("queue_contains_item", [False, True])
async def test_exhausted_ready_translation_preserves_upstream_and_cached_content(tmp_path, stage, state, deferred, queue_state, queue_contains_item) -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    artifacts = [tmp_path / name for name in ("source.mp4", "chunk.wav", "stt.jsonl", "overlay.mp4")]
    for artifact in artifacts:
        artifact.write_bytes(b"cached media or persisted content")
    original_bytes = {path: path.read_bytes() for path in artifacts}
    stage_field = "translate_state" + (":" + stage.split(":")[1] if ":" in stage and not stage.endswith(":vi") else "")
    job_fields = {
        "status": "running", "tts_state:th": "running", "num_chunks": "1", "output_dir": str(tmp_path),
        "video_path": str(artifacts[0]), "download_state": "done",
        "watermark_state": "done", "audio_chunk_state": "done",
        "translate_state": "done", "translate_state:km": "done", "translate_state:th": "done",
        "retry_count": str(get_stage_retry_budget(stage)), stage_field: state, "queue_state": queue_state,
    }
    if deferred:
        job_fields.update(recovery_deferred="true", recovery_deferred_stage=stage)
    await redis.hset(job_key("job-1"), mapping=job_fields)
    chunk_fields = {
        "stt_state": "done", "audio_segment_path": str(artifacts[1]),
        "segments": json.dumps([{"text": "source", "start": 0, "end": 1}]),
        "translated_segments": "cached vi", "translated_segments_km": "cached km",
        "translated_segments_th": "cached th", "overlay_chunk_state": "done",
        "overlay_chunk_path": str(artifacts[3]),
    }
    segment_fields = {"text": "source", "translated": "vi", "translated_km": "km", "translated_th": "th", "tts_state": "done"}
    await redis.hset(chunk_key("job-1", 0), mapping=chunk_fields)
    await redis.hset(segment_key("job-1", 0, 0), mapping=segment_fields)
    if queue_contains_item:
        await redis.rpush(f"queue:{stage}", "job-1")
    original_queues = {key: list(items) for key, items in redis._lists.items()}
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1", item_id="job-1", stage=stage, queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED, retry_count=get_stage_retry_budget(stage),
        recovery_level=0, last_success_stage="stt", chunk_index=None, segment_index=None,
        error_message="translation validation/provider failure", language=stage.partition(":")[2] or "vi",
    )
    snapshot = await worker._build_classifier_input(candidate)
    assert snapshot.readiness_ready
    decision = classify(snapshot)
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert "manual remediation required" in decision.reason
    assert decision.stage == stage
    action = recovery_executor._decision_to_action(candidate, decision)
    refined = await worker.refine_action_with_artifacts(action)
    assert refined is action
    assert refined.target_stage == stage
    await worker._execute_decision(decision, candidate)

    actual_job = await worker._blackboard.get_job_fields("job-1")
    for field, value in job_fields.items():
        if field != "status":
            assert actual_job[field] == value
    assert actual_job == job_fields
    # Repeated scans must stay parked, including an old deferred marker.
    repeated = classify(await worker._build_classifier_input(candidate))
    assert repeated.decision_type == ClassifierDecisionType.SKIP
    await worker._execute_decision(repeated, candidate)
    assert await worker._blackboard.get_job_fields("job-1") == job_fields
    assert await worker._blackboard.get_chunk_fields("job-1", 0) == chunk_fields
    assert await worker._blackboard.get_segment_fields("job-1", 0, 0) == segment_fields
    assert {path: path.read_bytes() for path in artifacts} == original_bytes
    worker._blackboard.reset_stage_state_for_recovery.assert_not_awaited()
    worker._blackboard.enqueue_stage_item.assert_not_awaited()
    worker._blackboard.schedule_stage_recovery.assert_not_awaited()
    worker._blackboard.clear_chunk_fields.assert_not_awaited()
    worker._blackboard.clear_segment_fields.assert_not_awaited()

    worker._blackboard.set_job_fields.assert_not_awaited()
    worker._blackboard.set_job_status.assert_not_awaited()
    worker._blackboard.set_chunk_fields.assert_not_awaited()
    worker._blackboard.set_segment_fields.assert_not_awaited()
    assert {key: list(items) for key, items in redis._lists.items()} == original_queues
    # A manual repair that resets the retry counter permits the normal retry.
    await redis.hset(job_key("job-1"), mapping={"retry_count": "0", "queue_state": "none"})
    await redis.lrem(f"queue:{stage}", 0, "job-1")
    repaired = classify(await worker._build_classifier_input(candidate))
    assert repaired.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    assert repaired.stage == stage


@pytest.mark.asyncio
async def test_recovery_chunk_failure_with_existing_video_targets_audio_chunk(tmp_path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    audio_path = tmp_path / "chunk.wav"
    video_path.write_bytes(b"video")
    audio_path.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"video_path": str(video_path)})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.FAILED.value, "audio_segment_path": str(audio_path)})
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
        error_message="Audio file not found",
    )

    action = await worker.refine_action_with_artifacts(worker.decide_recovery_action(candidate))

    assert action.target_stage == "watermark"


@pytest.mark.asyncio
async def test_recovery_chunk_failure_missing_video_targets_download(tmp_path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"video_path": str(tmp_path / "missing.mp4")})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.FAILED.value})
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
        error_message="Audio file not found",
    )

    action = await worker.refine_action_with_artifacts(worker.decide_recovery_action(candidate))

    assert action.target_stage == "download"


@pytest.mark.asyncio
async def test_recovery_segment_same_stage_retry_keeps_target_with_existing_video(tmp_path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    clip_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"video")
    clip_path.write_bytes(b"clip")
    await redis.hset(job_key("job-1"), mapping={"video_path": str(video_path)})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"video_clip_state": StageState.FAILED.value, "video_clip_path": str(clip_path)})
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=segment_key("job-1", 0, 1),
        stage="video_clip",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=1,
    )

    action = await worker.refine_action_with_artifacts(worker.decide_recovery_action(candidate))

    assert action.target_stage == "video_clip"


@pytest.mark.asyncio
async def test_scan_blackboard_uses_declared_recovery_state_enums() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "current_stage": "stt",
            "stt_state": "failed",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].queue_state == QueueState.NONE
    assert candidates[0].runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_scan_blackboard_logs_and_skips_invalid_recovery_state_values() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "queue_state": "",
            "runtime_state": "error",
            "current_stage": "stt",
            "stt_state": StageState.FAILED.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    with patch("sever.recovery.candidate_builder.logger") as mock_logger:
        candidates = await worker.scan_blackboard()

    assert candidates == []
    mock_logger.error.assert_called_once()
    assert "invalid recovery state" in mock_logger.error.call_args[0][0]


@pytest.mark.asyncio
async def test_scan_blackboard_skips_processing_item_with_live_inflight() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "runtime_state": "processing",
            "current_stage": "video_clip",
            "video_clip_state": "running",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=True)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_scan_blackboard_skips_job_scope_running_stage_with_worker_inflight_key() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "running",
            "current_stage": "download",
            "download_state": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(side_effect=lambda stage, item_id: item_id == "job-1")

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_queued_item_missing_from_queue() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "tts_state": StageState.FAILED.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == key
    assert candidates[0].stage == "tts"
    assert candidates[0].queue_state == QueueState.NONE
    assert candidates[0].runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_scan_blackboard_does_not_infer_segment_render_from_video_clip_only(tmp_path) -> None:
    redis = _FakeRedis()
    clip_path = tmp_path / "seg_1.mp4"
    clip_path.write_bytes(b"clip")
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": "interrupted"})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "video_clip_state": StageState.DONE.value,
            "video_clip_path": str(clip_path),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_pending_ready_segment_missing_from_queue(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value, "num_chunks": "1"})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "translated": "xin chao",
            "tts_state": StageState.PENDING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == key
    assert candidates[0].stage == "tts"
    assert candidates[0].queue_state == QueueState.NONE
    assert candidates[0].runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_pending_queue_gap_retries_same_stage_despite_existing_retry_count(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value, "num_chunks": "1"})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "retry_count": "3",
            "translated": "xin chao",
            "tts_state": StageState.PENDING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    [candidate] = await worker.scan_blackboard()
    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "retry_same_stage"
    assert action.target_stage == "tts"


@pytest.mark.asyncio
async def test_scan_blackboard_skips_recent_pending_queue_gap_to_avoid_spam(tmp_path) -> None:
    redis = _FakeRedis()
    audio_path = tmp_path / "seg_1.mp3"
    clip_path = tmp_path / "seg_1.mp4"
    audio_path.write_bytes(b"audio")
    clip_path.write_bytes(b"clip")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value})
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={
            "queue_state": QueueState.NONE.value,
            "translated": "xin chao",
            "tts_state": StageState.DONE.value,
            "audio_path": str(audio_path),
            "video_clip_state": StageState.DONE.value,
            "video_clip_path": str(clip_path),
            "segment_render_state": StageState.PENDING.value,
            "queue_gap_recovered_at": "9999999999",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    assert await worker.scan_blackboard() == []


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_retry_scheduled_item_missing_from_queue() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "current_stage": "publish",
            "publish_state": StageState.RETRY_SCHEDULED.value,
            "final_video_path": "/tmp/final.mp4",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == "job-1"
    assert candidates[0].stage == "publish"
    assert candidates[0].queue_state == QueueState.NONE
    assert candidates[0].runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_scan_blackboard_skips_queued_item_still_in_queue() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "tts_state": StageState.FAILED.value,
        },
    )
    await redis.rpush("queue:tts", json.dumps({"job_id": "job-1", "item_id": key, "chunk_index": 0, "segment_index": 1}))
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_scan_blackboard_marks_interrupted_job_running_when_work_is_already_queued() -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.INTERRUPTED.value})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "tts_state": StageState.FAILED.value,
        },
    )
    await redis.rpush(
        "queue:tts",
        json.dumps({"job_id": "job-1", "item_id": key, "chunk_index": 0, "segment_index": 1}),
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []
    assert (await redis.hget(job_key("job-1"), "status")).decode() == JobStatus.RUNNING.value


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_queued_stt_chunk_missing_audio_artifact(tmp_path) -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    missing_audio = tmp_path / "audio_chunk_0.wav"
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "stt_state": StageState.PENDING.value,
            "audio_segment_path": str(missing_audio),
        },
    )
    await redis.rpush(
        "queue:stt",
        json.dumps({"job_id": "job-1", "item_id": "job-1:chunk:0", "chunk_index": 0}),
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.item_id == "job-1"
    assert candidate.stage == "audio_chunk"
    assert candidate.runtime_state == RuntimeState.FAILED
    assert await redis.lrange("queue:stt", 0, -1) == []
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.NONE.value


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_running_job_stage_without_runtime_state() -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "translate_state": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.item_id == "job-1"
    assert candidate.job_id == "job-1"
    assert candidate.chunk_index is None
    assert candidate.stage == "translate"
    assert candidate.runtime_state == RuntimeState.PROCESSING


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_failed_stage_when_stale_runtime_state_is_idle() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "runtime_state": RuntimeState.IDLE.value,
            "queue_state": QueueState.NONE.value,
            "download_state": StageState.FAILED.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.item_id == "job-1"
    assert candidate.stage == "download"
    assert candidate.runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_running_stage_when_stale_idle_without_inflight() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "runtime_state": RuntimeState.IDLE.value,
            "queue_state": QueueState.NONE.value,
            "download_state": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    # Abandoned item: no inflight lease anywhere.
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=False)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.item_id == "job-1"
    assert candidate.stage == "download"
    assert candidate.runtime_state == RuntimeState.PROCESSING


@pytest.mark.asyncio
async def test_scan_blackboard_skips_running_stage_with_idle_when_inflight_valid() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "runtime_state": RuntimeState.IDLE.value,
            "queue_state": QueueState.NONE.value,
            "download_state": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    # Live item: a worker still owns it; recovery must not requeue underneath.
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=True)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ready_for_upload", "uploading", "uploaded", "upload_failed"])
async def test_scan_blackboard_skips_child_failures_for_upload_lifecycle_job(status: str) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"status": status})
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={
            "runtime_state": RuntimeState.FAILED.value,
            "current_stage": "segment_render",
            "segment_render_state": StageState.FAILED.value,
            "error_message": "Video clip file not found: /tmp/output/video_clips/chunk_0/seg_1.mp4",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_scan_blackboard_terminal_marker_yields_to_dependency_wait() -> None:
    """The exact legacy automatic cascade reason can still reach promotion."""
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "current_stage": "publish",
            "publish_state": StageState.RETRY_SCHEDULED.value,
            "recovery_terminal": "true",
            "recovery_terminal_stage": "publish",
            "waiting_for_dependency": "true",
            "waiting_for_job_id": "job-0",
            "recovery_terminal_reason": "dependency target job-0 reached terminal-failure (failed) - cascading terminal dependency",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert [c.stage for c in candidates] == ["publish"]


@pytest.mark.asyncio
async def test_scan_blackboard_language_lane_terminal_marker_yields_to_dependency_wait() -> None:
    """The known automatic publish cascade remains scoped to publish lanes."""
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "publish_state:th": StageState.RETRY_SCHEDULED.value,
            "recovery_terminal": "true",
            "recovery_terminal_stage": "publish:th",
            "waiting_for_dependency": "true",
            "waiting_for_job_id": "job-0",
            "recovery_terminal_reason": "dependency target job-0 reached terminal-failure (failed) - cascading terminal dependency",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert [c.stage for c in candidates] == ["publish:th"]


@pytest.mark.asyncio
async def test_scan_blackboard_skips_recovery_terminal_candidate_for_same_stage() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "current_stage": "stt",
            "stt_state": StageState.FAILED.value,
            "recovery_terminal": "true",
            "recovery_terminal_stage": "stt",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_scan_blackboard_includes_language_lane_retry_scheduled() -> None:
    """A job whose only non-terminal signal lives in a language-suffixed
    state field (``publish_state:th=retry_scheduled``) must produce a
    candidate for the ``publish:th`` lane — the builder must resolve the
    suffixed state key instead of probing a non-existent
    ``publish:th_state`` field and dropping the item as IDLE."""
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "queue_state": QueueState.NONE.value,
            "publish_state": StageState.PENDING.value,
            "publish_state:th": StageState.RETRY_SCHEDULED.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert [c.stage for c in candidates] == ["publish:th"]
    assert candidates[0].runtime_state == RuntimeState.FAILED


@pytest.mark.asyncio
async def test_scan_blackboard_recovers_stale_language_lane_segment_running() -> None:
    """A segment stuck in ``tts_state:th=running`` without a live inflight
    claim (e.g. killed by a restart) must be scanned as a stale-processing
    candidate for the ``tts:th`` lane instead of being dropped."""
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "tts_state:th": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    assert candidates[0].item_id == key
    assert candidates[0].stage == "tts:th"
    assert candidates[0].runtime_state == RuntimeState.PROCESSING


@pytest.mark.asyncio
async def test_scan_blackboard_skips_live_language_lane_segment_running() -> None:
    """A segment actively processed under a language-suffixed item_id
    (``...:segment:1:th`` claimed by the tts worker) must NOT be treated as
    stale — the inflight fallback must probe the lane's own suffix."""
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "tts_state:th": StageState.RUNNING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(
        side_effect=BlackboardClient(redis).is_inflight_valid
    )
    await redis.set(inflight_key("tts", f"{key}:th"), "1")

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
@pytest.mark.parametrize('vi_already_queued', [False, True])
async def test_scan_blackboard_recovers_language_lane_chunk_queue_gap(tmp_path, vi_already_queued) -> None:
    """A chunk whose only pending stage is a language lane
    (``overlay_chunk_state:th``) with no queue item and no inflight claim is a
    queue gap for the ``overlay_chunk:th`` lane — readiness must be probed
    against the suffixed stage, not the plain stage (which would demand the
    vi lane's artifacts and hide the gap forever)."""
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    video_chunk = tmp_path / "chunk_0.mp4"
    video_chunk.write_bytes(b"video")
    tts_audio = tmp_path / "seg_0_th.mp3"
    tts_audio.write_bytes(b"audio")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "watermark_state": StageState.DONE.value,
            "target_languages": '["th"]',
        },
    )
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "overlay_chunk_state:th": StageState.PENDING.value,
            "video_chunk_path": str(video_chunk),
            "total_segments": "1",
        },
    )
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={
            "tts_state:th": StageState.DONE.value,
            "audio_path:th": str(tts_audio),
            "tts_duration_ms:th": "1500",
        },
    )
    await _register_job(redis)
    if vi_already_queued:
        await redis.hset(job_key('job-1'), 'target_languages', '["vi", "th"]')
        await redis.hset(key, 'overlay_chunk_state', 'pending')
        await redis.rpush('queue:overlay_chunk', json.dumps({'job_id': 'job-1', 'chunk_index': 0,
                                                         'item_id': key + ':vi', 'language': 'vi'}))
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert [c.stage for c in candidates] == ["overlay_chunk:th"]
    assert candidates[0].runtime_state == RuntimeState.FAILED
    assert candidates[0].error_code == "QueueGap"


@pytest.mark.asyncio
async def test_scan_blackboard_job_queue_gap_missing_language_field(tmp_path) -> None:
    """A th-only job whose job hash has NO ``final_concat_state:th`` field at
    all (pre-seeding job) while every chunk overlay is done must still be
    detected as a ``final_concat:th`` queue gap — a missing non-vi field on a
    language-capable stage counts as pending and readiness decides."""
    redis = _FakeRedis()
    video_chunk = tmp_path / "chunk_0.mp4"
    video_chunk.write_bytes(b"video")
    overlay_chunk = tmp_path / "chunk_0_th.mp4"
    overlay_chunk.write_bytes(b"overlaid")
    tts_audio = tmp_path / "seg_0_th.mp3"
    tts_audio.write_bytes(b"audio")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "queue_state": QueueState.NONE.value,
            # translate_state:th / final_concat_state:th deliberately absent —
            # same missing-field class as final_concat_state:th.
            "target_languages": '["th"]',
            "num_chunks": "1",
        },
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "queue_state": QueueState.NONE.value,
            "overlay_chunk_state:th": StageState.DONE.value,
            "video_chunk_path": str(video_chunk),
            "overlay_chunk_path:th": str(overlay_chunk),
            "total_segments": "1",
        },
    )
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={
            "tts_state:th": StageState.DONE.value,
            "audio_path:th": str(tts_audio),
            "tts_duration_ms:th": "1500",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert [c.stage for c in candidates] == ["final_concat:th"]
    assert candidates[0].error_code == "QueueGap"


@pytest.mark.asyncio
async def test_execute_recovery_terminal_failure_marks_candidate_non_recoverable() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "runtime_state": RuntimeState.FAILED.value,
            "current_stage": "stt",
            "stt_state": StageState.FAILED.value,
            "retry_count": "3",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="terminal_failure",
        target_stage="stt",
        reason="stt retry budget exhausted",
    )

    await worker.execute_recovery(action)

    assert (await redis.hget(key, "stt_state")).decode() == StageState.FAILED.value
    assert (await redis.hget(key, "runtime_state")).decode() == RuntimeState.FAILED.value
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.NONE.value
    assert (await redis.hget(key, "recovery_terminal")).decode() == "true"
    assert (await redis.hget(key, "recovery_terminal_stage")).decode() == "stt"
    assert (await redis.hget(key, "recovery_terminal_reason")).decode() == "stt retry budget exhausted"
    assert await worker.scan_blackboard() == []


@pytest.mark.asyncio
async def test_scan_blackboard_clears_stale_queued_state_when_queue_item_missing(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    audio_path = tmp_path / "seg_1.mp3"
    clip_path = tmp_path / "seg_1.mp4"
    audio_path.write_bytes(b"audio")
    clip_path.write_bytes(b"clip")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "runtime_state": RuntimeState.FAILED.value,
            "segment_render_state": StageState.PENDING.value,
            "tts_state": StageState.DONE.value,
            "audio_path": str(audio_path),
            "video_clip_state": StageState.DONE.value,
            "video_clip_path": str(clip_path),
            "translated": "hello",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.NONE.value


@pytest.mark.asyncio
async def test_execute_recovery_requeues_retry_scheduled_item_missing_from_queue(tmp_path) -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"video")
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "current_stage": "publish",
            "publish_state": StageState.RETRY_SCHEDULED.value,
            "final_concat_state": StageState.DONE.value,
            "final_video_path": str(final_video),
            "target_channels": json.dumps(["youtube"]),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()
    assert len(candidates) == 1

    action = RecoveryAction(
        candidate=candidates[0],
        action_type="retry_same_stage",
        target_stage="publish",
        reason="missing queue item",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:publish", 0, -1)]
    assert len(queued) == 1
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job-1:vi", "language": "vi"}
    assert (await redis.hget(key, "publish_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_execute_recovery_enqueues_json_payload_matching_scope(tmp_path) -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(key, mapping={"queue_state": "none", "stt_state": StageState.FAILED.value, "audio_segment_path": str(audio_path)})
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="stt",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:stt", 0, -1)]
    assert queued == [{
        "job_id": "job-1",
        "item_id": "job:job-1:chunk:0",
        "chunk_index": 0,
    }]
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    assert (await redis.hget(key, "stt_state")).decode() == StageState.RETRY_SCHEDULED.value


@pytest.mark.asyncio
async def test_execute_recovery_marks_interrupted_job_running_when_requeued(tmp_path) -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.INTERRUPTED.value})
    await redis.hset(key, mapping={"queue_state": "none", "stt_state": StageState.FAILED.value, "audio_segment_path": str(audio_path)})
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="stt",
        reason="test",
    )

    await worker.execute_recovery(action)

    assert (await redis.hget(job_key("job-1"), "status")).decode() == JobStatus.RUNNING.value


@pytest.mark.asyncio
async def test_scan_blackboard_promotes_missing_audio_artifact_to_audio_chunk(tmp_path) -> None:
    redis = _FakeRedis()
    missing_audio = tmp_path / "missing.wav"
    key = chunk_key("job-1", 2)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(
        key,
        mapping={
            "stt_state": StageState.FAILED.value,
            "audio_segment_path": str(missing_audio),
            "error_message": f"Audio file not found: {missing_audio}",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.stage == "audio_chunk"
    assert candidate.item_id == "job-1"
    assert candidate.chunk_index is None
    assert candidate.segment_index is None


@pytest.mark.asyncio
async def test_execute_recovery_refuses_profile_expired_without_replacement(tmp_path) -> None:
    redis = _FakeRedis()
    key = job_key("job-1")
    await redis.hset(
        key,
        mapping={
            "status": JobStatus.RUNNING.value,
            "metadata_state": StageState.FAILED.value,
            "video_url": "https://example.test/video",
            "profile_id": "123",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="metadata",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_code="BilibiliProfileExpiredError",
    )
    action = RecoveryAction(candidate=candidate, action_type="retry_same_stage", target_stage="metadata", reason="expired profile")

    with patch("sever.services.bilibili_service.BilibiliService") as service_cls:
        service_cls.return_value.mark_failed = AsyncMock()
        service_cls.return_value.get_account_for_task = AsyncMock(return_value=None)
        with pytest.raises(RuntimeError, match="no healthy Bilibili profile"):
            await worker.execute_recovery(action)

    assert await redis.lrange("queue:metadata", 0, -1) == []
    assert (await redis.hget(key, "queue_state") or b"none").decode() == QueueState.NONE.value


@pytest.mark.asyncio
async def test_execute_recovery_skips_stale_done_state_without_requeue(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value, "num_chunks": "1"})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "runtime_state": RuntimeState.FAILED.value,
            "tts_state": StageState.DONE.value,
            "audio_path": str(audio),
            "translated": "hello",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="tts",
        queue_state=QueueState.QUEUED,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=1,
    )
    action = RecoveryAction(candidate=candidate, action_type="retry_same_stage", target_stage="tts", reason="stale candidate")

    await worker.execute_recovery(action)

    assert await redis.lrange("queue:tts", 0, -1) == []
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.NONE.value
    assert await redis.hget(key, "runtime_state") is None


@pytest.mark.asyncio
async def test_execute_recovery_rolls_missing_audio_back_to_job_audio_chunk_scope(tmp_path) -> None:
    redis = _FakeRedis()
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    video = output_dir / "source.mp4"
    video.write_bytes(b"video")
    chunk_scope_key = chunk_key("job-1", 2)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "download_state": StageState.DONE.value,
            "audio_chunk_state": StageState.DONE.value,
            "video_path": str(video),
            "output_dir": str(output_dir),
        },
    )
    await redis.hset(
        chunk_scope_key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "stt_state": StageState.FAILED.value,
            "audio_segment_path": str(output_dir / "audio_chunk_2.wav"),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="audio_chunk",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=1,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="rollback",
        target_stage="audio_chunk",
        reason="STT audio artifact missing; regenerate audio chunks",
    )

    await worker.execute_recovery(action)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:audio_chunk", 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]
    assert (await redis.hget(job_key("job-1"), "audio_chunk_state")).decode() == StageState.PENDING.value
    assert (await redis.hget(job_key("job-1"), "queue_state")).decode() == QueueState.QUEUED.value
    assert (await redis.hget(chunk_scope_key, "queue_state")).decode() == QueueState.NONE.value


@pytest.mark.asyncio
async def test_scan_blackboard_removes_terminal_queued_item_without_failed_stage() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    payload = {"job_id": "job-1", "item_id": key, "chunk_index": 0}
    await redis.rpush("queue:stt", json.dumps(payload, sort_keys=True))
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "runtime_state": RuntimeState.FAILED.value,
            "stt_state": StageState.PENDING.value,
            "recovery_terminal": "true",
            "recovery_terminal_stage": "stt",
            "recovery_terminal_reason": "stt exhausted",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    assert await worker.scan_blackboard() == []

    assert await redis.lrange("queue:stt", 0, -1) == []
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.NONE.value


@pytest.mark.asyncio
async def test_execute_recovery_removes_terminal_item_from_queue() -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    payload = {"job_id": "job-1", "item_id": key, "chunk_index": 0}
    await redis.rpush("queue:stt", json.dumps(payload, sort_keys=True))
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.QUEUED.value,
            "runtime_state": RuntimeState.FAILED.value,
            "stt_state": StageState.FAILED.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="stt",
        queue_state=QueueState.QUEUED,
        runtime_state=RuntimeState.FAILED,
        retry_count=4,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )

    await worker._mark_candidate_terminal_failure(candidate, "stt exhausted")

    assert await redis.lrange("queue:stt", 0, -1) == []
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.NONE.value
    assert (await redis.hget(key, "recovery_terminal")).decode() == "true"


@pytest.mark.asyncio
async def test_execute_recovery_resets_rollback_target_stage_to_pending(tmp_path) -> None:
    redis = _FakeRedis()
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "queue_state": "none",
            "download_state": StageState.DONE.value,
            "video_url": "https://example.test/video",
            "output_dir": str(output_dir),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=job_key("job-1"),
        stage="audio_chunk",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_message="Error opening input file /tmp/output/video.mp4. Error opening input files: No such file or directory",
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="rollback",
        target_stage="download",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:download", 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]
    assert (await redis.hget(job_key("job-1"), "download_state")).decode() == StageState.PENDING.value


@pytest.mark.asyncio
async def test_execute_recovery_requeues_base_tts_state_as_vi_when_th_is_first_target(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "output_dir": str(tmp_path),
            "target_languages": json.dumps(["th", "vi"]),
            "translate_state": StageState.DONE.value,
            "num_chunks": "1",
        },
    )
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "translated": "xin chao",
            "tts_state": StageState.PENDING.value,
            "tts_state:th": StageState.DONE.value,
            "audio_path:th": str(tmp_path / "thai.mp3"),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=1,
    )

    await worker.execute_recovery(RecoveryAction(candidate, "retry_same_stage", "tts", "queue gap"))

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert queued == [{
        "job_id": "job-1",
        "item_id": "job:job-1:chunk:0:segment:1:vi",
        "chunk_index": 0,
        "segment_index": 1,
        "language": "vi",
    }]
    assert (await redis.hget(key, "tts_state:th")).decode() == StageState.DONE.value
    assert (await redis.hget(key, "audio_path:th")).decode() == str(tmp_path / "thai.mp3")


@pytest.mark.asyncio
async def test_execute_recovery_marks_queue_gap_cooldown_on_requeue(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value, "num_chunks": "1"})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(
        key,
        mapping={
            "queue_state": QueueState.NONE.value,
            "translated": "xin chao",
            "tts_state": StageState.PENDING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=1,
    )

    await worker.execute_recovery(RecoveryAction(candidate, "retry_same_stage", "tts", "queue gap"))

    queued = [item.decode() for item in await redis.lrange("queue:tts", 0, -1)]
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job:job-1:chunk:0:segment:1:vi", "chunk_index": 0, "segment_index": 1, "language": "vi"}
    assert (await redis.hget(key, "queue_state")).decode() == QueueState.QUEUED.value
    assert float((await redis.hget(key, "queue_gap_recovered_at")).decode()) > 0


@pytest.mark.asyncio
async def test_execute_recovery_increments_retry_count_on_scope_key(tmp_path) -> None:
    redis = _FakeRedis()
    key = chunk_key("job-1", 0)
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(key, mapping={"queue_state": "none", "stt_state": StageState.FAILED.value, "audio_segment_path": str(audio_path)})
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="stt",
        reason="test",
    )

    await worker.execute_recovery(action)

    assert (await redis.hget(key, "retry_count")).decode() == "1"
    assert (await redis.hget(key, "retry_count_current_stage")).decode() == "1"


@pytest.mark.asyncio
async def test_execute_recovery_can_rollback_segment_failure_to_chunk_stage() -> None:
    redis = _FakeRedis()
    chunk_scope_key = chunk_key("job-1", 0)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "num_chunks": "1"})
    await redis.hset(
        chunk_scope_key,
        mapping={
            "queue_state": "none",
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"index": 3, "text": "hello", "start": 0, "end": 1}]),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=segment_key("job-1", 0, 3),
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=3,
        error_message="Empty translated text for job job-1 segment 0:3",
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="rollback",
        target_stage="translate",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:translate", 0, -1)]
    assert json.loads(queued[0]) == {
        "job_id": "job-1",
        "item_id": "job-1",
    }
    assert (await redis.hget(job_key("job-1"), "translate_state")).decode() == StageState.PENDING.value
    assert (await redis.hget(job_key("job-1"), "queue_state")).decode() == QueueState.QUEUED.value
    assert (await redis.hget(job_key("job-1"), "retry_count")).decode() == "4"
    assert await redis.hget(segment_key("job-1", 0, 3), "queue_state") is None


@pytest.mark.asyncio
async def test_classifier_snapshot_rolls_tts_missing_text_back_to_translate(tmp_path) -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "num_chunks": "1", "translate_state": StageState.DONE.value},
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"index": 3, "text": "hello", "start": 0, "end": 1}]),
        },
    )
    scope_key = segment_key("job-1", 0, 3)
    await redis.hset(
        scope_key,
        mapping={
            "tts_state": StageState.FAILED.value,
            "error_code": "ValueError",
            "error_message": "Empty translated text for job job-1 segment 0:3",
        },
    )
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=scope_key,
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=3,
    )

    clf_input = await worker._build_classifier_input(candidate)
    decision = classify(clf_input)

    assert clf_input.readiness_missing == ("translated",)
    assert decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE
    assert decision.rollback_target == "translate"

    await worker._execute_decision(decision, candidate)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:translate", 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]
    assert (await redis.hget(job_key("job-1"), "translate_state")).decode() == StageState.PENDING.value


@pytest.mark.asyncio
async def test_classifier_snapshot_does_not_rollback_tts_segment_with_text(tmp_path) -> None:
    """A TTS segment that already has translated text — while the job-level
    translate_state is still not done (in-progress translate run) — must be
    requeued to tts, never rolled back to job-scoped translate."""
    redis = _FakeRedis()
    await _register_job(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "num_chunks": "1"},
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"index": 3, "text": "hello", "start": 0, "end": 1}]),
        },
    )
    await redis.hset(
        segment_key("job-1", 0, 3),
        mapping={"tts_state": StageState.FAILED.value, "translated": "xin chào"},
    )
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=segment_key("job-1", 0, 3),
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=3,
    )

    clf_input = await worker._build_classifier_input(candidate)
    decision = classify(clf_input)

    assert clf_input.has_translated_text is True
    assert clf_input.readiness_ready is True
    assert "translate_state" not in clf_input.readiness_missing
    assert decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE

    await worker._execute_decision(decision, candidate)

    assert await redis.lrange("queue:translate", 0, -1) == []
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert queued and queued[0]["item_id"] == segment_key("job-1", 0, 3) + ":vi"
    assert (await redis.hget(job_key("job-1"), "translate_state")) is None


@pytest.mark.asyncio
async def test_execute_recovery_updates_chunk_queue_state_on_scope_key(tmp_path) -> None:
    redis = _FakeRedis()
    scope_key = chunk_key("job-1", 2)
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(scope_key, mapping={"queue_state": "none", "stt_state": StageState.FAILED.value, "audio_segment_path": str(audio_path)})
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1:chunk:2",
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=2,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="stt",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:stt", 0, -1)]
    assert json.loads(queued[0])["item_id"] == "job:job-1:chunk:2"
    assert (await redis.hget(scope_key, "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_execute_recovery_defers_final_concat_until_fully_ready(tmp_path) -> None:
    redis = _FakeRedis()
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    key = segment_key("job-1", 0, 0)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "output_dir": str(tmp_path),
            "video_path": str(video),
            "total_chunks": "1",
            "final_concat_state": StageState.FAILED.value,
        },
    )
    await redis.hset(chunk_key("job-1", 0), mapping={"overlay_chunk_state": StageState.DONE.value, "overlay_chunk_path": str(tmp_path / "missing.mp4")})
    await redis.hset(key, mapping={"tts_state": StageState.DONE.value, "audio_path": str(tmp_path / "missing.mp3")})
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="final_concat",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )
    action = RecoveryAction(candidate=candidate, action_type="retry_same_stage", target_stage="final_concat", reason="test")

    await worker.execute_recovery(action)

    assert await redis.lrange("queue:final_concat", 0, -1) == []
    assert (await redis.hget(job_key("job-1"), "queue_state")).decode() == QueueState.NONE.value
    assert (await redis.hget(job_key("job-1"), "recovery_deferred")).decode() == "true"
    assert (await redis.hget(job_key("job-1"), "recovery_deferred_stage")).decode() == "final_concat"
    assert "overlay_chunk_path" in (await redis.hget(job_key("job-1"), "recovery_deferred_reason")).decode()
    assert await redis.get("retry:attempt:job-1") is None
    assert (await redis.hget(job_key("job-1"), "final_concat_state")).decode() == StageState.FAILED.value


@pytest.mark.asyncio
async def test_execute_recovery_deferred_retry_does_not_increment_attempt_repeatedly(tmp_path) -> None:
    redis = _FakeRedis()
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={"status": JobStatus.RUNNING.value, "video_path": str(video), "total_chunks": "1"},
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1", item_id="job-1", stage="final_concat",
        queue_state=QueueState.NONE, runtime_state=RuntimeState.FAILED,
        retry_count=0, recovery_level=0, last_success_stage=None,
        chunk_index=None, segment_index=None,
    )
    action = RecoveryAction(candidate, "retry_same_stage", "final_concat", "not ready")

    await worker.execute_recovery(action)
    await worker.execute_recovery(action)

    assert await redis.get("retry:attempt:job-1") is None
    assert await redis.lrange("queue:final_concat", 0, -1) == []


@pytest.mark.asyncio
async def test_execute_recovery_rollback_enqueue_failure_preserves_stage_state(tmp_path) -> None:
    redis = _FakeRedis()
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "download_state": StageState.DONE.value,
            "video_path": str(video),
            "video_url": "https://example.test/video",
            "output_dir": str(tmp_path),
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    worker._blackboard.enqueue_stage_item.side_effect = RuntimeError("enqueue failed")
    candidate = RecoveryCandidate(
        job_id="job-1", item_id="job-1", stage="audio_chunk",
        queue_state=QueueState.NONE, runtime_state=RuntimeState.FAILED,
        retry_count=2, recovery_level=0, last_success_stage=None,
        chunk_index=None, segment_index=None,
    )
    action = RecoveryAction(candidate, "rollback", "download", "test")

    with pytest.raises(RuntimeError, match="enqueue failed"):
        await worker.execute_recovery(action)

    assert (await redis.hget(job_key("job-1"), "download_state")).decode() == StageState.DONE.value
    assert (await redis.hget(job_key("job-1"), "video_path")).decode() == str(video)
    assert await redis.hget(job_key("job-1"), "retry_count") is None
    assert await redis.lrange("queue:download", 0, -1) == []


@pytest.mark.asyncio
async def test_execute_recovery_enqueues_final_concat_when_ready(tmp_path) -> None:
    redis = _FakeRedis()
    video = tmp_path / "source.mp4"
    audio = tmp_path / "seg.mp3"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    key = segment_key("job-1", 0, 0)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "output_dir": str(tmp_path),
            "video_path": str(video),
            "total_chunks": "1",
            "queue_state": QueueState.NONE.value,
            "recovery_deferred": "true",
            "recovery_deferred_stage": "final_concat",
            "recovery_deferred_reason": "audio_path",
            "final_concat_state": StageState.FAILED.value,
        },
    )
    await redis.hset(chunk_key("job-1", 0), mapping={"overlay_chunk_state": StageState.DONE.value, "overlay_chunk_path": str(video)})
    await redis.hset(key, mapping={"tts_state": StageState.DONE.value, "audio_path": str(audio), "tts_duration_ms": "1000"})
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="final_concat",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )
    action = RecoveryAction(candidate=candidate, action_type="retry_same_stage", target_stage="final_concat", reason="test")

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:final_concat", 0, -1)]
    assert len(queued) == 1
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job-1:vi", "language": "vi"}
    assert (await redis.hget(job_key("job-1"), "queue_state")).decode() == QueueState.QUEUED.value
    assert await redis.hget(job_key("job-1"), "recovery_deferred") is None
    assert await redis.hget(job_key("job-1"), "recovery_deferred_stage") is None
    assert await redis.hget(job_key("job-1"), "recovery_deferred_reason") is None


@pytest.mark.asyncio
async def test_execute_recovery_redoes_done_missing_tts_artifact(tmp_path) -> None:
    redis = _FakeRedis()
    key = segment_key("job-1", 0, 1)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value, "num_chunks": "1"})
    await redis.hset(chunk_key("job-1", 0), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(
        key,
        mapping={
            "tts_state": StageState.DONE.value,
            "segment_render_state": StageState.PENDING.value,
            "audio_path": str(tmp_path / "missing.mp3"),
            "translated": "hello",
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=key,
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=1,
        error_code="ArtifactMissing",
        error_message="tts_state=done but audio_path missing",
    )

    action = RecoveryAction(candidate, "rollback", "tts", "redo missing tts artifact")
    await worker.execute_recovery(action)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job:job-1:chunk:0:segment:1:vi", "chunk_index": 0, "segment_index": 1, "language": "vi"}]
    assert (await redis.hget(key, "tts_state")).decode() == StageState.RETRY_SCHEDULED.value
    assert await redis.hget(key, "audio_path") is None


@pytest.mark.asyncio
async def test_execute_recovery_resets_done_audio_chunk_for_job_level_resume(tmp_path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "source.mp4"
    video_path.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": JobStatus.RUNNING.value,
            "video_path": str(video_path),
            "output_dir": str(tmp_path),
            "audio_chunk_state": StageState.DONE.value,
            "merge_state": StageState.PENDING.value,
            "publish_state": StageState.PENDING.value,
        },
    )
    await _register_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="translate",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="audio_chunk",
        reason="artifact-aware job resume",
    )

    await worker.execute_recovery(action)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:audio_chunk", 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]
    assert (await redis.hget(job_key("job-1"), "audio_chunk_state")).decode() == StageState.PENDING.value


def test_chunk_scope_recovery_does_not_rollback_to_segment_stage() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="translate",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=4,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "rollback"
    assert action.target_stage == "audio_chunk"


def test_publish_order_wait_retries_publish_without_rollback() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=job_key("job-1"),
        stage="publish",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_message="Earlier series episode is not ready for upload",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "retry_same_stage"
    assert action.target_stage == "publish"


def test_existing_final_video_retries_publish_without_rebuilding_temp_segments() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=job_key("job-1"),
        stage="final_concat",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=4,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_message="Final video already exists after overlay cleanup",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "retry_same_stage"
    assert action.target_stage == "publish"



def test_tts_empty_translated_text_rolls_back_to_translate() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=segment_key("job-1", 0, 3),
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=3,
        error_message="Empty translated text for job job-1 segment 0:3",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "rollback"
    assert action.target_stage == "translate"


def test_audio_chunk_missing_source_video_rolls_back_to_download() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=job_key("job-1"),
        stage="audio_chunk",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_message="Error opening input file /tmp/output/video.mp4. Error opening input files: No such file or directory",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "rollback"
    assert action.target_stage == "download"


def test_stt_missing_audio_artifact_rolls_back_to_audio_chunk() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
        error_message="Audio file not found: /tmp/output/audio_chunk_0.wav",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "rollback"
    assert action.target_stage == "audio_chunk"


def test_stt_runtime_failure_retries_same_stage_within_budget() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=1,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
        error_message="No module named 'torchaudio'",
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "retry_same_stage"
    assert action.target_stage == "stt"


def test_translate_runtime_failure_parks_after_same_stage_budget() -> None:
    candidate = RecoveryCandidate(
        job_id="job-1", item_id="job-1", stage="translate", queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED, retry_count=get_stage_retry_budget("translate"),
        recovery_level=0, last_success_stage="stt", chunk_index=None, segment_index=None,
    )
    decision = classify(ClassifierInput(
        job_id="job-1", item_id="job-1", stage="translate", scope="job",
        job_status="running", stage_state="failed", readiness_ready=True,
        retry_count=candidate.retry_count,
    ))
    action = recovery_executor._decision_to_action(candidate, decision)
    assert decision.decision_type == ClassifierDecisionType.SKIP
    assert "manual remediation required" in decision.reason
    assert action.reason.startswith("skip:")
    assert action.target_stage == "translate"


def test_stt_runtime_failure_terminals_after_same_stage_budget() -> None:
    worker = RecoveryWorker.__new__(RecoveryWorker)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=chunk_key("job-1", 0),
        stage="stt",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=4,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=None,
    )

    action = worker.decide_recovery_action(candidate)

    assert action.action_type == "terminal_failure"
    assert action.target_stage == "stt"


@pytest.mark.asyncio
async def test_execute_recovery_updates_segment_queue_state_on_scope_key(tmp_path) -> None:
    redis = _FakeRedis()
    scope_key = segment_key("job-1", 1, 3)
    await redis.hset(job_key("job-1"), mapping={"status": JobStatus.RUNNING.value, "output_dir": str(tmp_path), "translate_state": StageState.DONE.value, "num_chunks": "2"})
    await redis.hset(chunk_key("job-1", 1), mapping={"stt_state": StageState.DONE.value, "segments": "[]"})
    await redis.hset(scope_key, mapping={"queue_state": "none", "tts_state": StageState.FAILED.value, "translated": "hello"})
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1:chunk:1:segment:3",
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=1,
        segment_index=3,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="tts",
        reason="test",
    )

    await worker.execute_recovery(action)

    queued = [item.decode() for item in await redis.lrange("queue:tts", 0, -1)]
    assert json.loads(queued[0])["item_id"] == "job:job-1:chunk:1:segment:3:vi"
    assert json.loads(queued[0]).get("language") is not None
    assert (await redis.hget(scope_key, "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_execute_recovery_updates_job_queue_state_on_scope_key() -> None:
    redis = _FakeRedis()
    scope_key = job_key("job-1")
    await redis.hset(scope_key, mapping={"queue_state": "none", "metadata_state": StageState.FAILED.value, "video_url": "https://example.test/video"})
    await _register_job(redis)
    worker = _worker(redis)

    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="metadata",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )
    action = RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage="metadata",
        reason="test",
    )

    await worker.execute_recovery(action)

    assert (await redis.hget(scope_key, "queue_state")).decode() == QueueState.QUEUED.value

@pytest.mark.asyncio
async def test_promote_from_dependency_clears_waiting_and_requeues_publish() -> None:
    """Recovery promotes a publish-waiting job once the target episode is uploaded."""
    redis = _FakeRedis()
    await redis.hset(
        job_key("episode-2"),
        mapping={
            "status": "completed",
            "publish_state": "retry_scheduled",
            "waiting_for_dependency": "true",
            "waiting_for_reason": "series_order",
            "waiting_for_job_id": "episode-1",
            "waiting_for_episode": "1",
            "waiting_since": "2026-05-29T00:00:00+00:00",
        },
    )
    await redis.hset(
        job_key("episode-1"),
        mapping={"status": "uploaded"},
    )
    await _register_job(redis, "episode-2")
    await _register_job(redis, "episode-1")

    worker = _worker(redis)
    # Wire the CAS helpers + audit/blackboard methods needed by promote handler.
    concrete = BlackboardClient(redis)
    worker._blackboard.set_job_stage_state_cas = AsyncMock(side_effect=concrete.set_job_stage_state_cas)

    candidate = RecoveryCandidate(
        job_id="episode-2",
        item_id="episode-2",
        stage="publish",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.IDLE,
        retry_count=0,
        recovery_level=0,
        last_success_stage="final_concat",
        chunk_index=None,
        segment_index=None,
    )

    decision = ClassifierDecision(
        ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY,
        "publish",
        "dependency target episode-1 reached terminal-success (uploaded) — promoting publish",
    )

    await worker._promote_from_dependency(candidate, decision)

    stored = await redis.hgetall(job_key("episode-2"))
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:publish", 0, -1)]
    assert queued == [{"job_id": "episode-2", "item_id": "episode-2:vi", "language": "vi"}]
    assert b"waiting_for_dependency" not in stored
    assert b"waiting_for_reason" not in stored
    assert b"waiting_for_job_id" not in stored
    assert b"waiting_for_episode" not in stored
    assert b"waiting_since" not in stored
    # The stage stays at retry_scheduled — only retry_scheduled→running is
    # valid out of retry_scheduled, and the worker performs that CAS on dequeue.
    assert stored[b"publish_state"] == b"retry_scheduled"

@pytest.mark.asyncio
async def test_promote_from_dependency_skips_when_state_diverged() -> None:
    """If publish_state is no longer retry_scheduled, the promote skips silently."""
    redis = _FakeRedis()
    await redis.hset(
        job_key("episode-2"),
        mapping={
            "status": "completed",
            "publish_state": "running",  # not retry_scheduled — CAS should miss
            "waiting_for_dependency": "true",
            "waiting_for_job_id": "episode-1",
        },
    )
    await _register_job(redis, "episode-2")

    worker = _worker(redis)
    concrete = BlackboardClient(redis)
    worker._blackboard.set_job_stage_state_cas = AsyncMock(side_effect=concrete.set_job_stage_state_cas)

    candidate = RecoveryCandidate(
        job_id="episode-2",
        item_id="episode-2",
        stage="publish",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.IDLE,
        retry_count=0,
        recovery_level=0,
        last_success_stage="final_concat",
        chunk_index=None,
        segment_index=None,
    )

    decision = ClassifierDecision(
        ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY,
        "publish",
        "dependency satisfied",
    )

    await worker._promote_from_dependency(candidate, decision)

    queued = await redis.lrange("queue:publish", 0, -1)
    stored = await redis.hgetall(job_key("episode-2"))
    # publish_state untouched; nothing enqueued; waiting fields still cleared
    # so a future cycle does not loop forever.
    assert queued == []
    assert stored.get(b"publish_state") == b"running"
    assert b"waiting_for_dependency" not in stored


# ---------------------------------------------------------------------------
# Self-heal: corrupt job status must not strand the job in an infinite loop
# ---------------------------------------------------------------------------


async def _seed_corrupt_done_upload_job(redis: _FakeRedis, job_id: str = "job-corrupt") -> None:
    """Seed a job whose status was corrupted to the StageState value "done".

    This reproduces the production incident: a reup-video job finished the
    pipeline and was queued for upload, but its job ``status`` field carried
    the invalid value ``"done"`` (a StageState, not a JobStatus). Because
    ``get_job_status`` cannot parse it, the job looked permanently
    non-terminal and recovery requeued ``publish`` forever.
    """
    await redis.sadd("jobs:all", job_id)
    await redis.sadd("jobs:active", job_id)
    await redis.hset(
        job_key(job_id),
        mapping={
            "status": "done",  # corrupt: StageState value in JobStatus field
            "download_state": StageState.DONE.value,
            "final_concat_state": StageState.DONE.value,
            "publish_state": StageState.DONE.value,
            "final_video_path": "/out/final.mp4",
            "queued_for_upload": "true",
            "published_dirs": json.dumps(["data/upload_queue/ch/pending/job_final"]),
            "upload_error": "Browser profile is busy",
        },
    )


@pytest.mark.asyncio
async def test_job_is_terminal_heals_corrupt_done_status_to_ready_for_upload() -> None:
    """A corrupt 'done' status on an upload-queued job is healed, not looped.

    The job already finished the pipeline (publish_state=done, final video
    present, queued_for_upload=true), so the correct terminal status is
    ready_for_upload — the upload_queue worker owns it from here. Recovery
    must repair the status and report the job as terminal so it stops
    requeueing publish.
    """
    redis = _FakeRedis()
    await _seed_corrupt_done_upload_job(redis)
    worker = _worker(redis)

    is_terminal = await worker._job_is_terminal("job-corrupt")

    assert is_terminal is True
    healed = await redis.hget(job_key("job-corrupt"), "status")
    assert healed.decode() == JobStatus.READY_FOR_UPLOAD.value
    # Healed terminal status leaves the active set so scans stop seeing it.
    assert not await redis.sismember("jobs:active", "job-corrupt")


@pytest.mark.asyncio
async def test_scan_blackboard_does_not_requeue_corrupt_done_upload_job() -> None:
    """End-to-end: a corrupt-status upload job yields no recovery candidates.

    This is the loop-breaker assertion — the scan that previously produced a
    publish requeue candidate every cycle must now produce nothing once the
    status is healed to a terminal value.
    """
    redis = _FakeRedis()
    await _seed_corrupt_done_upload_job(redis)
    worker = _worker(redis)

    candidates = await worker.scan_blackboard()

    assert candidates == []


@pytest.mark.asyncio
async def test_job_is_terminal_heals_unrecoverable_corrupt_status_to_failed() -> None:
    """A corrupt status with no completed pipeline is healed to failed.

    When the artifacts do not justify ready_for_upload (no final video, not
    queued for upload), recovery cannot safely resurrect the job, so it heals
    the status to the terminal ``failed`` value rather than looping forever.
    """
    redis = _FakeRedis()
    await redis.sadd("jobs:all", "job-bad")
    await redis.sadd("jobs:active", "job-bad")
    await redis.hset(
        job_key("job-bad"),
        mapping={
            "status": "garbage-status",
            "download_state": StageState.FAILED.value,
        },
    )
    worker = _worker(redis)

    is_terminal = await worker._job_is_terminal("job-bad")

    assert is_terminal is True
    healed = await redis.hget(job_key("job-bad"), "status")
    assert healed.decode() == JobStatus.FAILED.value


@pytest.mark.asyncio
async def test_job_is_terminal_leaves_valid_nonterminal_status_untouched() -> None:
    """A valid running status must not be altered by the heal path."""
    redis = _FakeRedis()
    await _register_job(redis, "job-running")
    await redis.hset(
        job_key("job-running"),
        mapping={"status": JobStatus.RUNNING.value},
    )
    worker = _worker(redis)

    is_terminal = await worker._job_is_terminal("job-running")

    assert is_terminal is False
    raw = await redis.hget(job_key("job-running"), "status")
    assert raw.decode() == JobStatus.RUNNING.value



# ------------------------------------------------------------------
# Self-heal: re-emit tts items for already-persisted translations
# ------------------------------------------------------------------


async def _seed_translated_job(
    redis: _FakeRedis,
    job_id: str = "job-1",
    *,
    chunk_index: int = 0,
    tts_states: dict[int, str] | None = None,
    translated_blob: list | None = None,
    target_languages: str = '["vi"]',
    artifacts_dir: Path | None = None,
) -> list[dict]:
    """Seed a job whose translate output persisted but tts items were lost."""
    segments = [
        {"index": 0, "text": "hello", "start": 0.0, "end": 1.0},
        {"index": 1, "text": "world", "start": 1.0, "end": 2.0},
    ]
    blob = translated_blob if translated_blob is not None else [
        {
            "index": seg["index"],
            "text": seg["text"],
            "translated": f"xin chao {seg['index']}",
            "start": seg["start"],
            "end": seg["end"],
            "tier": "high",
            "language": "vi",
        }
        for seg in segments
    ]
    chunk_fields = {
        "stt_state": StageState.PENDING.value,
        "translate_state": StageState.PENDING.value,
        "segments": json.dumps(segments),
        "translated_segments": json.dumps(blob),
        "translated_segments_count": str(len(blob)),
    }
    if target_languages != '["vi"]':
        th = json.loads(target_languages)[1]
        chunk_fields[f"translated_segments:{th}"] = json.dumps(blob)
        chunk_fields[f"translate_state:{th}"] = StageState.PENDING.value
    job_fields = {
        "status": JobStatus.RUNNING.value,
        "num_chunks": "1",
        "translate_state": StageState.DONE.value,
        "target_languages": target_languages,
    }
    if artifacts_dir is not None:
        video = artifacts_dir / "source.mp4"
        video.write_bytes(b"video")
        job_fields["video_path"] = str(video)
        job_fields["output_dir"] = str(artifacts_dir)
    await redis.hset(job_key(job_id), mapping=job_fields)
    await redis.hset(chunk_key(job_id, chunk_index), mapping=chunk_fields)
    for seg in segments:
        fields = {"translated": f"xin chao {seg['index']}", "text": seg["text"]}
        state = (tts_states or {}).get(seg["index"])
        if state is not None:
            fields["tts_state"] = state
        await redis.hset(segment_key(job_id, chunk_index, seg["index"]), mapping=fields)
    return blob


def _translate_rollback_action(job_id: str = "job-1") -> RecoveryAction:
    candidate = RecoveryCandidate(
        job_id=job_id,
        item_id=job_id,
        stage="translate",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=4,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
        error_message="translation_failed",
    )
    return RecoveryAction(
        candidate=candidate,
        action_type="rollback",
        target_stage="audio_chunk",
        reason="test",
    )


@pytest.mark.asyncio
async def test_rollback_translate_self_heals_by_reemitting_tts_segments(tmp_path) -> None:
    """Rollback translate→audio_chunk with persisted translated_segments must
    re-prime queue:tts instead of deadlocking with tts_state=pending and an
    empty queue (production incident)."""
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis, artifacts_dir=tmp_path)
    worker = _worker(redis)

    await worker.execute_recovery(_translate_rollback_action())

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert queued == [
        {
            "job_id": "job-1",
            "item_id": f"job:job-1:chunk:0:segment:{si}:vi",
            "chunk_index": 0,
            "segment_index": si,
            "language": "vi",
        }
        for si in (0, 1)
    ]
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state")).decode() == StageState.DONE.value
    assert (await redis.hget(job_key("job-1"), "tts_state")).decode() == StageState.RUNNING.value
    # Segment state is seeded/kept pending — the tts worker owns the CAS to done.
    assert (await redis.hget(segment_key("job-1", 0, 0), "tts_state")).decode() == StageState.PENDING.value
    # The rollback itself still proceeds as before.
    assert (await redis.hget(job_key("job-1"), "audio_chunk_state")).decode() == StageState.PENDING.value
    assert (await redis.hget(job_key("job-1"), "queue_state")).decode() == QueueState.QUEUED.value


@pytest.mark.asyncio
async def test_rollback_translate_self_heal_writes_audit_trail(tmp_path) -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis, artifacts_dir=tmp_path)
    worker = _worker(redis)

    await worker.execute_recovery(_translate_rollback_action())

    audit_raw = await redis.lrange("job:job-1:audit", 0, -1)
    decisions = [json.loads(item.decode())["decision"] for item in audit_raw]
    assert "heal_reemit_tts" in decisions


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_is_idempotent_when_run_twice() -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    blackboard = BlackboardClient(redis)

    first = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")
    second = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert first == 2
    assert second == 0
    queued = await redis.lrange("queue:tts", 0, -1)
    assert len(queued) == 2


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_emits_only_none_and_pending_states() -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(
        redis,
        tts_states={0: StageState.RUNNING.value},
    )
    # Segment 1 keeps tts_state absent (None) — the black-hole state.
    await redis.hdel(segment_key("job-1", 0, 1), "tts_state")
    blackboard = BlackboardClient(redis)

    emitted = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert emitted == 1
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert [item["segment_index"] for item in queued] == [1]
    # None-state segments are seeded pending before emission (never emitted stateless).
    assert (await redis.hget(segment_key("job-1", 0, 1), "tts_state")).decode() == StageState.PENDING.value
    assert (await redis.hget(segment_key("job-1", 0, 0), "tts_state")).decode() == StageState.RUNNING.value


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_recovers_retry_scheduled_without_audio() -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(
        redis,
        tts_states={
            0: StageState.RETRY_SCHEDULED.value,
            1: StageState.RETRY_SCHEDULED.value,
        },
    )
    blackboard = BlackboardClient(redis)

    emitted = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert emitted == 2
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert {item["segment_index"] for item in queued} == {0, 1}


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_seeds_missing_translated_text_from_blob() -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    await redis.hdel(segment_key("job-1", 0, 1), "translated")
    blackboard = BlackboardClient(redis)

    emitted = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert emitted == 2
    seeded = await redis.hget(segment_key("job-1", 0, 1), "translated")
    assert seeded.decode() == "xin chao 1"


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_skips_stale_blob_length_mismatch() -> None:
    """A blob that no longer matches the chunk's stt segments (re-chunk) must
    not be emitted by index — the stale-translation guard."""
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis, translated_blob=[{"index": 0, "translated": "xin chao 0"}])
    blackboard = BlackboardClient(redis)

    emitted = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert emitted == 0
    assert await redis.lrange("queue:tts", 0, -1) == []
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state")).decode() == StageState.PENDING.value


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_noops_without_translated_segments() -> None:
    """No persisted data → no behavior change (rollback/defer as before)."""
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    await redis.hdel(chunk_key("job-1", 0), "translated_segments", "translated_segments_count")
    worker = _worker(redis)

    await worker.execute_recovery(_translate_rollback_action())

    assert await redis.lrange("queue:tts", 0, -1) == []
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state")).decode() == StageState.PENDING.value
    assert await redis.hget(job_key("job-1"), "tts_state") is None


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_backs_off_when_translate_queued() -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    await redis.rpush("queue:translate", json.dumps({"job_id": "job-1", "item_id": "job-1"}))
    blackboard = BlackboardClient(redis)

    emitted = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert emitted == 0
    assert await redis.lrange("queue:tts", 0, -1) == []


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_backs_off_when_translate_inflight() -> None:
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    worker = _worker(redis)
    worker._blackboard.is_inflight_valid = AsyncMock(return_value=True)

    await worker.execute_recovery(_translate_rollback_action())

    assert await redis.lrange("queue:tts", 0, -1) == []
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state")).decode() == StageState.PENDING.value


@pytest.mark.asyncio
async def test_rollback_tts_to_translate_does_not_self_heal() -> None:
    """Segment-scope tts→translate rollback keeps its re-translation semantics."""
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id=segment_key("job-1", 0, 0),
        stage="tts",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=3,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=0,
        segment_index=0,
        error_message="Empty translated text for job job-1 segment 0:0",
    )

    await worker.execute_recovery(
        RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage="translate",
            reason="test",
        )
    )

    assert await redis.lrange("queue:tts", 0, -1) == []
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state")).decode() == StageState.PENDING.value


@pytest.mark.asyncio
async def test_defer_translate_self_heals_by_reemitting_tts_segments() -> None:
    """The classifier defer loop ('deferred item for stage translate still not
    ready') must self-heal persisted segments out of the deadlock."""
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis)
    worker = _worker(redis)
    candidate = RecoveryCandidate(
        job_id="job-1",
        item_id="job-1",
        stage="translate",
        queue_state=QueueState.NONE,
        runtime_state=RuntimeState.FAILED,
        retry_count=0,
        recovery_level=0,
        last_success_stage=None,
        chunk_index=None,
        segment_index=None,
    )
    decision = ClassifierDecision(
        ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
        "translate",
        "deferred item for stage translate still not ready — defer",
    )

    await worker._execute_decision(decision, candidate)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert [item["segment_index"] for item in queued] == [0, 1]
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state")).decode() == StageState.DONE.value
    # The deferred marker is preserved — readiness stays owned by the classifier.
    assert (await redis.hget(job_key("job-1"), "recovery_deferred")).decode() == "true"


@pytest.mark.asyncio
async def test_reemit_missing_tts_segments_emits_per_language_lane() -> None:
    """Non-vi lanes emit their own item ids and seed tts_state:{lang}."""
    redis = _FakeRedis()
    await _register_job(redis)
    await _seed_translated_job(redis, target_languages='["vi","th"]')
    blackboard = BlackboardClient(redis)

    emitted = await recovery_executor._reemit_missing_tts_segments(redis, blackboard, "job-1")

    assert emitted == 4
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert sorted(item["item_id"] for item in queued) == [
        "job:job-1:chunk:0:segment:0:th",
        "job:job-1:chunk:0:segment:0:vi",
        "job:job-1:chunk:0:segment:1:th",
        "job:job-1:chunk:0:segment:1:vi",
    ]
    assert (await redis.hget(segment_key("job-1", 0, 0), "tts_state:th")).decode() == StageState.PENDING.value
    assert (await redis.hget(chunk_key("job-1", 0), "translate_state:th")).decode() == StageState.DONE.value
