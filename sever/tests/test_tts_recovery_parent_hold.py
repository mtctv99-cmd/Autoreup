from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import chunk_key, job_key, segment_key
from sever.recovery import recovery_executor as executor
from sever.recovery import tts_gap_reconciler as gap
from sever.tests.test_blackboard import _FakeRedis


async def _seed(tmp_path, *, held=False):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    audio = tmp_path / "cached.mp3"
    audio.write_bytes(b"existing-cached-audio")
    await redis.hset(job_key("held"), mapping={
        "status": "running", "target_languages": '["vi"]',
        "num_chunks": "1", "watermark_state": "done", "tts_state": "pending",
        "overlay_chunk_state": "pending", "recovery_terminal": "true" if held else "false",
        "recovery_terminal_stage": "audio_chunk", "retry_count": "1008",
    })
    source = [{"index": i, "text": f"source{i}"} for i in range(2)]
    blob = [{"index": i, "translated": f"translation{i}"} for i in range(2)]
    await redis.hset(chunk_key("held", 0), mapping={
        "segments": json.dumps(source), "translated_segments": json.dumps(blob),
        "translate_state": "pending", "overlay_chunk_state": "pending",
    })
    for i in range(2):
        await redis.hset(segment_key("held", 0, i), mapping={
            "tts_state": "pending", "translated": f"translation{i}",
            **({"audio_path": str(audio), "tts_duration_ms": "500"} if i == 0 else {}),
        })
    # Production connections decode replies; the shared fake defaults to bytes.
    original_hgetall = redis.hgetall
    async def decoded_hgetall(key):
        fields = await original_hgetall(key)
        return {(k.decode() if isinstance(k, bytes) else k):
                (v.decode() if isinstance(v, bytes) else v) for k, v in fields.items()}
    redis.hgetall = decoded_hgetall
    bb.enqueue_stage_item = AsyncMock(wraps=bb.enqueue_stage_item)
    bb.set_job_fields = AsyncMock(wraps=bb.set_job_fields)
    bb.set_chunk_fields = AsyncMock(wraps=bb.set_chunk_fields)
    bb.set_segment_fields = AsyncMock(wraps=bb.set_segment_fields)
    return redis, bb


def _assert_no_mutation(bb):
    bb.enqueue_stage_item.assert_not_awaited()
    bb.set_job_fields.assert_not_awaited()
    bb.set_chunk_fields.assert_not_awaited()
    bb.set_segment_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_held_parent_blocks_all_gap_mutations_and_preserves_cached_children(tmp_path, monkeypatch):
    redis, bb = await _seed(tmp_path, held=True)
    before = copy.deepcopy(redis._hashes)
    monkeypatch.setattr(gap, "check_stage_readiness", AsyncMock(return_value=SimpleNamespace(ready=True)))
    assert await gap.reconcile_job(bb, "held") == {"marked": 0, "tts_emitted": 0, "overlay_pushed": 0, "watermark_pushed": 0}
    assert redis._hashes == before
    _assert_no_mutation(bb)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["mark", "overlay", "watermark", "reemit", "chunk", "segment"])
async def test_direct_automatic_helpers_honor_parent_hold(tmp_path, path):
    redis, bb = await _seed(tmp_path, held=True)
    calls = {
        "mark": lambda: gap._mark_audio_ready_segments_done(bb, "held", ["vi"]),
        "overlay": lambda: gap._enqueue_ready_overlay_chunks(bb, "held", ["vi"]),
        "watermark": lambda: gap._enqueue_ready_watermark(bb, "held", {"watermark_state": "pending"}),
        "reemit": lambda: executor._reemit_missing_tts_segments(redis, bb, "held"),
        "chunk": lambda: executor._reemit_chunk_tts_segments(bb, "held", 0, ["vi"]),
        "segment": lambda: executor._reemit_segment_tts_item(bb, "held", 0, 1, "vi", {"translated": "text"}),
    }
    assert await calls[path]() == 0
    _assert_no_mutation(bb)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_parent_read_failure_or_missing_parent_fails_closed(tmp_path, missing):
    redis, bb = await _seed(tmp_path)
    bb.get_job_fields = AsyncMock(return_value={}) if missing else AsyncMock(side_effect=ConnectionError("test-only failure"))
    assert not any((await gap.reconcile_job(bb, "held")).values())
    assert await executor._reemit_missing_tts_segments(redis, bb, "held") == 0
    assert await executor._reemit_chunk_tts_segments(bb, "held", 0, ["vi"]) == 0
    assert await executor._reemit_segment_tts_item(bb, "held", 0, 1, "vi", {"translated": "text"}) == 0
    _assert_no_mutation(bb)


@pytest.mark.asyncio
async def test_nonheld_gap_keeps_mark_reemit_overlay_behavior(tmp_path, monkeypatch):
    redis, bb = await _seed(tmp_path)
    monkeypatch.setattr(gap, "check_stage_readiness", AsyncMock(return_value=SimpleNamespace(ready=True)))
    result = await gap.reconcile_job(bb, "held")
    assert result == {"marked": 1, "tts_emitted": 1, "overlay_pushed": 2, "watermark_pushed": 0}
    assert (await bb.get_segment_fields("held", 0, 0))["tts_state"] == "done"
    assert (await bb.get_chunk_fields("held", 0))["translate_state"] == "done"
    assert (await bb.get_job_fields("held"))["retry_count"] == "1008"
    # overlay chunk + final_concat lane (final barrier gap heal)
    assert bb.enqueue_stage_item.await_count == 3


@pytest.mark.asyncio
async def test_hold_arriving_during_audio_scan_stops_before_state_write(tmp_path, monkeypatch):
    _, bb = await _seed(tmp_path)
    reads = 0
    original = bb.get_job_fields
    async def parent(job_id):
        nonlocal reads
        reads += 1
        fields = await original(job_id)
        if reads >= 2:
            fields["recovery_terminal"] = "true"
        return fields
    bb.get_job_fields = parent
    assert await gap._mark_audio_ready_segments_done(bb, "held", ["vi"]) == 0
    _assert_no_mutation(bb)
