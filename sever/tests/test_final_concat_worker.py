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
@pytest.mark.parametrize("baseline", [0.85, 0.9, 1.0])
async def test_final_concat_applies_channel_final_speed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baseline: float) -> None:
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
    worker._ffmpeg.get_duration.return_value = 8.5
    worker._ffmpeg.has_video_stream.return_value = True
    worker._ffmpeg.has_audio_stream.return_value = True
    worker._ffmpeg.concat_videos = AsyncMock(side_effect=fake_concat)
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=fake_apply_speed)

    # Channel final_speed = 1.15
    async def fake_get_upload_target(cid):
        return {"final_speed": 1.15}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)
    await redis.hset(job_key("job-1"), mapping={"target_channels": '["chan-1"]', "download_speed": str(baseline)})

    stage_input = FinalConcatInput(
        job_id="job-1",
        chunk_paths=[str(chunk0)],
        output_path=str(out_video),
        language="vi",
    )

    output = await worker.execute_stage(stage_input)
    assert output.final_video_path == str(out_video)
    assert len(speed_calls) == 1
    assert speed_calls[0][1] == pytest.approx(1.15 / baseline)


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
    worker._ffmpeg.get_duration.return_value = 8.5
    worker._ffmpeg.has_video_stream.return_value = True
    worker._ffmpeg.has_audio_stream.return_value = True
    worker._ffmpeg.concat_videos = AsyncMock(side_effect=fake_concat)
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=fake_apply_speed)

    # Channel final_speed = 1.0 -> no apply_speed call
    async def fake_get_upload_target(cid):
        return {"final_speed": 1.0, "final_speed_reference": "original"}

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


@pytest.mark.asyncio
async def test_final_concat_reuses_checkpoint_after_speed_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.workers.final_concat_worker import FinalConcatInput

    redis = _FakeRedis()
    worker = _worker(redis)
    chunk0 = tmp_path / "chunk0.mp4"
    chunk0.write_bytes(b"video")
    out_video = tmp_path / "output.mp4"

    concat_calls: list[str] = []
    speed_attempts: list[str] = []

    async def fake_concat(paths, out, reencode=False):
        concat_calls.append(out)
        Path(out).write_bytes(b"concatenated")
        return True

    async def flaky_apply_speed(in_path, speed, out_path):
        speed_attempts.append(in_path)
        if len(speed_attempts) == 1:
            raise RuntimeError("speed boom")
        Path(out_path).write_bytes(b"speeded")
        return True

    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.get_duration.return_value = 8.5
    worker._ffmpeg.has_video_stream.return_value = True
    worker._ffmpeg.has_audio_stream.return_value = True
    worker._ffmpeg.concat_videos = AsyncMock(side_effect=fake_concat)
    worker._ffmpeg.apply_speed = AsyncMock(side_effect=flaky_apply_speed)

    async def fake_get_upload_target(cid):
        return {"final_speed": 1.15}

    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_get_upload_target)
    await redis.hset(job_key("job-1"), mapping={"target_channels": '["chan-1"]', "download_speed": "1.0"})

    stage_input = FinalConcatInput(
        job_id="job-1",
        chunk_paths=[str(chunk0)],
        output_path=str(out_video),
        language="vi",
    )

    with pytest.raises(RuntimeError, match="speed boom"):
        await worker.execute_stage(stage_input)
    assert len(concat_calls) == 1

    # Retry: checkpoint artifact is reused; concat must NOT run again.
    output = await worker.execute_stage(stage_input)
    assert output.final_video_path == str(out_video)
    assert out_video.read_bytes() == b"speeded"
    assert len(concat_calls) == 1
    assert len(speed_attempts) == 2


