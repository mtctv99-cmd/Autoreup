from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, pipeline_active_jobs_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.final_concat_worker import FinalConcatOutput, FinalConcatWorker


def _worker(redis: _FakeRedis) -> FinalConcatWorker:
    worker = FinalConcatWorker.__new__(FinalConcatWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._inflight = type("Inflight", (), {"claim": AsyncMock(return_value=True), "release": AsyncMock(), "renew": AsyncMock(return_value=True)})()
    worker._metrics = type("Metrics", (), {"record_stage_duration": AsyncMock(), "record_stage_error": AsyncMock()})()
    worker._heartbeat = AsyncMock()
    worker._event_emitter = None
    worker.stage = "final_concat"
    worker.queue_name = "queue:final_concat"
    worker.worker_id = "final-concat-test"
    worker._resolve_sticker_config = AsyncMock(return_value=None)
    worker._resolve_ai_badge_config = AsyncMock(return_value=None)
    worker._inflight_ttl = 60
    return worker


@pytest.mark.asyncio
async def test_final_concat_loads_overlay_chunks_in_order(tmp_path: Path) -> None:
    redis = _FakeRedis()
    chunk0 = tmp_path / "chunk0.mp4"
    chunk1 = tmp_path / "chunk1.mp4"
    chunk0.write_bytes(b"video")
    chunk1.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"num_chunks": "2", "output_dir": str(tmp_path), "title": "A/B"})
    await redis.hset(chunk_key("job-1", 0), mapping={"overlay_chunk_path": str(chunk0)})
    await redis.hset(chunk_key("job-1", 1), mapping={"overlay_chunk_path": str(chunk1)})

    stage_input = await _worker(redis).load_input({"job_id": "job-1", "item_id": "job-1", "language": "vi"})

    assert stage_input.chunk_paths == [str(chunk0), str(chunk1)]
    assert stage_input.output_path == str(tmp_path / "A B.mp4")


@pytest.mark.asyncio
async def test_final_concat_persists_final_and_emits_publish(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"video")
    await worker.persist_done(FinalConcatOutput("job-1", str(final_path)))
    await worker.emit_next(FinalConcatOutput("job-1", str(final_path)))

    job = await redis.hgetall(job_key("job-1"))
    assert job[b"final_video_path"] == str(final_path).encode()
    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:publish",
        {"job_id": "job-1", "item_id": "job-1:vi", "language": "vi"},
    )


@pytest.mark.asyncio
async def test_final_concat_applies_channel_final_speed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.workers.final_concat_worker import FinalConcatInput

    redis = _FakeRedis()
    worker = _worker(redis)

    chunk0 = tmp_path / "chunk0.mp4"
    chunk0.write_bytes(b"video")
    out_video = tmp_path / "output.mp4"

    # Mock ffmpeg
    speed_calls: list[tuple[str, float, str]] = []

    async def fake_concat(paths, out, reencode=False):
        Path(out).write_bytes(b"concatenated")
        return True

    async def fake_apply_speed(in_path, speed, out_path):
        speed_calls.append((in_path, speed, out_path))
        Path(out_path).write_bytes(b"speeded")
        return True

    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.concat_videos = AsyncMock(side_effect=fake_concat)
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=fake_apply_speed)

    # Channel final_speed = 1.15
    async def fake_get_upload_target(cid):
        return {"final_speed": 1.15}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)
    await redis.hset(job_key("job-1"), mapping={"target_channels": '["chan-1"]'})

    stage_input = FinalConcatInput(
        job_id="job-1",
        chunk_paths=[str(chunk0)],
        output_path=str(out_video),
        language="vi",
    )

    output = await worker.execute_stage(stage_input)
    assert output.final_video_path == str(out_video)
    assert len(speed_calls) == 1
    assert speed_calls[0][1] == 1.15


