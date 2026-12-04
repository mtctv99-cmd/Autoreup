from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.enums import JobStatus
from sever.recovery import stuck_job_sweeper as sweep


def _blackboard(parent):
    return SimpleNamespace(
        get_job_fields=AsyncMock(return_value=parent),
        get_job_status=AsyncMock(return_value=JobStatus.READY_FOR_UPLOAD),
        set_job_fields=AsyncMock(), set_job_status=AsyncMock(),
        job_is_active=AsyncMock(return_value=False), add_job_to_active=AsyncMock(),
        reactivate_job_for_retry=AsyncMock(), enqueue_stage_item=AsyncMock(),
    )


def _unchanged(bb):
    for name in ("set_job_fields", "set_job_status", "add_job_to_active",
                 "reactivate_job_for_retry", "enqueue_stage_item"):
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
    parent = {"status": "running", "target_languages": '["vi"]', "upload_state": "queued"}
    bb = _blackboard(parent)
    monkeypatch.setattr(sweep, "missing_final_concat_languages", lambda fields: [])
    monkeypatch.setattr(sweep, "missing_publish_languages", lambda fields: ["vi"])
    if path == "running":
        result = await sweep._reconcile_running(bb, "normal", parent, allow_requeue=True)
    else:
        result = await sweep._reconcile_upload(bb, "normal", parent, tmp_path, allow_requeue=True)
    assert result == "requeued"
    bb.set_job_fields.assert_awaited_once_with("normal", {"publish_state": "retry_scheduled"})
    bb.enqueue_stage_item.assert_awaited_once()


@pytest.mark.asyncio
async def test_hold_arriving_after_scan_blocks_publish_state_and_enqueue(tmp_path, monkeypatch):
    bb = _blackboard({"status": "running"})
    bb.job_is_active.return_value = True
    bb.get_job_fields.side_effect = [{"status": "running"}, {"status": "running", "recovery_terminal": "true"}]
    monkeypatch.setattr(sweep, "missing_final_concat_languages", lambda fields: [])
    monkeypatch.setattr(sweep, "missing_publish_languages", lambda fields: ["vi"])
    assert await sweep._reconcile_running(bb, "held", {}, allow_requeue=True) == "skipped"
    _unchanged(bb)
