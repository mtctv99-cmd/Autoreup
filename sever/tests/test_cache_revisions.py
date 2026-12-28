"""Hồi quy cache/revision; chỉ dùng Redis giả và artifact tạm."""
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import job_key, chunk_key, segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.tests.test_stt_worker import _worker
from sever.workers.stt_worker import STTInput


@pytest.mark.asyncio
async def test_stt_cache_changed_bytes_regenerates_same_segment_count(tmp_path):
    redis = _FakeRedis()
    worker = _worker(redis, [{"index": 0, "text": "new", "start": 0, "end": 1}])
    audio = tmp_path / "chunk.wav"
    audio.write_bytes(b"first")
    inp = STTInput("j", 0, str(audio), "")
    first = await worker.execute_stage(inp)
    await worker.persist_done(first)
    worker._adapter.transcribe_chunk = AsyncMock(return_value=type("Result", (), {"segments": first.segments})())
    await worker.execute_stage(inp)
    worker._adapter.transcribe_chunk.assert_not_awaited()
    audio.write_bytes(b"other")
    await worker.execute_stage(inp)
    worker._adapter.transcribe_chunk.assert_awaited_once()


@pytest.mark.asyncio
async def test_revision_old_completion_cannot_overwrite_new_done():
    from sever.core.revisions import revision_context, ObsoleteRevision
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("j"), mapping={"revision:stt": "2"})
    await redis.hset(chunk_key("j", 0), mapping={"stt_state": "done", "segments": "latest"})
    token = revision_context.set(("j", "stt", "1"))
    try:
        with pytest.raises(ObsoleteRevision):
            await bb.set_chunk_fields("j", 0, {"segments": "obsolete"})
        assert not await bb.cas_stage_state_for_item(
            {"job_id": "j", "chunk_index": 0, "revision": "1"},
            "stt", StageState.RUNNING, StageState.DONE,
        )
    finally:
        revision_context.reset(token)
    assert (await bb.get_chunk_fields("j", 0))["segments"] == "latest"


@pytest.mark.asyncio
async def test_revision_translation_edit_keeps_history_and_invalidates_descendants():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("j"), mapping={"num_chunks": "1", "target_languages": '["vi"]'})
    await redis.hset(chunk_key("j", 0), mapping={"total_segments": "1", "stt_state": "done", "overlay_chunk_state": "done"})
    await redis.hset(segment_key("j", 0, 0), mapping={"translated": "old", "tts_state": "done"})
    await bb.edit_segment("j", 0, 0, {"translated": "manual"}, expected_revision=0)
    seg = await bb.get_segment_fields("j", 0, 0)
    assert seg["translated"] == "manual"
    assert seg["tts_state"] == "pending"
    assert seg["manual_translation:vi"] == "manual"
    assert (await bb.get_chunk_fields("j", 0))["stt_state"] == "done"
    assert len(await redis.lrange("job:j:edit_history", 0, -1)) == 1
    with pytest.raises(ValueError, match="revision"):
        await bb.edit_segment("j", 0, 0, {"translated": "race"}, expected_revision=0)


@pytest.mark.asyncio
async def test_real_lua_obsolete_lease_cannot_change_stage_or_requeue():
    from sever.core.keys import inflight_key
    from sever.core.revisions import ObsoleteRevision, lease_context, revision_context

    fakeredis = pytest.importorskip("fakeredis.aioredis")
    async with fakeredis.FakeRedis() as redis:
        bb = BlackboardClient(redis)
        await redis.hset(job_key("j"), mapping={"download_state": "running", "status": "running"})
        assert await bb.create_inflight("download", "j", "new", 60, {"lease_token": "new"})
        revision = revision_context.set(("j", "download", "0"))
        lease = lease_context.set((inflight_key("download", "j"), "old"))
        try:
            assert not await bb.set_stage_state("j", "download", StageState.RUNNING, StageState.RETRY_SCHEDULED)
            with pytest.raises(ObsoleteRevision):
                await bb.set_job_fields("j", {"video_path": "stale.mp4"})
            with pytest.raises(ObsoleteRevision):
                await bb.enqueue_stage_item("watermark", {"job_id": "j", "item_id": "j"})
            await bb.delete_inflight("download", "j")
        finally:
            lease_context.reset(lease)
            revision_context.reset(revision)
        assert (await bb.get_inflight("download", "j"))["worker_id"] == "new"
        assert await redis.llen("queue:watermark") == 0