@pytest.mark.asyncio
async def test_final_concat_skips_speed_when_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.workers.final_concat_worker import FinalConcatInput

    redis = _FakeRedis()
    worker = _worker(redis)

    chunk0 = tmp_path / "chunk0.mp4"
    chunk0.write_bytes(b"video")
    out_video = tmp_path / "output.mp4"

    speed_calls: list[tuple[str, float, str]] = []

    async def fake_concat(paths, out, reencode=False):
        Path(out).write_bytes(b"concatenated")
        return True

    async def fake_apply_speed(in_path, speed, out_path):
        speed_calls.append((in_path, speed, out_path))
        Path(out_path).write_bytes(b"speeded")
        return True

    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.concat_videos = AsyncMock(side_effect=fake_concat)
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=fake_apply_speed)

    # Channel final_speed = 1.0 -> no apply_speed call
    async def fake_get_upload_target(cid):
        return {"final_speed": 1.0}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)
    await redis.hset(job_key("job-1"), mapping={"target_channels": '["chan-1"]'})

    stage_input = FinalConcatInput(
        job_id="job-1",
        chunk_paths=[str(chunk0)],
        output_path=str(out_video),
        language="vi",
    )

    output = await worker.execute_stage(stage_input)
    assert output.final_video_path == str(out_video)
    assert len(speed_calls) == 0


# ---------------------------------------------------------------------------
# Pipeline slot release tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_done_releases_pipeline_slot_when_all_langs_done(tmp_path: Path) -> None:
    """persist_done removes job from pipeline:active_jobs when all target languages finished."""
    redis = _FakeRedis()
    worker = _worker(redis)
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"video")

    # Job has 2 target languages; "th" already done, now "vi" finishing
    await redis.sadd(pipeline_active_jobs_key(), "job-multi")
    await redis.hset(job_key("job-multi"), mapping={
        "target_languages": json.dumps(["vi", "th"]),
        "final_concat_state:th": StageState.DONE.value,
    })

    await worker.persist_done(FinalConcatOutput("job-multi", str(final_path), language="vi"))

    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"job-multi" not in members


@pytest.mark.asyncio
async def test_persist_done_keeps_slot_when_other_lang_pending(tmp_path: Path) -> None:
    """persist_done keeps job in pipeline:active_jobs when another language hasn't finished."""
    redis = _FakeRedis()
    worker = _worker(redis)
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"video")

    await redis.sadd(pipeline_active_jobs_key(), "job-partial")
    await redis.hset(job_key("job-partial"), mapping={
        "target_languages": json.dumps(["vi", "th"]),
        # th NOT done yet
    })

    await worker.persist_done(FinalConcatOutput("job-partial", str(final_path), language="vi"))

    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"job-partial" in members


@pytest.mark.asyncio
async def test_persist_done_releases_slot_single_lang(tmp_path: Path) -> None:
    """Single-language job releases slot immediately on persist_done."""
    redis = _FakeRedis()
    worker = _worker(redis)
    final_path = tmp_path / "final.mp4"
    final_path.write_bytes(b"video")

    await redis.sadd(pipeline_active_jobs_key(), "job-vi")
    # No target_languages field → defaults to ["vi"]
    await redis.hset(job_key("job-vi"), mapping={})

    await worker.persist_done(FinalConcatOutput("job-vi", str(final_path), language="vi"))

    members = await redis.smembers(pipeline_active_jobs_key())
    assert b"job-vi" not in members


@pytest.mark.asyncio
async def test_enabled_sticker_default_uses_bundled_truck_asset(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _worker(_FakeRedis())
    await worker._blackboard.set_job_fields("job-default-sticker", {"render_profile_id": "p1"})

    async def fake_get_render_config(_profile_id: str) -> dict:
        return {"subtitle": {"font_size": 32}, "sticker": {"enabled": True, "mode": "sprite_trucks"}}

    monkeypatch.setattr("sever.config.runtime_settings.get_render_config", fake_get_render_config)
    sticker = await FinalConcatWorker._resolve_sticker_config(worker, "job-default-sticker")

    assert sticker is not None
    assert sticker["path"] == str(Path.cwd() / "sever/assets/truck_sprite.png")
    assert Path(sticker["path"]).is_file()
    assert sticker["count"] == 4


@pytest.mark.asyncio
async def test_enabled_sticker_missing_asset_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _worker(_FakeRedis())
    await worker._blackboard.set_job_fields("job-missing-sticker", {"render_profile_id": "p1"})

    async def fake_get_render_config(_profile_id: str) -> dict:
        return {"sticker": {"enabled": True, "mode": "sprite_trucks", "path": str(tmp_path / "missing.png")}}

    monkeypatch.setattr("sever.config.runtime_settings.get_render_config", fake_get_render_config)
    with pytest.raises(RuntimeError, match="Required sticker configuration unavailable"):
        await FinalConcatWorker._resolve_sticker_config(worker, "job-missing-sticker")