@pytest.mark.asyncio
async def test_final_concat_different_leases_do_not_share_output_file(tmp_path):
    from sever.core.revisions import lease_context

    worker = _worker(_FakeRedis())
    chunk = tmp_path / "chunk.mp4"
    chunk.write_bytes(b"chunk")
    await worker._blackboard.set_job_fields("j", {"num_chunks": "1", "output_dir": str(tmp_path)})
    await worker._blackboard.set_chunk_fields("j", 0, {"overlay_chunk_path": str(chunk)})
    paths = []
    for token in ("first", "second"):
        context = lease_context.set(("inflight:final_concat:j:vi", token))
        try:
            paths.append((await worker.load_input({"job_id": "j", "language": "vi"})).output_path)
        finally:
            lease_context.reset(context)
    assert paths[0] != paths[1]
    assert Path(paths[0]).parent == Path(paths[1]).parent


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", [False, True])
async def test_final_concat_reuses_verified_post_speed_checkpoint_after_sticker_failure(tmp_path, monkeypatch, invalidate):
    redis = _FakeRedis()
    worker = _worker(redis)
    chunk = tmp_path / "chunk.mp4"
    chunk.write_bytes(b"chunk")
    final = tmp_path / "final.mp4"
    monkeypatch.setattr("sever.workers.final_concat_worker.get_scratch_dir", lambda: str(tmp_path))
    worker._resolve_final_speed = AsyncMock(return_value=1.0)
    worker._resolve_download_speed = AsyncMock(return_value=0.85)
    worker._resolve_sticker_config = AsyncMock(return_value={
        "mode": "gif", "path": "sticker.gif", "height_ratio": 0.1, "position": "bottom-right", "margin": 1,
    })
    worker._ffmpeg = AsyncMock()
    worker._ffmpeg.get_duration.return_value = 8.5
    worker._ffmpeg.has_video_stream.return_value = True
    worker._ffmpeg.has_audio_stream.return_value = True

    async def concat(chunks, output, **kwargs):
        Path(output).write_bytes(b"concat")
        return True

    async def speed(source, factor, output):
        Path(output).write_bytes(b"speed")
        return True

    async def sticker(source, path, output, **kwargs):
        assert Path(source).read_bytes() == b"speed"
        if worker._ffmpeg.overlay_looping_gif.await_count == 1:
            return False
        Path(output).write_bytes(b"final")
        return True

    worker._ffmpeg.concat_videos.side_effect = concat
    worker._ffmpeg.apply_speed.side_effect = speed
    worker._ffmpeg.overlay_looping_gif.side_effect = sticker
    from sever.workers.final_concat_worker import FinalConcatInput
    inputs = FinalConcatInput(job_id="j", chunk_paths=[str(chunk)], output_path=str(final), language="vi")
    with pytest.raises(RuntimeError, match="Required sticker overlay failed"):
        await worker.execute_stage(inputs)
    if invalidate:
        chunk.write_bytes(b"different input")
    await worker.execute_stage(inputs)
    assert final.read_bytes() == b"final"
    assert worker._ffmpeg.concat_videos.await_count == (2 if invalidate else 1)
    assert worker._ffmpeg.apply_speed.await_count == (2 if invalidate else 1)


# ---------------------------------------------------------------------------
# Pipeline slot release tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_done_keeps_pipeline_slot_until_final_completion(tmp_path: Path) -> None:
    """Writing the output cannot free a slot before the final state CAS."""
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

    assert b"job-multi" in await redis.smembers(pipeline_active_jobs_key())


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
@pytest.mark.parametrize("stale", [True, False])
async def test_final_completion_releases_slot_only_for_current_owner(stale) -> None:
    from sever.core.keys import inflight_key
    from sever.core.revisions import lease_context, revision_context

    fakeredis = pytest.importorskip("fakeredis.aioredis")
    async with fakeredis.FakeRedis() as redis:
        bb = BlackboardClient(redis)
        await redis.sadd(pipeline_active_jobs_key(), "job-vi")
        await redis.hset(job_key("job-vi"), mapping={"final_concat_state": "running"})
        await bb.create_inflight("final_concat", "job-vi:vi", "owner", 60, {"lease_token": "owner"})
        lease = lease_context.set((inflight_key("final_concat", "job-vi:vi"), "stale" if stale else "owner"))
        rev = revision_context.set(("job-vi", "final_concat", "0"))
        try:
            applied = await bb.cas_stage_state_for_item(
                {"job_id": "job-vi", "language": "vi"}, "final_concat", StageState.RUNNING, StageState.DONE,
            )
        finally:
            revision_context.reset(rev)
            lease_context.reset(lease)
        assert applied is not stale
        assert bool(await redis.sismember(pipeline_active_jobs_key(), "job-vi")) is stale
        assert await bb.get_stage_state("job-vi", "final_concat") == (StageState.RUNNING if stale else StageState.DONE)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("fields, expected", [
    ({"download_speed": "0.85"}, .85),
    ({"download_speed": "0.9"}, .9),
    ({"download_speed": "1"}, 1),
    ({"video_path": r"C:\videos\clip.trim1.0.speed0.85.mp4"}, .85),
    ({"video_path": "/tmp/clip.speed0.9.mp4"}, .9),
    ({"video_path": "/tmp/.clip.suberase.abc123.mp4", "subtitle_erase_original_path": "/tmp/clip.speed0.85.mp4"}, .85),
    ({"video_path": "/tmp/original.mp4"}, 1),
    ({}, 1),
])
async def test_actual_download_baseline(fields, expected):
    redis = _FakeRedis()
    await redis.hset(job_key("baseline"), mapping=fields or {"title": "test"})
    assert await _worker(redis)._resolve_download_speed("baseline") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["nan", "inf", "0", "-1", "bad"])
