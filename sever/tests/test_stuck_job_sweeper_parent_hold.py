from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import inflight_key, job_key, lang_field
from sever.recovery import stuck_job_sweeper as sweep
from sever.tests.test_blackboard import _FakeRedis


def _blackboard(parent):
    return SimpleNamespace(
        get_job_fields=AsyncMock(return_value=parent),
        get_job_status=AsyncMock(return_value=JobStatus.READY_FOR_UPLOAD),
        set_job_fields=AsyncMock(), set_job_status=AsyncMock(),
        job_is_active=AsyncMock(return_value=False), add_job_to_active=AsyncMock(),
        reactivate_job_for_retry=AsyncMock(), enqueue_stage_item=AsyncMock(),
        schedule_stage_recovery=AsyncMock(return_value=True),
    )


def _unchanged(bb):
    for name in ("set_job_fields", "set_job_status", "add_job_to_active",
                 "reactivate_job_for_retry", "enqueue_stage_item", "schedule_stage_recovery"):
        getattr(bb, name).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["running", "upload", "bridge", "enqueue"])
@pytest.mark.parametrize("failure", ["held", "missing", "read_error"])
async def test_sweeper_direct_paths_fail_closed_before_any_mutation(tmp_path, path, failure):
    bb = _blackboard({"status": "running", "recovery_terminal": "true"})
    if failure == "missing":
        bb.get_job_fields.return_value = {}
    elif failure == "read_error":
        bb.get_job_fields.side_effect = ConnectionError("test-only")
    stale = {"status": "running", "target_languages": '["vi"]',
             "final_concat_state": "done", "publish_state": "pending"}
    if path == "running":
        assert await sweep._reconcile_running(bb, "held", stale, allow_requeue=True) == "skipped"
    elif path == "upload":
        assert await sweep._reconcile_upload(bb, "held", stale, tmp_path, allow_requeue=True) == "skipped"
    elif path == "bridge":
        assert not await sweep._bridge_to_uploaded(bb, "held")
    else:
        assert await sweep._enqueue(bb, "queue:publish", {"job_id": "held"}) is None
    _unchanged(bb)


@pytest.mark.asyncio
async def test_sweep_excludes_held_parent_before_lock_or_reactivation(tmp_path):
    bb = _blackboard({"status": "running", "recovery_terminal": "true"})
    bb.get_all_job_ids = AsyncMock(return_value=["held"])
    bb.redis_client = SimpleNamespace(llen=AsyncMock(return_value=0), set=AsyncMock(return_value=True))
    counts = await sweep.reconcile_stuck_jobs(bb, upload_queue_base=tmp_path)
    assert counts["scanned"] == 1 and counts["jobs"] == 0
    bb.redis_client.set.assert_not_awaited()
    _unchanged(bb)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["running", "upload"])
async def test_nonheld_publish_requeue_still_works(tmp_path, monkeypatch, path):
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"final")
    parent = {
        "status": "running",
        "target_languages": '["vi"]',
        "upload_state": "queued",
        "final_concat_state": "done",
        "final_video_path": str(final_path),
    }
    bb = _blackboard(parent)
    monkeypatch.setattr(sweep, "missing_final_concat_languages", lambda fields: [])
    monkeypatch.setattr(sweep, "missing_publish_languages", lambda fields: ["vi"])
    if path == "running":
        result = await sweep._reconcile_running(bb, "normal", parent, allow_requeue=True)
    else:
        result = await sweep._reconcile_upload(bb, "normal", parent, tmp_path, allow_requeue=True)
    assert result == "requeued"
    bb.schedule_stage_recovery.assert_awaited_once_with(
        "normal", "publish", None,
        payload={"job_id": "normal", "item_id": "normal:vi", "language": "vi"},
        expected_fields={"final_concat_state": "done", "final_video_path": str(final_path)},
        automatic_parent=True,
    )
    bb.set_job_fields.assert_not_awaited()
    bb.enqueue_stage_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_hold_arriving_after_scan_blocks_publish_state_and_enqueue(tmp_path, monkeypatch):
    bb = _blackboard({"status": "running"})
    bb.job_is_active.return_value = True
    bb.get_job_fields.side_effect = [{"status": "running"}, {"status": "running", "recovery_terminal": "true"}]
    monkeypatch.setattr(sweep, "missing_final_concat_languages", lambda fields: [])
    monkeypatch.setattr(sweep, "missing_publish_languages", lambda fields: ["vi"])
    assert await sweep._reconcile_running(bb, "held", {}, allow_requeue=True) == "skipped"
    _unchanged(bb)


