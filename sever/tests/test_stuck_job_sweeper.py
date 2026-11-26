from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import active_jobs_key, job_key
from sever.recovery.stuck_job_sweeper import reconcile_stuck_jobs
from sever.tests.test_blackboard import _FakeRedis


def _write_manifest(base: Path, channel: str, status: str, job_id: str) -> None:
    manifest_dir = base / channel / status / f"{job_id}_final"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"job_id": job_id, "channel_id": channel}),
        encoding="utf-8",
    )


async def _register(redis: _FakeRedis, job_id: str) -> BlackboardClient:
    await redis.sadd("jobs:all", job_id)
    return BlackboardClient(redis)


@pytest.mark.asyncio
async def test_sweep_pauses_requeues_when_overlay_backlog_is_high(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "run-backlog")
    await redis.hset(job_key("run-backlog"), mapping={
        "status": JobStatus.RUNNING.value,
        "target_languages": json.dumps(["vi"]),
        "title": "backlog",
        "num_chunks": "1",
        "metadata_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
    })
    for _ in range(360):
        await redis.rpush("queue:overlay_chunk", "{}")

    totals = await reconcile_stuck_jobs(
        blackboard,
        max_jobs=5,
        max_overlay_backlog=350,
        upload_queue_base=tmp_path / "upload_queue",
    )

    assert totals["overlay_backlog"] == 360
    assert totals["skipped"] == 1
    assert b"run-backlog" not in await redis.smembers(active_jobs_key())


@pytest.mark.asyncio
async def test_running_job_missing_from_active_is_reactivated_and_routed(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "run-multi")
    vi_final = tmp_path / "vi.mp4"
    vi_final.write_bytes(b"video")
    overlay = tmp_path / "chunk_0_th.mp4"
    overlay.write_bytes(b"video")
    chunk_video = tmp_path / "chunk_0.mp4"
    chunk_video.write_bytes(b"video")

    await redis.hset(job_key("run-multi"), mapping={
        "status": JobStatus.RUNNING.value,
        "target_languages": json.dumps(["vi", "th"]),
        "title": "multi",
        "video_path": str(chunk_video),
        "metadata_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(vi_final),
        "num_chunks": "1",
    })
    await redis.hset("job:run-multi:chunk:0", mapping={
        "video_chunk_path": str(chunk_video),
        "total_segments": "0",
        "translate_state:th": StageState.DONE.value,
        "overlay_chunk_state:th": StageState.DONE.value,
        "overlay_chunk_path:th": str(overlay),
    })

    totals = await reconcile_stuck_jobs(
        blackboard, max_jobs=5, upload_queue_base=tmp_path / "upload_queue"
    )

    assert totals["requeued"] == 1
    assert b"run-multi" in await redis.smembers(active_jobs_key())
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:final_concat", 0, -1)]
    assert any(item.get("language") == "th" for item in queued)


@pytest.mark.asyncio
async def test_uploading_job_without_manifest_is_reactivated_only_when_render_missing(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "upload-multi")
    vi_final = tmp_path / "vi.mp4"
    vi_final.write_bytes(b"video")
    overlay = tmp_path / "chunk_0_th.mp4"
    overlay.write_bytes(b"video")
    chunk_video = tmp_path / "chunk_0.mp4"
    chunk_video.write_bytes(b"video")

    await redis.hset(job_key("upload-multi"), mapping={
        "status": JobStatus.UPLOADING.value,
        "target_languages": json.dumps(["vi", "th"]),
        "upload_state": "queued",
        "target_channels": "[]",
        "title": "multi",
        "video_path": str(chunk_video),
        "metadata_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
        "watermark_state": StageState.DONE.value,
        "audio_chunk_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(vi_final),
        "num_chunks": "1",
    })
    await redis.hset("job:upload-multi:chunk:0", mapping={
        "video_chunk_path": str(chunk_video),
        "total_segments": "0",
        "translate_state:th": StageState.DONE.value,
        "overlay_chunk_state:th": StageState.DONE.value,
        "overlay_chunk_path:th": str(overlay),
    })

    totals = await reconcile_stuck_jobs(
        blackboard, max_jobs=5, upload_queue_base=tmp_path / "upload_queue"
    )

    assert totals["requeued"] == 1
    assert (await redis.hget(job_key("upload-multi"), "status")) == JobStatus.RUNNING.value.encode()
    assert b"upload-multi" in await redis.smembers(active_jobs_key())


@pytest.mark.asyncio
async def test_uploading_job_with_inflight_manifest_is_not_retried(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "upload-inflight")
    await redis.hset(job_key("upload-inflight"), mapping={
        "status": JobStatus.UPLOADING.value,
        "target_channels": json.dumps(["ch"]),
        "upload_state": "uploading",
    })
    base = tmp_path / "upload_queue"
    _write_manifest(base, "ch", "uploading", "upload-inflight")

    totals = await reconcile_stuck_jobs(
        blackboard, max_jobs=5, upload_queue_base=base
    )

    assert totals["skipped"] == 1
    assert (await redis.hget(job_key("upload-inflight"), "status")) == JobStatus.UPLOADING.value.encode()
    assert b"upload-inflight" not in await redis.smembers(active_jobs_key())


@pytest.mark.asyncio
async def test_ready_for_upload_all_manifests_done_becomes_uploaded(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "upload-done")
    final_video = tmp_path / "done.mp4"
    final_video.write_bytes(b"video")
    await redis.hset(job_key("upload-done"), mapping={
        "status": JobStatus.READY_FOR_UPLOAD.value,
        "target_languages": json.dumps(["vi"]),
        "target_channels": json.dumps(["ch"]),
        "upload_state": "done",
        "final_concat_state": StageState.DONE.value,
        "final_video_path": str(final_video),
        "publish_state": StageState.DONE.value,
    })
    base = tmp_path / "upload_queue"
    _write_manifest(base, "ch", "done", "upload-done")

    totals = await reconcile_stuck_jobs(
        blackboard, max_jobs=5, upload_queue_base=base
    )

    assert totals["uploaded"] == 1
    assert (await redis.hget(job_key("upload-done"), "status")) == JobStatus.UPLOADED.value.encode()


@pytest.mark.asyncio
async def test_uploading_job_with_done_manifest_and_missing_language_is_reactivated(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "upload-partial")
    await redis.hset(job_key("upload-partial"), mapping={
        "status": JobStatus.UPLOADING.value,
        "target_languages": json.dumps(["vi"]),
        "target_channels": json.dumps(["ch"]),
        "upload_state": "partial",
        "num_chunks": "0",
    })
    base = tmp_path / "upload_queue"
    _write_manifest(base, "ch", "done", "upload-partial")

    totals = await reconcile_stuck_jobs(
        blackboard, max_jobs=5, upload_queue_base=base
    )

    assert totals["requeued"] == 1
    assert (await redis.hget(job_key("upload-partial"), "status")) == JobStatus.RUNNING.value.encode()
    assert b"upload-partial" in await redis.smembers(active_jobs_key())


@pytest.mark.asyncio
async def test_terminal_jobs_are_ignored(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = await _register(redis, "already-uploaded")
    await redis.hset(job_key("already-uploaded"), mapping={"status": JobStatus.UPLOADED.value})

    totals = await reconcile_stuck_jobs(
        blackboard, max_jobs=5, upload_queue_base=tmp_path / "upload_queue"
    )

    assert totals["jobs"] == 0
    assert totals["skipped"] == 0
