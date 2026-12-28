"""Recovery must see unfinished language siblings while another upload runs."""

import json
import subprocess
from unittest.mock import AsyncMock
import pytest

from sever.config.static import resolve_ffmpeg_path
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import JOB_STAGES
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus
from sever.core.keys import chunk_key, inflight_key, job_key, segment_key
from sever.recovery.candidate_builder import CandidateBuilder
from sever.recovery.classifier import ClassifierDecisionType, ClassifierInput, classify
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
from sever.recovery.recovery_worker import RecoveryWorker
from sever.tests.test_blackboard import _FakeRedis


async def _scenario(tmp_path, *, status="uploading", active=False):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.sadd("jobs:all", "siblings")
    # Keep an unrelated active job so the real scan's nonempty-set filters run.
    await redis.sadd("jobs:active", "other")
    if active:
        await redis.sadd("jobs:active", "siblings")
    video = tmp_path / "final.mp4"
    subprocess.run([resolve_ffmpeg_path(), "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:d=0.1",
                    "-c:v", "libx264", str(video)], check=True, capture_output=True)
    fields = {
        "status": status,
        "target_languages": '["vi", "km"]',
        "final_concat_state": "done",
        "final_concat_state:km": "done",
        "final_video_path": str(video),
        "final_video_path:km": str(video),
        "publish_state": "done",
        "publish_state:km": "pending",
    }
    await redis.hset(job_key("siblings"), mapping=fields)
    return redis, bb, fields


@pytest.mark.asyncio
async def test_recovery_worker_requeues_only_expired_lease_when_startup_resume_is_disabled(monkeypatch):
    from sever.api.app import _is_startup_resume_enabled

    monkeypatch.setenv("SEVER_STARTUP_RESUME", "false")
    assert not _is_startup_resume_enabled()

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    for job_id, status in (("interrupted", "running"), ("still-live", "running"), ("complete", "completed")):
        await redis.sadd("jobs:all", job_id)
        await redis.sadd("jobs:active", job_id)
        await redis.hset(job_key(job_id), mapping={
            "status": status,
            "current_stage": "download",
            "download_state": "running",
            "runtime_state": "processing",
            "queue_state": "none",
            "source_url": "https://example.test/source.mp4",
            "output_dir": "/tmp/recovery-test",
        })

    await redis.set(inflight_key("download", "interrupted"), "old-worker", ex=0)
    await redis.set(inflight_key("download", "still-live"), "live-worker", ex=180)

    worker = RecoveryWorker(redis, bb, None)
    candidates = await worker.scan_blackboard()

    assert [(candidate.job_id, candidate.stage) for candidate in candidates] == [
        ("interrupted", "download"),
    ]
    candidate = candidates[0]
    decision = classify(await worker._build_classifier_input(candidate))
    await worker._execute_decision(decision, candidate)

    queued = [json.loads(raw) for raw in await redis.lrange("queue:download", 0, -1)]
    assert [item["job_id"] for item in queued] == ["interrupted"]
    assert await redis.lrange("queue:metadata", 0, -1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("missing_lane_field", [False, True])
async def test_normal_scan_finds_only_km_publish_gap(tmp_path, active, missing_lane_field):
    redis, bb, fields = await _scenario(tmp_path, active=active)
    if missing_lane_field:
        await redis.hdel(job_key("siblings"), "publish_state:km")
    worker = RecoveryWorker(redis, bb, None)

    candidates = await worker.scan_blackboard()

    assert [(c.stage, c.language, c.error_code) for c in candidates] == [
        ("publish:km", "km", "QueueGap")
    ]
    assert await redis.hgetall(job_key("siblings")) == {
        k.encode(): v.encode() for k, v in fields.items()
        if not (missing_lane_field and k == "publish_state:km")
    }
    assert JobStatus.UPLOADING in TERMINAL_JOB_STATUSES


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["final_concat:km", "publish:km"])
@pytest.mark.parametrize("active", [False, True])
async def test_explicit_failed_sibling_survives_both_early_gates(tmp_path, stage, active):
    redis, bb, _ = await _scenario(tmp_path, active=active)
    base, lang = stage.split(":")
    await redis.hset(job_key("siblings"), mapping={
        "current_stage": stage, f"{base}_state:{lang}": "failed",
    })
    candidate = await CandidateBuilder(redis, bb, None).build_candidate(
        job_key("siblings"), stages=JOB_STAGES
    )
    assert candidate is not None
    assert candidate.stage == stage


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(s.value for s in TERMINAL_JOB_STATUSES if s != JobStatus.UPLOADING))
@pytest.mark.parametrize("active", [False, True])
async def test_other_terminal_jobs_remain_blocked(tmp_path, status, active):
    redis, bb, _ = await _scenario(tmp_path, status=status, active=active)
    assert await RecoveryWorker(redis, bb, None).scan_blackboard() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["job_init", "metadata", "download", "watermark", "audio_chunk", "stt", "translate", "tts", "overlay_chunk"])