@pytest.mark.asyncio
async def test_ready_vietnamese_publish_is_not_blocked_by_unfinished_english(tmp_path, monkeypatch):
    vi_path = tmp_path / "vi.mp4"
    vi_path.write_bytes(b"final")
    parent = {
        "status": "running",
        "target_languages": '["vi", "en"]',
        "final_concat_state": "done",
        "final_video_path": str(vi_path),
        "final_concat_state:en": "done",
        "publish_state": "pending",
        "publish_state:en": "pending",
    }
    bb = _blackboard(parent)
    bb.job_is_active.return_value = True
    monkeypatch.setattr(sweep, "missing_final_concat_languages", lambda fields: [])
    monkeypatch.setattr(sweep, "missing_publish_languages", lambda fields: ["vi", "en"])

    result = await sweep._reconcile_running(bb, "multi", parent, allow_requeue=True)

    assert result == "requeued"
    bb.schedule_stage_recovery.assert_awaited_once_with(
        "multi", "publish", StageState.PENDING,
        payload={"job_id": "multi", "item_id": "multi:vi", "language": "vi"},
        expected_fields={"final_concat_state": "done", "final_video_path": str(vi_path)},
        automatic_parent=True,
    )
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()


async def _ready_publish_blackboard(tmp_path, language="vi"):
    final_path = tmp_path / f"{language}.mp4"
    final_path.write_bytes(b"final")
    parent = {
        "status": "running",
        "target_languages": json.dumps([language]),
        lang_field("final_concat_state", language): "done",
        lang_field("final_video_path", language): str(final_path),
        lang_field("publish_state", language): "pending",
    }
    redis = _FakeRedis()
    await redis.hset(job_key("race"), mapping=parent)
    bb = BlackboardClient(redis)
    for name in ("enqueue_stage_item", "set_job_fields", "schedule_stage_recovery"):
        setattr(bb, name, AsyncMock(wraps=getattr(bb, name)))
    return redis, bb, parent


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("worker_state", [StageState.RUNNING, StageState.DONE])
async def test_worker_claim_after_publish_enqueue_is_never_regressed(tmp_path, language, worker_state):
    redis, bb, _ = await _ready_publish_blackboard(tmp_path, language)
    stage = "publish" if language == "vi" else f"publish:{language}"
    state_at_claim = []

    def claim_after_commit(original):
        async def commit_and_claim(*args, **kwargs):
            result = await original(*args, **kwargs)
            if result:
                queued = await redis.lrange("queue:publish", 0, -1)
                assert len(queued) == 1
                state_at_claim.append(await bb.get_stage_state("race", stage))
                await redis.lrem("queue:publish", 0, queued[0])
                if worker_state == StageState.RUNNING:
                    await redis.set(inflight_key("publish", f"race:{language}"), "worker")
                await redis.hset(
                    job_key("race"),
                    mapping={lang_field("publish_state", language): worker_state.value},
                )
            return result
        return commit_and_claim

    # The old enqueue path and the atomic recovery path expose the same worker
    # interleaving: claim immediately when a queue row becomes visible.
    bb._enqueue_dedup = claim_after_commit(bb._enqueue_dedup)
    bb._recovery_schedule = claim_after_commit(bb._recovery_schedule)

    assert await sweep._enqueue_ready_publishes(bb, "race", [language])

    assert await bb.get_stage_state("race", stage) == worker_state
    assert state_at_claim == [StageState.RETRY_SCHEDULED]
    assert await redis.lrange("queue:publish", 0, -1) == []
    bb.schedule_stage_recovery.assert_awaited_once()
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("state", ["running", "done", "skipped", "invalid"])
async def test_owned_or_terminal_publish_state_is_not_recovered(tmp_path, language, state):
    redis, bb, _ = await _ready_publish_blackboard(tmp_path, language)
    await redis.hset(job_key("race"), mapping={lang_field("publish_state", language): state})
    before = await bb.get_job_fields("race")

    assert not await sweep._enqueue_ready_publishes(bb, "race", [language])

    assert await bb.get_job_fields("race") == before
    assert await redis.lrange("queue:publish", 0, -1) == []
    bb.schedule_stage_recovery.assert_not_awaited()
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("state", [None, "pending", "failed", "retry_scheduled"])
async def test_publish_recovery_cas_preserves_active_sibling_lane(tmp_path, language, state):
    redis, bb, parent = await _ready_publish_blackboard(tmp_path, language)
    state_field = lang_field("publish_state", language)
    if state is None:
        await redis.hdel(job_key("race"), state_field)
    else:
        await redis.hset(job_key("race"), mapping={state_field: state})
    sibling = "en" if language == "vi" else "vi"
    await redis.hset(job_key("race"), mapping={
        "target_languages": '["vi", "en"]',
        lang_field("final_concat_state", sibling): "running",
        lang_field("final_video_path", sibling): str(tmp_path / "unfinished.mp4"),
        lang_field("publish_state", sibling): "running",
        "runtime_state": "processing",
        "error_code": "SiblingInProgress",
    })
    sibling_payload = {"job_id": "race", "item_id": f"race:{sibling}", "language": sibling}
    sibling_raw = json.dumps(sibling_payload, sort_keys=True)
    await redis.rpush("queue:publish", sibling_raw)
    sibling_alias = "race" if sibling == "vi" else f"race:{sibling}"
    await redis.set(inflight_key("publish", sibling_alias), "sibling-worker")
    before = await bb.get_job_fields("race")

    assert await sweep._enqueue_ready_publishes(bb, "race", [language])

    stage = "publish" if language == "vi" else f"publish:{language}"
    payload = {"job_id": "race", "item_id": f"race:{language}", "language": language}
    bb.schedule_stage_recovery.assert_awaited_once_with(
        "race", stage, StageState(state) if state else None,
        payload=payload,
        expected_fields={
            lang_field("final_concat_state", language): "done",
            lang_field("final_video_path", language): parent[lang_field("final_video_path", language)],
        },
        automatic_parent=True,
    )
    assert await bb.get_job_fields("race") == {**before, state_field: "retry_scheduled"}
    queued = await redis.lrange("queue:publish", 0, -1)
    assert [json.loads(raw) for raw in queued] == [sibling_payload, payload]
    assert await redis.get(inflight_key("publish", sibling_alias)) == b"sibling-worker"
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("change", ["parent_hold", "final_reset", "artifact_missing"])
async def test_publish_snapshot_must_still_be_ready_after_readiness_check(tmp_path, monkeypatch, language, change):
    redis, bb, _ = await _ready_publish_blackboard(tmp_path, language)
    check_readiness = sweep.check_stage_readiness

    async def invalidate_after_readiness(*args, **kwargs):
        readiness = await check_readiness(*args, **kwargs)
        assert readiness.ready
        if change == "parent_hold":
            updates = {"recovery_terminal": "true"}
        elif change == "final_reset":
            updates = {lang_field("final_concat_state", language): "running"}
        else:
            updates = {lang_field("final_video_path", language): str(tmp_path / "missing.mp4")}
        await redis.hset(job_key("race"), mapping=updates)
        return readiness

    monkeypatch.setattr(sweep, "check_stage_readiness", invalidate_after_readiness)

    assert not await sweep._enqueue_ready_publishes(bb, "race", [language])

    assert await bb.get_stage_state("race", "publish" if language == "vi" else f"publish:{language}") == StageState.PENDING
    assert await redis.lrange("queue:publish", 0, -1) == []
    bb.schedule_stage_recovery.assert_not_awaited()
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("change", [
    "worker_running", "worker_done", "final_reset", "artifact_replaced",
    "parent_hold", "parent_cancelled", "parent_completed", "parent_missing",
])
async def test_publish_recovery_rejects_stale_state_at_atomic_commit(tmp_path, language, change):
    redis, bb, _ = await _ready_publish_blackboard(tmp_path, language)
    sibling = "en" if language == "vi" else "vi"
    sibling_raw = json.dumps({"job_id": "race", "item_id": f"race:{sibling}", "language": sibling})
    await redis.rpush("queue:publish", sibling_raw)
    before_queue = await redis.lrange("queue:publish", 0, -1)
    commit = bb._recovery_schedule
    snapshot_after_race = None

    async def diverge_before_commit(*args, **kwargs):
        nonlocal snapshot_after_race
        if change in {"worker_running", "worker_done"}:
            updates = {lang_field("publish_state", language): change.removeprefix("worker_")}
        elif change == "final_reset":
            updates = {lang_field("final_concat_state", language): "running"}
        elif change == "artifact_replaced":
            replacement = tmp_path / "replacement.mp4"
            replacement.write_bytes(b"new-final")
            updates = {lang_field("final_video_path", language): str(replacement)}
        elif change == "parent_hold":
            updates = {"recovery_terminal": "true"}
        elif change in {"parent_cancelled", "parent_completed"}:
            updates = {"status": change.removeprefix("parent_")}
        else:
            updates = {}
            await redis.delete(job_key("race"))
        if updates:
            await redis.hset(job_key("race"), mapping=updates)
        snapshot_after_race = await bb.get_job_fields("race")
        return await commit(*args, **kwargs)

    bb._recovery_schedule = AsyncMock(side_effect=diverge_before_commit)

    assert not await sweep._enqueue_ready_publishes(bb, "race", [language])

    bb.schedule_stage_recovery.assert_awaited_once()
    bb._recovery_schedule.assert_awaited_once()
    assert await bb.get_job_fields("race") == snapshot_after_race
    if change == "parent_missing":
        assert not await redis.exists(job_key("race"))
    assert await redis.lrange("queue:publish", 0, -1) == before_queue
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "alias"), [
    ("vi", "race"), ("vi", "job:race"),
    ("vi", "race:vi"), ("vi", "job:race:vi"),
    ("en", "race:en"), ("en", "job:race:en"),
])
async def test_publish_lease_arriving_at_commit_blocks_recovery(tmp_path, language, alias):
    redis, bb, parent = await _ready_publish_blackboard(tmp_path, language)
    commit = bb._recovery_schedule

    async def claim_before_commit(*args, **kwargs):
        await redis.set(inflight_key("publish", alias), "worker")
        return await commit(*args, **kwargs)

    bb._recovery_schedule = AsyncMock(side_effect=claim_before_commit)

    assert not await sweep._enqueue_ready_publishes(bb, "race", [language])

    bb.schedule_stage_recovery.assert_awaited_once()
    bb._recovery_schedule.assert_awaited_once()
    assert await bb.get_job_fields("race") == parent
    assert await redis.lrange("queue:publish", 0, -1) == []
    assert await redis.get(inflight_key("publish", alias)) == b"worker"
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()