@pytest.mark.asyncio
async def test_real_lua_atomic_revision_edit_and_queue():
    fakeredis = pytest.importorskip("fakeredis.aioredis")
    from sever.core.revisions import revision_context, ObsoleteRevision
    redis = fakeredis.FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("j"), mapping={"num_chunks": "1", "target_languages": '["vi","en"]'})
    await redis.hset(chunk_key("j", 0), mapping={"stt_state": "done", "stt_fingerprint": "audioidentity",
        "segments": json.dumps([{"index": 0, "text": "old", "start": 0, "end": 1}]), "total_segments": "1"})
    await redis.hset(segment_key("j", 0, 0), mapping={"text": "old", "source_verified": "true", "source_quality_fingerprint": "audioidentity"})
    await bb.edit_segment("j", 0, 0, {"text": "operator", "start_ms": 100}, expected_revision=0)
    chunk = await bb.get_chunk_fields("j", 0)
    assert chunk["stt_state"] == "done"
    assert json.loads(chunk["segments"])[0]["text"] == "operator"
    assert json.loads(chunk["segments"])[0]["start"] == "0.1"
    segment = await bb.get_segment_fields("j", 0, 0)
    assert segment["source_verified"] == "false"
    assert segment["manual_source_text"] == "operator"
    assert (await bb.get_segment_fields("j", 0, 0))["tts_state:en"] == "pending"
    token = revision_context.set(("j", "stt", "0"))
    try:
        with pytest.raises(ObsoleteRevision):
            await bb.set_chunk_fields("j", 0, {"segments": "obsolete"})
        with pytest.raises(ObsoleteRevision):
            await bb.enqueue_stage_item("translate", {"job_id": "j", "item_id": "j:translate", "language": "vi"})
    finally:
        revision_context.reset(token)
    await bb.enqueue_stage_item("translate", {"job_id": "j", "item_id": "j:translate", "language": "vi"})
    queued = json.loads((await redis.lrange("queue:translate", 0, -1))[0])
    assert queued["revision"] == "1"
    assert await bb.cas_stage_state_for_item({"job_id": "j", "revision": "1"}, "translate", StageState.PENDING, StageState.RUNNING)
    assert not await bb.cas_stage_state_for_item({"job_id": "j", "revision": "0"}, "translate", StageState.RUNNING, StageState.DONE)
    # Execute the held-final guard in actual Lua for both legacy/default and
    # locale state fields; acquiring RUNNING must not bypass operator hold.
    await redis.hset(job_key("j"), mapping={"recovery_terminal": "true", "final_concat_state": "pending", "final_concat_state:en": "pending"})
    from sever.core.revisions import LUA_REVISION_CAS
    for state_field in ("final_concat_state", "final_concat_state:en"):
        assert await redis.eval(LUA_REVISION_CAS, 2, job_key("j"), job_key("j"),
                                "revision:final_concat", "1", state_field, "pending", "running") == 0
        assert await redis.hget(job_key("j"), state_field) == b"pending"
    # A hold arriving after acquisition does not prevent the existing owner
    # from completing under its still-current revision.
    await redis.hset(job_key("j"), "final_concat_state", "running")
    assert await redis.eval(LUA_REVISION_CAS, 2, job_key("j"), job_key("j"),
                            "revision:final_concat", "1", "final_concat_state", "running", "done") == 1
    await redis.aclose()


@pytest.mark.asyncio
async def test_edit_api_optimistic_conflict_and_queue_revision():
    from sever.api.services.jobs import edit_segment_payload
    from fastapi import HTTPException
    redis = _FakeRedis()
    await redis.hset(job_key("j"), mapping={"num_chunks": "1", "target_languages": '["vi"]'})
    await redis.hset(chunk_key("j", 0), mapping={"total_segments": "1"})
    await redis.hset(segment_key("j", 0, 0), mapping={"translated": "old"})
    body = {"expected_revision": 0, "fields": {"translated": "operator"}}
    assert (await edit_segment_payload(redis, "j", 0, 0, body))["edit_revision"] == 1
    queued = json.loads((await redis.lrange("queue:tts", 0, -1))[0])
    assert queued["revision"] == "1"
    with pytest.raises(HTTPException) as exc:
        await edit_segment_payload(redis, "j", 0, 0, body)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_operator_source_survives_recognition_cache_refresh(tmp_path):
    redis = _FakeRedis()
    worker = _worker(redis, [{"index": 0, "text": "recognized", "start": 0, "end": 1}])
    audio = tmp_path / "chunk.wav"
    audio.write_bytes(b"source bytes")
    await redis.hset(segment_key("j", 0, 0), mapping={"manual_source_text": "operator"})
    output = await worker.execute_stage(STTInput("j", 0, str(audio), ""))
    assert output.segments[0]["text"] == "operator"


@pytest.mark.asyncio
async def test_translation_edit_requeues_all_languages_under_global_revision():
    from sever.api.services.jobs import edit_segment_payload
    redis = _FakeRedis()
    await redis.hset(job_key("j"), mapping={"num_chunks": "1", "target_languages": '["vi","en"]'})
    await redis.hset(chunk_key("j", 0), mapping={"total_segments": "1", "overlay_chunk_state:en": "running"})
    await redis.hset(segment_key("j", 0, 0), mapping={"translated": "old", "tts_state:en": "running"})
    await edit_segment_payload(redis, "j", 0, 0, {"expected_revision": 0, "fields": {"translated": "manual"}})
    assert (await BlackboardClient(redis).get_segment_fields("j", 0, 0))["tts_state:en"] == "pending"
    queued = [json.loads(row) for row in await redis.lrange("queue:tts", 0, -1)]
    assert {row["language"] for row in queued} == {"vi", "en"}
    assert {row["revision"] for row in queued} == {"1"}
