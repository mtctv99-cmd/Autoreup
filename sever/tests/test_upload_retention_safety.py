"""Retention must preserve held/failed jobs and obey operator cleanup policy."""
import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue import worker as upload


@pytest.fixture
def retention(tmp_path, monkeypatch):
    monkeypatch.setenv("SEVER_OBSERVER_CLEANUP_ENABLED", "true")
    settings = {"keep_job_output_artifacts": False}
    monkeypatch.setattr(upload.SettingsDB, "get", staticmethod(lambda key: settings if key == "pipeline_output" else None))
    redis = _FakeRedis()
    worker = upload.UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "queue")
    return worker, redis, settings


async def parent(redis, **overrides):
    fields = {"status": "uploaded", "publish_state": "done", "target_languages": '["vi"]',
              "target_channels": '["channel-x"]', **overrides}
    await redis.hset("job:job-old", mapping=fields)


def entry(worker, state="done", channel="channel-x", **overrides):
    path = worker._base / channel / state / "job-old_final"
    path.mkdir(parents=True)
    manifest = {"job_id": "job-old", "channel_id": channel, "status": state, **overrides}
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    (path / "video.mp4").write_bytes(b"LOCAL QUEUE MEDIA")
    (path / "upload_result.json").write_text('{"ok":true}', encoding="utf8")
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    return path


@pytest.mark.asyncio
async def test_normal_old_fully_uploaded_entry_still_expires(retention):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker)
    await worker._cleanup_old_entries()
    assert not path.exists()
    assert (await redis.hgetall("job:job-old"))[b"status"] == b"uploaded"


@pytest.mark.asyncio
async def test_cleanup_disabled_preserves_manifest_result_and_media(retention, monkeypatch):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker)
    before = {p.name: p.read_bytes() for p in path.iterdir()}
    monkeypatch.setenv("SEVER_OBSERVER_CLEANUP_ENABLED", "false")
    await worker._cleanup_old_entries()
    assert {p.name: p.read_bytes() for p in path.iterdir()} == before
    assert not await worker._safe_to_cleanup_job("job-old")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "upload_failed", "cancelled", "running", "uploading", "ready_for_upload", "", "unknown"])
async def test_failed_partial_or_unknown_parent_never_age_pruned(retention, status):
    worker, redis, _ = retention
    await parent(redis, status=status)
    path = entry(worker)
    await worker._cleanup_old_entries()
    assert (path / "manifest.json").is_file()
    assert (path / "video.mp4").is_file()


@pytest.mark.asyncio
async def test_parent_hold_preserves_even_uploaded_job_with_publish_wait(retention):
    worker, redis, _ = retention
    await parent(redis, recovery_terminal="true", recovery_terminal_reason="operator_review",
                 waiting_for_dependency="true", recovery_terminal_stage="publish")
    path = entry(worker)
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_missing_parent_is_preserved(retention):
    worker, _, _ = retention
    path = entry(worker)
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_parent_read_error_preserves_evidence(retention, monkeypatch):
    worker, _, _ = retention
    path = entry(worker)
    monkeypatch.setattr(worker._blackboard, "get_job_fields", AsyncMock(side_effect=RuntimeError("offline")))
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", "parent", "manifest"])
async def test_keep_artifacts_preferences_all_preserve_done_entry(retention, scope):
    worker, redis, settings = retention
    await parent(redis, **({"keep_job_output_artifacts": "true"} if scope == "parent" else {}))
    if scope == "global":
        settings["keep_job_output_artifacts"] = True
    path = entry(worker, **({"keep_job_output_artifacts": True} if scope == "manifest" else {}))
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_unreadable_global_keep_policy_fails_closed(retention, monkeypatch):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker)
    def unavailable(key):
        raise RuntimeError("settings unavailable")
    monkeypatch.setattr(upload.SettingsDB, "get", staticmethod(unavailable))
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "uploading", "failed"])
async def test_other_channel_incomplete_preserves_old_done_evidence(retention, status):
    worker, redis, _ = retention
    await parent(redis)
    done = entry(worker)
    other = entry(worker, state=status, channel="other")
    await worker._cleanup_old_entries()
    assert done.is_dir()
    assert other.is_dir()


@pytest.mark.asyncio
async def test_missing_publish_language_preserves_entry(retention):
    worker, redis, _ = retention
    await parent(redis, target_languages='["vi","km"]', **{"publish_state:km": "pending"})
    path = entry(worker)
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_parent_hold_arriving_during_aggregate_check_is_fenced(retention, monkeypatch):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker)
    async def complete_then_held(job_id):
        await redis.hset("job:job-old", mapping={"recovery_terminal": "true"})
        return {"total": 1, "active": False, "done": 1}
    monkeypatch.setattr(worker, "_job_manifest_upload_summary_async", complete_then_held)
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_policy_disabled_during_aggregate_check_is_fenced(retention, monkeypatch):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker)
    async def complete_then_disabled(job_id):
        monkeypatch.setenv("SEVER_OBSERVER_CLEANUP_ENABLED", "false")
        return {"total": 1, "active": False, "done": 1}
    monkeypatch.setattr(worker, "_job_manifest_upload_summary_async", complete_then_disabled)
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_changed_manifest_during_guard_is_not_deleted(retention, monkeypatch):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker)
    async def changed(job_id):
        (path / "manifest.json").write_text('{"status":"failed"}', encoding="utf8")
        return True
    monkeypatch.setattr(worker, "_safe_to_cleanup_job", changed)
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_failed_directory_never_selected_even_when_old(retention):
    worker, redis, _ = retention
    await parent(redis)
    path = entry(worker, state="failed")
    await worker._cleanup_old_entries()
    assert path.is_dir()