async def test_uploading_upstream_failures_are_not_recovered_or_mutated(tmp_path, stage):
    redis, bb, _ = await _scenario(tmp_path, active=True)
    key = job_key("siblings")
    if stage in {"stt", "translate", "overlay_chunk"}:
        key = chunk_key("siblings", 0)
    elif stage == "tts":
        key = segment_key("siblings", 0, 0)
    await redis.hset(key, mapping={"current_stage": stage, f"{stage}_state": "failed", "queue_state": "queued"})
    before = await redis.hgetall(key)
    builder = CandidateBuilder(redis, bb, None)
    assert await builder.build_candidate(key, stages=(stage,)) is None
    assert await redis.hgetall(key) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["done", "queued", "inflight", "cooldown", "not_ready"])
async def test_uploading_publish_gap_preserves_existing_guards(tmp_path, guard):
    redis, bb, _ = await _scenario(tmp_path)
    if guard == "done":
        await redis.hset(job_key("siblings"), mapping={"publish_state:km": "done"})
    elif guard == "queued":
        await redis.rpush("queue:publish", json.dumps({"job_id": "siblings", "language": "km"}))
        await redis.hset(job_key("siblings"), mapping={"queue_state": "queued"})
    elif guard == "inflight":
        await redis.set(inflight_key("publish", "siblings:km"), "worker", ex=60)
    elif guard == "cooldown":
        await redis.hset(job_key("siblings"), mapping={"queue_gap_recovered_at": "9999999999"})
    else:
        await redis.hset(job_key("siblings"), mapping={"final_video_path:km": str(tmp_path / "missing.mp4")})
    candidates = await RecoveryWorker(redis, bb, None).scan_blackboard()
    if guard == "not_ready":
        assert [(candidate.stage, candidate.error_code) for candidate in candidates] == [("final_concat:km", "ArtifactMissing")]
    else:
        assert candidates == []


@pytest.mark.asyncio
async def test_uploading_final_gap_waits_for_language_specific_readiness(tmp_path):
    redis, bb, fields = await _scenario(tmp_path)
    await redis.hset(job_key("siblings"), mapping={
        "final_concat_state:km": "pending", "num_chunks": "1",
    })
    await redis.hset(chunk_key("siblings", 0), mapping={
        "overlay_chunk_state:km": "pending",
        "overlay_chunk_path:km": fields["final_video_path:km"],
    })
    worker = RecoveryWorker(redis, bb, None)
    assert await worker.scan_blackboard() == []
    await redis.hset(chunk_key("siblings", 0), mapping={"overlay_chunk_state:km": "done"})
    assert [(c.stage, c.error_code) for c in await worker.scan_blackboard()] == [
        ("final_concat:km", "QueueGap")
    ]


@pytest.mark.asyncio
async def test_uploading_does_not_fall_back_to_ready_upstream_gap(tmp_path):
    redis, bb, _ = await _scenario(tmp_path)
    await redis.hset(job_key("siblings"), mapping={
        "publish_state:km": "done", "metadata_state": "pending",
        "url": "https://example.test/video",
    })
    assert await RecoveryWorker(redis, bb, None).scan_blackboard() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_stage", ["download", "translate:km", "overlay_chunk:vi"])