async def test_invalid_download_baseline_fails(value):
    redis = _FakeRedis()
    await redis.hset(job_key("baseline"), mapping={"download_speed": value})
    with pytest.raises(ValueError, match="Invalid download_speed"):
        await _worker(redis)._resolve_download_speed("baseline")


@pytest.mark.parametrize("config, expected", [
    ({"final_speed": 1}, 1),
    ({"final_speed": 1.05}, 1.05),
    ({"final_speed": 1.3}, 1.3),
    ({"final_speed": 1, "final_speed_reference": "original"}, 1),
    ({"final_speed": 1.05, "final_speed_reference": "original"}, 1.05),
    ({}, 1.0),
])
def test_speed_compatibility_migration(config, expected):
    from sever.config.runtime_settings import normalize_speed_config
    result = normalize_speed_config(config)
    assert result["final_speed"] == expected
    assert result["final_speed_reference"] == "original"


@pytest.mark.parametrize("marker, expected", [(None, 1.0), ("original", 1.0)])
def test_channel_speed_migration_reaches_upload_target(marker, expected):
    from sever.api.services.profiles import flatten_browser_profile, upload_target_from_browser_profile
    config = {"final_speed": 1.0}
    if marker:
        config["final_speed_reference"] = marker
    profile = {"id": "channel", "name": "Channel", "config": config}
    assert flatten_browser_profile(profile)["final_speed"] == expected
    target = upload_target_from_browser_profile(profile)
    assert target["final_speed"] == expected
    assert target["final_speed_reference"] == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("marker, expected", [(None, 1.0), ("original", 1.0)])
async def test_global_speed_migrates_before_default_merge(monkeypatch, marker, expected):
    from sever.config import runtime_settings
    config = {"final_speed": 1.0}
    if marker:
        config["final_speed_reference"] = marker
    monkeypatch.setattr(runtime_settings, "get_runtime_settings", AsyncMock(return_value={"defaults": {"render_config": config}}))
    result = await runtime_settings.get_render_config()
    assert result["final_speed"] == expected
    assert result["final_speed_reference"] == "original"


@pytest.mark.asyncio
async def test_existing_full_series_rebuilt_after_episode_refresh(tmp_path, monkeypatch):
    from sever.workers.final_concat_worker import FinalConcatInput
    worker = _worker(_FakeRedis())
    worker._blackboard.acquire_lock = AsyncMock(return_value=True)
    worker._blackboard.release_lock = AsyncMock()
    worker._short_film_episode_jobs = AsyncMock(return_value=[{"_episode_number": "1", "final_video_path": "refreshed-episode.mp4"}])
    worker._short_film_series_ready = AsyncMock(return_value=True)
    worker._excluded_episodes = AsyncMock(return_value=set())
    worker._ffmpeg = AsyncMock()
    async def concat(paths, output, reencode=False):
        assert paths == ["refreshed-episode.mp4"]
        Path(output).write_bytes(b"new speed")
        return True
    worker._ffmpeg.concat_videos.side_effect = concat
    monkeypatch.setattr("sever.workers.final_concat_worker.get_series_dir", lambda: tmp_path)
    destination = tmp_path / "series" / "series_full_series.mp4"
    destination.parent.mkdir()
    destination.write_bytes(b"old speed")
    stage_input = FinalConcatInput("episode", [], "", content_type="short_film", series_key="series")
    result = await worker._concat_short_film_series(stage_input)
    assert result == str(destination)
    assert destination.read_bytes() == b"new speed"
    worker._blackboard.acquire_lock.assert_awaited_once()
    worker._blackboard.release_lock.assert_awaited_once()