@pytest.mark.asyncio
async def test_cleanup_disable_switch_also_protects_immediate_upload_cleanup(retention, monkeypatch, tmp_path):
    worker, _, _ = retention
    path = entry(worker)
    scratch = tmp_path / "temporary.jpg"
    scratch.write_bytes(b"KEEP")
    monkeypatch.setenv("SEVER_OBSERVER_CLEANUP_ENABLED", "false")
    await worker._cleanup_after_upload({"job_id": "job-old", "video_path": str(path / "video.mp4"),
                                  "cleanup_paths": [str(scratch)]})
    assert scratch.read_bytes() == b"KEEP"
    assert (path / "video.mp4").read_bytes() == b"LOCAL QUEUE MEDIA"


@pytest.mark.asyncio
@pytest.mark.parametrize("protection", ["held", "failed", "missing", "read_error", "parent_keep", "manifest_keep", "global_keep"])
async def test_immediate_media_cleanup_fresh_parent_and_keep_guards(retention, monkeypatch, tmp_path, protection):
    worker, redis, settings = retention
    if protection != "missing":
        await parent(redis, **({"recovery_terminal": "true"} if protection == "held" else
                              {"status": "failed"} if protection == "failed" else
                              {"keep_job_output_artifacts": "true"} if protection == "parent_keep" else {}))
    path = entry(worker)
    scratch = tmp_path / "temp.jpg"
    scratch.write_bytes(b"KEEP")
    if protection == "read_error":
        monkeypatch.setattr(worker._blackboard, "get_job_fields", AsyncMock(side_effect=RuntimeError("offline")))
    if protection == "global_keep":
        settings["keep_job_output_artifacts"] = True
    manifest = {"job_id": "job-old", "video_path": str(path / "video.mp4"), "cleanup_paths": [str(scratch)]}
    if protection == "manifest_keep":
        manifest["keep_job_output_artifacts"] = True
    await worker._cleanup_after_upload(manifest, {"status": "uploaded"})  # stale safe input cannot bypass fresh read
    assert scratch.read_bytes() == b"KEEP"
    assert (path / "video.mp4").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [None, [], "malformed", {"unexpected": "value"}])
async def test_corrupt_parent_fails_closed_for_both_cleanup_guards(retention, monkeypatch, corrupt):
    worker, _, _ = retention
    path = entry(worker)
    monkeypatch.setattr(worker._blackboard, "get_job_fields", AsyncMock(return_value=corrupt))
    await worker._cleanup_old_entries()
    assert not await worker._safe_to_cleanup_job("job-old")
    await worker._cleanup_after_upload({"job_id": "job-old", "video_path": str(path / "video.mp4")})
    assert (path / "video.mp4").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("km_state,parent_status", [("failed", "uploaded"), ("pending", "uploading"), ("done", "uploaded")])
async def test_immediate_shared_artifact_cleanup_requires_all_publish_languages(retention, monkeypatch, tmp_path, km_state, parent_status):
    worker, redis, _ = retention
    await parent(redis, status=parent_status, target_languages='["vi","km"]',
                 **{"publish_state:km": km_state})
    path = entry(worker)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"COMPLETED SOURCE")
    output = tmp_path / "output"
    overlays = output / "overlay_chunks"
    overlays.mkdir(parents=True)
    (overlays / "km-0.mp4").write_bytes(b"RENDER INPUT FOR UNPUBLISHED LANGUAGE")
    (output / "transcript.json").write_bytes(b'{"text":"RETAIN AUDIT METADATA"}')
    (output / "final.mp4").write_bytes(b"RENDERED VIDEO")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("sever.config.static.get_scratch_dir", lambda: scratch)
    temporary = tmp_path / "queue-thumbnail.jpg"
    temporary.write_bytes(b"QUEUE SPECIFIC TEMP")
    manifest = json.loads((path / "manifest.json").read_text())
    manifest.update(video_path=str(path / "video.mp4"), source_video_path=str(source),
                    output_dir=str(output), cleanup_paths=[str(temporary)])
    before = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    parent_before = await redis.hgetall("job:job-old")

    await worker._cleanup_after_upload(manifest)

    assert not (path / "video.mp4").exists()
    assert not temporary.exists()
    assert (path / "manifest.json").is_file()
    assert await redis.hgetall("job:job-old") == parent_before
    if km_state != "done":
        assert source.read_bytes() == b"COMPLETED SOURCE"
        assert {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()} == before
    else:
        assert not source.exists()
        assert not overlays.exists()
        assert not (output / "transcript.json").exists()
        assert not (output / "final.mp4").exists()