async def test_uploading_upstream_terminal_marker_does_not_mutate_queue_state(tmp_path, terminal_stage):
    redis, bb, _ = await _scenario(tmp_path)
    await redis.hset(job_key("siblings"), mapping={
        "recovery_terminal": "true", "recovery_terminal_stage": terminal_stage,
        "queue_state": "queued",
    })
    before = await redis.hgetall(job_key("siblings"))
    assert await RecoveryWorker(redis, bb, None).scan_blackboard() == []
    assert await redis.hgetall(job_key("siblings")) == before


@pytest.mark.parametrize("override", [
    {"error_code": None}, {"stage_state": "unknown"},
    {"inflight_valid": True}, {"queue_contains_item": True},
    {"queue_state": "queued"}, {"readiness_ready": False},
])
def test_missing_uploading_gap_normalization_requires_clear_evidence(override):
    fields = dict(
        job_id="siblings", item_id="siblings", stage="publish:km", scope="job",
        job_status="uploading", stage_state=None, readiness_ready=True,
        error_code="QueueGap",
    )
    fields.update(override)
    assert classify(ClassifierInput(**fields)).decision_type != ClassifierDecisionType.REQUEUE_SAME_STAGE


@pytest.mark.asyncio
async def test_running_jobs_keep_upstream_recovery(tmp_path):
    redis, bb, _ = await _scenario(tmp_path, status="running")
    await redis.hset(job_key("siblings"), mapping={"current_stage": "metadata", "metadata_state": "failed"})
    candidate = await CandidateBuilder(redis, bb, None).build_candidate(job_key("siblings"), stages=JOB_STAGES)
    assert candidate is not None
    assert candidate.stage == "metadata"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["publish", "final_concat"])
@pytest.mark.parametrize("missing_lane_field", [False, True])
async def test_normal_recovery_chain_schedules_km_once_and_preserves_vi(tmp_path, stage, missing_lane_field):
    redis, bb, fields = await _scenario(tmp_path)
    if stage == "final_concat":
        await redis.hset(job_key("siblings"), mapping={
            "final_concat_state:km": "pending", "num_chunks": "1",
        })
        await redis.hset(chunk_key("siblings", 0), mapping={
            "overlay_chunk_state:km": "done", "overlay_chunk_path:km": fields["final_video_path:km"],
        })
    if missing_lane_field:
        await redis.hdel(job_key("siblings"), f"{stage}_state:km")
    bb.schedule_stage_recovery = AsyncMock(wraps=bb.schedule_stage_recovery)
    worker = RecoveryWorker(redis, bb, None)
    await redis.hset(job_key("siblings"), mapping={"metadata_state": "done", "download_state": "done"})
    candidates = await worker.scan_blackboard()
    assert [c.stage for c in candidates] == [f"{stage}:km"]
    candidate = candidates[0]
    decision = classify(await worker._build_classifier_input(candidate))
    assert decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    await worker._execute_decision(decision, candidate)
    # Replaying the same decision exercises executor dedup as well as scanning.
    await worker._execute_decision(decision, candidate)

    queued = [json.loads(raw) for raw in await redis.lrange(f"queue:{stage}", 0, -1)]
    assert len(queued) == 1
    assert queued[0]["job_id"] == "siblings"
    assert queued[0]["language"] == "km"
    bb.schedule_stage_recovery.assert_awaited()
    assert all(call.args[1] == f"{stage}:km" for call in bb.schedule_stage_recovery.await_args_list)
    after = await bb.get_job_fields("siblings")
    assert after[f"{stage}_state:km"] == "retry_scheduled"
    assert after["queue_state"] == "queued"
    assert after["status"] == "uploading"
    assert after["metadata_state"] == after["download_state"] == "done"
    for field in ("publish_state", "final_concat_state", "final_video_path", "final_video_path:km"):
        assert after[field] == fields[field]
    assert await worker.scan_blackboard() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["lease", "completed", "lane_done"])
