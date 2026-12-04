"""Held finals must not be restarted by routing or a previously queued item.

The same contracts run against the unit fake and a disposable Unix-socket Redis
when redis-server is installed. No configured application Redis is used.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import job_key
from sever.core.language_routing import route_missing_language_finals
from sever.tests.test_blackboard import _FakeRedis
from sever.tests.test_stage_worker_base import ConcreteTestWorker


@pytest_asyncio.fixture(params=["fake", "real"])
async def hold_redis(request, tmp_path):
    if request.param == "fake":
        yield _FakeRedis()
        return
    server = shutil.which("redis-server")
    if not server:
        pytest.skip("redis-server unavailable; isolated real Redis tests require Linux")
    import redis.asyncio as redis_async

    socket = str(tmp_path / "redis.sock")
    process = subprocess.Popen(
        [server, "--port", "0", "--unixsocket", socket, "--unixsocketperm", "700",
         "--save", "", "--appendonly", "no", "--dir", str(tmp_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    client = redis_async.Redis(unix_socket_path=socket)
    try:
        for _ in range(100):
            try:
                await client.ping()
                break
            except (ConnectionError, redis_async.ConnectionError):
                if process.poll() is not None:
                    pytest.fail("disposable Redis exited before readiness")
                await asyncio.sleep(0.02)
        else:
            pytest.fail("disposable Redis did not become ready")
        yield client
    finally:
        await client.aclose()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def _lane(language):
    return "final_concat" + (f":{language}" if language != "vi" else "")


async def _snapshot(redis):
    return (
        await redis.hgetall("job:j"), await redis.hgetall("chunk:j:0"),
        await redis.hgetall("segment:j:0:0"),
        await redis.lrange("queue:final_concat", 0, -1),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["failed", "retry_scheduled", "pending"])
@pytest.mark.parametrize("language", ["vi", "km", "th"])
async def test_held_final_routing_requeue_and_claim_are_noops(hold_redis, monkeypatch, tmp_path, state, language):
    redis = hold_redis
    bb = BlackboardClient(redis)
    field = "final_concat_state" + (f":{language}" if language != "vi" else "")
    sibling = "final_concat_state:th" if language != "th" else "final_concat_state:km"
    artifact = tmp_path / "cached-audio.bin"
    artifact.write_bytes(b"existing-artifact")
    fields = {"status": "running", field: state, "retry_count": "32",
              "audio_chunk_state": "done", "translate_state": "done",
              "overlay_chunk_path": str(artifact), sibling: "running"}
    await redis.hset(job_key("j"), mapping=fields)
    await redis.hset("chunk:j:0", mapping={"stt_state": "done", "translated_text": "cached"})
    await redis.hset("segment:j:0:0", mapping={"tts_state": "done", "tts_path": "cached"})
    payload = {"job_id": "j", "item_id": f"j:{language}", "language": language}
    await redis.rpush("queue:final_concat", json.dumps(payload))
    # The item predates the hold, so guarding the enqueue producer alone cannot suffice.
    await bb.set_job_fields("j", {"recovery_terminal": "true",
                                  "recovery_terminal_stage": "final_concat:km"})
    before = await _snapshot(redis)
    readiness = AsyncMock(side_effect=AssertionError("held routing must not inspect/repair inputs"))
    monkeypatch.setattr("sever.core.language_routing.check_stage_readiness", readiness)
    for _ in range(2):
        assert await route_missing_language_finals(bb, AsyncMock(), "j", 1, [language]) == {
            "final": [], "overlay_chunks": 0, "translate": []}
        assert not await bb.schedule_stage_recovery(
            "j", _lane(language), StageState(state), payload=payload)
        assert not await bb.schedule_stage_recovery(
            "j", _lane(language), StageState(state), next_state=StageState.PENDING)
        for expected in (StageState.PENDING, StageState.RETRY_SCHEDULED):
            assert not await bb.cas_stage_state_for_item(payload, "final_concat", expected, StageState.RUNNING)
        assert await _snapshot(redis) == before
        assert artifact.read_bytes() == b"existing-artifact"
    readiness.assert_not_awaited()


@pytest.mark.asyncio
async def test_hold_arriving_after_routing_read_is_checked_atomically(hold_redis, monkeypatch):
    from types import SimpleNamespace

    bb = BlackboardClient(hold_redis)
    await bb.set_job_fields("j", {"status": "running", "final_concat_state:km": "failed"})

    async def ready_then_hold(*args, **kwargs):
        await bb.set_job_fields("j", {"recovery_terminal": "true"})
        return SimpleNamespace(ready=True)

    monkeypatch.setattr("sever.core.language_routing.check_stage_readiness", ready_then_hold)
    assert await route_missing_language_finals(bb, AsyncMock(), "j", 1, ["km"]) == {
        "final": [], "overlay_chunks": 0, "translate": []}
    assert (await bb.get_job_fields("j"))["final_concat_state:km"] == "failed"
    assert await hold_redis.lrange("queue:final_concat", 0, -1) == []


@pytest.mark.asyncio
async def test_hold_after_inflight_claim_prevents_worker_execution(hold_redis):
    bb = BlackboardClient(hold_redis)
    await bb.set_job_fields("j", {"status": "running", "final_concat_state:th": "pending"})
    inflight = AsyncMock()

    async def claim_then_hold(*args, **kwargs):
        await bb.set_job_fields("j", {"recovery_terminal": "true"})
        return True

    inflight.claim.side_effect = claim_then_hold
    worker = ConcreteTestWorker(
        redis=hold_redis, blackboard=bb, queue_consumer=AsyncMock(), heartbeat=AsyncMock(),
        inflight=inflight, metrics=AsyncMock(), stage="final_concat",
        queue_name="queue:final_concat", worker_id="test-owner", event_emitter=AsyncMock())
    worker.load_input = AsyncMock()
    worker.execute_stage = AsyncMock()
    worker.persist_failed = AsyncMock()
    await worker._process_item({"job_id": "j", "item_id": "j:th", "language": "th"})
    worker.load_input.assert_not_awaited()
    worker.execute_stage.assert_not_awaited()
    worker.persist_failed.assert_not_awaited()
    inflight.release.assert_awaited_once_with("final_concat", "j:th")
    assert await bb.get_job_fields("j") == {
        "status": "running", "final_concat_state:th": "pending", "recovery_terminal": "true"}


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", [StageState.DONE, StageState.FAILED])
async def test_hold_after_acquisition_allows_active_owner_completion(hold_redis, completion):
    bb = BlackboardClient(hold_redis)
    await bb.set_job_fields("j", {"status": "running", "final_concat_state:km": "pending"})
    item = {"job_id": "j", "item_id": "j:km", "language": "km"}
    assert await bb.cas_stage_state_for_item(item, "final_concat", StageState.PENDING, StageState.RUNNING)
    await bb.set_job_fields("j", {"recovery_terminal": "true"})
    assert await bb.cas_stage_state_for_item(item, "final_concat", StageState.RUNNING, completion)
    assert await bb.get_job_fields("j") == {
        "status": "running", "final_concat_state:km": completion.value, "recovery_terminal": "true"}


@pytest.mark.asyncio
async def test_operator_hold_and_atomic_manual_retry_contract(hold_redis):
    bb = BlackboardClient(hold_redis)
    await bb.set_job_fields("j", {"status": "running", "final_concat_state": "failed"})
    assert await bb.schedule_stage_recovery(
        "j", "final_concat", StageState.FAILED, next_state=StageState.FAILED,
        updates={"recovery_terminal": "true", "recovery_terminal_stage": "final_concat"})
    held = await bb.get_job_fields("j")
    payload = {"job_id": "j", "item_id": "j:vi", "language": "vi"}
    # A rejected manual request must not clear the hold before ownership/state validation.
    assert not await bb.schedule_stage_recovery(
        "j", "final_concat", StageState.PENDING, payload=payload,
        clear_fields=("recovery_terminal", "recovery_terminal_stage"))
    assert await bb.get_job_fields("j") == held
    assert await hold_redis.lrange("queue:final_concat", 0, -1) == []
    assert await bb.schedule_stage_recovery(
        "j", "final_concat", StageState.FAILED, payload=payload,
        clear_fields=("recovery_terminal", "recovery_terminal_stage"))
    assert "recovery_terminal" not in await bb.get_job_fields("j")
    assert await bb.cas_stage_state_for_item(
        payload, "final_concat", StageState.RETRY_SCHEDULED, StageState.RUNNING)