@pytest.mark.parametrize("missing_lane_field", [False, True])
async def test_missing_publish_gap_atomic_commit_rejects_concurrent_changes(tmp_path, race, missing_lane_field):
    redis, bb, _ = await _scenario(tmp_path)
    if missing_lane_field:
        await redis.hdel(job_key("siblings"), "publish_state:km")
    worker = RecoveryWorker(redis, bb, None)
    candidate = (await worker.scan_blackboard())[0]
    decision = classify(await worker._build_classifier_input(candidate))
    original_schedule = bb.schedule_stage_recovery

    async def race_before_commit(*args, **kwargs):
        if race == "lease":
            await redis.set(inflight_key("publish", "siblings:km"), "live-worker", ex=60)
        elif race == "completed":
            await redis.hset(job_key("siblings"), mapping={"status": "completed"})
        else:
            await redis.hset(job_key("siblings"), mapping={"publish_state:km": "done"})
        return await original_schedule(*args, **kwargs)

    bb.schedule_stage_recovery = AsyncMock(side_effect=race_before_commit)
    await worker._execute_decision(decision, candidate)
    bb.schedule_stage_recovery.assert_awaited_once()
    assert await redis.lrange("queue:publish", 0, -1) == []
    after = await bb.get_job_fields("siblings")
    assert after.get("publish_state:km") == (
        "done" if race == "lane_done" else (None if missing_lane_field else "pending")
    )
    assert after["publish_state"] == "done"
    assert "queue_state" not in after


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(s.value for s in TERMINAL_JOB_STATUSES if s != JobStatus.UPLOADING))
@pytest.mark.parametrize("missing_lane_field", [False, True])
async def test_uploading_publish_becomes_terminal_before_execute_without_queue_write(tmp_path, status, missing_lane_field):
    redis, bb, _ = await _scenario(tmp_path)
    if missing_lane_field:
        await redis.hdel(job_key("siblings"), "publish_state:km")
    worker = RecoveryWorker(redis, bb, None)
    candidate = (await worker.scan_blackboard())[0]
    decision = classify(await worker._build_classifier_input(candidate))
    await redis.hset(job_key("siblings"), mapping={"status": status})
    before = await redis.hgetall(job_key("siblings"))
    await worker._execute_decision(decision, candidate)
    assert await redis.lrange("queue:publish", 0, -1) == []
    assert await redis.hgetall(job_key("siblings")) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("status,stage,scope", [
    ("uploading", "metadata", "job"),
    ("uploading", "overlay_chunk:km", "chunk"),
    *[(s.value, "publish:km", "job") for s in TERMINAL_JOB_STATUSES if s != JobStatus.UPLOADING],
])
async def test_blocked_classification_execution_leaves_job_and_queue_untouched(tmp_path, status, stage, scope):
    redis, bb, _ = await _scenario(tmp_path, status=status)
    before = await redis.hgetall(job_key("siblings"))
    candidate = RecoveryCandidate(
        job_id="siblings", item_id="siblings", stage=stage,
        queue_state=QueueState.NONE, runtime_state=RuntimeState.FAILED,
        retry_count=0, recovery_level=0, last_success_stage=None,
        chunk_index=0 if scope == "chunk" else None, segment_index=None,
    )
    decision = classify(ClassifierInput(
        job_id="siblings", item_id="siblings", stage=stage, scope=scope,
        job_status=status, stage_state="failed", readiness_ready=True,
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP
    await RecoveryWorker(redis, bb, None)._execute_decision(decision, candidate)
    assert await redis.hgetall(job_key("siblings")) == before
    assert await redis.lrange("queue:publish", 0, -1) == []
    assert await redis.lrange("queue:final_concat", 0, -1) == []


@pytest.mark.parametrize("stage,scope", [("metadata", "job"), ("overlay_chunk:km", "chunk"), ("publish:km", "chunk"), ("final_concat:km", "segment")])
def test_classifier_cannot_bypass_uploading_scope_and_upstream_guards(stage, scope):
    decision = classify(ClassifierInput(
        job_id="siblings", item_id="siblings", stage=stage, scope=scope,
        job_status="uploading", stage_state="failed", readiness_ready=True,
    ))
    assert decision.decision_type == ClassifierDecisionType.SKIP


@pytest.mark.parametrize("stage", ["publish", "final_concat", "publish:km", "final_concat:km"])
def test_classifier_uploading_sibling_never_rolls_upstream(stage):
    decision = classify(ClassifierInput(
        job_id="siblings", item_id="siblings", stage=stage, scope="job",
        job_status="uploading", stage_state="failed", readiness_ready=True,
        retry_count=10000,
    ))
    target = decision.rollback_target or decision.stage
    assert target.partition(":")[0] in {"final_concat", "publish"}
