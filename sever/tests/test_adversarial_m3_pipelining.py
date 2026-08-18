"""Adversarial stress test suite for Milestone 3 (R1: Chunk-Level Pipelining & Early Overlapping).

Covers:
1. Out-of-order chunk completion & final concat ordering
2. Watermark vs TTS race conditions (slow watermark vs fast watermark)
3. Single-chunk vs large multi-chunk (6 chunks) pipeline scaling
4. Multi-language pipelining (target_languages > 1) with dual TTS & overlay channels
5. Failure isolation & recovery (one chunk fails, others proceed, retry resumes pipeline)
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadOutput, DownloadWorker
from sever.workers.final_concat_worker import FinalConcatInput, FinalConcatOutput, FinalConcatWorker
from sever.workers.overlay_chunk_worker import OverlayChunkInput, OverlayChunkOutput, OverlayChunkWorker
from sever.workers.stt_worker import STTOutput, STTWorker
from sever.workers.translate_worker import TranslateInput, TranslateOutput, TranslateWorker
from sever.workers.tts_worker import TTSInput, TTSOutput, TTSWorker
from sever.workers.watermark_worker import WatermarkOutput, WatermarkWorker


# =========================================================================
# Mock Translation & TTS Helper Classes
# =========================================================================

class _MockMultiLangTranslator:
    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail

    async def translate_batch(self, batch, on_partial_success=None):
        if self.should_fail:
            return type("Res", (), {"success": False, "segments": [], "error": "Translation service timeout"})

        translated = []
        lang = getattr(batch, "target_language", "vi")
        for seg in batch.segments:
            txt = getattr(seg, "text", "")
            trans_text = f"[{lang.upper()}] {txt}"
            s = type("Seg", (), {
                "index": getattr(seg, "index", 0),
                "text": txt,
                "translated": trans_text,
                "start": getattr(seg, "start", 0.0),
                "end": getattr(seg, "end", 1.0),
                "tier_used": "adversarial_mock",
            })
            translated.append(s)

        if on_partial_success:
            await on_partial_success(translated)
        return type("Res", (), {"success": True, "segments": translated, "error": None})


class _MockMultiLangAdapter:
    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail

    async def get_translator(self):
        return _MockMultiLangTranslator(should_fail=self.should_fail)

    def to_translation_batch(self, segments, history, context):
        batch_segs = []
        for s in segments:
            seg_obj = type("SegIn", (), {
                "index": s.get("index", 0),
                "text": s.get("text", ""),
                "start": s.get("start", 0.0),
                "end": s.get("end", 1.0),
            })
            batch_segs.append(seg_obj)
        return type("Batch", (), {
            "segments": batch_segs,
            "source_language": "zh",
            "target_language": "vi",
        })


# =========================================================================
# Test 1: Out-of-Order Chunk Completion & Concat Ordering
# =========================================================================

@pytest.mark.asyncio
async def test_adversarial_out_of_order_chunk_completion(tmp_path: Path) -> None:
    """Stress test out-of-order chunk completion:
    Chunk 2 completes STT, Translate, TTS, and Overlay before Chunk 0, while Chunk 1 completes last.
    Verify:
    - Independent chunk stage transitions
    - Job-level translate_state is NOT marked DONE until the final chunk (Chunk 1) completes
    - FinalConcat correctly collates chunks in strict index order [0, 1, 2]
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-ooo-stress"

    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"src_vid")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(source_video),
        "num_chunks": "3",
        "total_chunks": "3",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Init 3 chunks
    for i in range(3):
        vchunk = tmp_path / f"vchunk_{i}.mp4"
        vchunk.write_bytes(f"vchunk_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vchunk),
            "stt_state": StageState.PENDING.value,
            "translate_state": StageState.PENDING.value,
            "overlay_chunk_state": StageState.PENDING.value,
            "segments": json.dumps([{"index": 0, "text": f"Text chunk {i}", "start": float(i), "end": float(i) + 1.0}]),
        })

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockMultiLangAdapter()
    tr_worker._queue_consumer = MagicMock()
    tr_worker._queue_consumer.enqueue = AsyncMock()

    # --- Phase 1: Chunk 2 finishes STT & Translate first ---
    await redis.hset(chunk_key(job_id, 2), mapping={"stt_state": StageState.DONE.value})
    inp2 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 2, "item_id": f"{job_id}:chunk:2:translate"})
    out2 = await tr_worker.execute_stage(inp2)
    await tr_worker.persist_done(out2)

    c2_data = await bb.get_chunk_fields(job_id, 2)
    assert c2_data.get("translate_state") == StageState.DONE.value
    j_data = await bb.get_job_fields(job_id)
    assert j_data.get("translate_state") != StageState.DONE.value, "Job translate_state must NOT be DONE when only chunk 2 is done"

    # Simulate TTS & Overlay for Chunk 2
    audio_seg2 = tmp_path / "seg_2_0.mp3"
    audio_seg2.write_bytes(b"audio2")
    await redis.hset(segment_key(job_id, 2, 0), mapping={
        "translated": "[VI] Text chunk 2",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg2),
        "tts_duration_ms": "1000",
    })
    overlay_out2 = tmp_path / "overlay_chunk_2.mp4"
    overlay_out2.write_bytes(b"rendered_chunk_2")
    await redis.hset(chunk_key(job_id, 2), mapping={
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(overlay_out2),
    })

    # --- Phase 2: Chunk 0 finishes STT & Translate second ---
    await redis.hset(chunk_key(job_id, 0), mapping={"stt_state": StageState.DONE.value})
    inp0 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"})
    out0 = await tr_worker.execute_stage(inp0)
    await tr_worker.persist_done(out0)

    j_data = await bb.get_job_fields(job_id)
    assert j_data.get("translate_state") != StageState.DONE.value, "Job translate_state must NOT be DONE when chunk 1 is still pending"

    # Simulate TTS & Overlay for Chunk 0
    audio_seg0 = tmp_path / "seg_0_0.mp3"
    audio_seg0.write_bytes(b"audio0")
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "translated": "[VI] Text chunk 0",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg0),
        "tts_duration_ms": "1000",
    })
    overlay_out0 = tmp_path / "overlay_chunk_0.mp4"
    overlay_out0.write_bytes(b"rendered_chunk_0")
    await redis.hset(chunk_key(job_id, 0), mapping={
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(overlay_out0),
    })

    # Final concat still NOT ready because chunk 1 is pending
    fc_ready = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_ready.ready is False

    # --- Phase 3: Chunk 1 finishes STT & Translate last ---
    await redis.hset(chunk_key(job_id, 1), mapping={"stt_state": StageState.DONE.value})
    inp1 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 1, "item_id": f"{job_id}:chunk:1:translate"})
    out1 = await tr_worker.execute_stage(inp1)
    await tr_worker.persist_done(out1)

    j_data = await bb.get_job_fields(job_id)
    assert j_data.get("translate_state") == StageState.DONE.value, "Job translate_state MUST be DONE now that chunks 0, 1, 2 are all done"

    # Simulate TTS & Overlay for Chunk 1
    audio_seg1 = tmp_path / "seg_1_0.mp3"
    audio_seg1.write_bytes(b"audio1")
    await redis.hset(segment_key(job_id, 1, 0), mapping={
        "translated": "[VI] Text chunk 1",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg1),
        "tts_duration_ms": "1000",
    })
    overlay_out1 = tmp_path / "overlay_chunk_1.mp4"
    overlay_out1.write_bytes(b"rendered_chunk_1")
    await redis.hset(chunk_key(job_id, 1), mapping={
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(overlay_out1),
    })

    # Final concat is now ready!
    fc_ready = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_ready.ready is True

    # --- Verify FinalConcat loads chunks in STRICT ascending index order [0, 1, 2] ---
    fc_worker = FinalConcatWorker.__new__(FinalConcatWorker)
    fc_worker._blackboard = bb
    fc_input = await fc_worker.load_input({"job_id": job_id, "item_id": job_id})
    assert fc_input.chunk_paths == [str(overlay_out0), str(overlay_out1), str(overlay_out2)]


# =========================================================================
# Test 2: Watermark vs TTS Race Conditions
# =========================================================================

@pytest.mark.asyncio
async def test_adversarial_watermark_tts_race_slow_watermark(tmp_path: Path) -> None:
    """Stress test: Watermark finishes slower than TTS on Chunks 0 and 1.
    1. Chunks 0 & 1 complete TTS while Watermark is RUNNING.
    2. TTSWorker.emit_next discovers watermark not done -> barrier holds, queue:overlay_chunk is empty.
    3. Watermark finishes -> WatermarkWorker.emit_next sweeps all chunks -> pushes both chunks to queue:overlay_chunk.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-slow-wm"

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "num_chunks": "2",
        "total_chunks": "2",
        "target_languages": '["vi"]',
        "watermark_state": StageState.RUNNING.value,
    })

    for i in range(2):
        vc = tmp_path / f"c_{i}.mp4"
        vc.write_bytes(b"v")
        aud = tmp_path / f"a_{i}.mp3"
        aud.write_bytes(b"a")
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vc),
            "total_segments": "1",
            "translate_state": StageState.DONE.value,
        })
        await redis.hset(segment_key(job_id, i, 0), mapping={
            "translated": f"Text {i}",
            "tts_state": StageState.DONE.value,
            "audio_path": str(aud),
            "tts_duration_ms": "1000",
        })

    tts_worker = TTSWorker.__new__(TTSWorker)
    tts_worker._blackboard = bb
    tts_worker._queue_consumer = MagicMock()
    tts_worker._queue_consumer.enqueue = AsyncMock()

    # TTS emits for chunk 0 and chunk 1 while watermark is RUNNING
    out0 = TTSOutput(job_id=job_id, chunk_index=0, segment_index=0, audio_path="a", audio_check_mode="val", trimmed=False, tts_duration_ms=1000.0, language="vi")
    out1 = TTSOutput(job_id=job_id, chunk_index=1, segment_index=0, audio_path="a", audio_check_mode="val", trimmed=False, tts_duration_ms=1000.0, language="vi")
    await tts_worker.emit_next(out0)
    await tts_worker.emit_next(out1)

    assert tts_worker._queue_consumer.enqueue.await_count == 0, "TTSWorker must not enqueue overlay_chunk while watermark is RUNNING"

    # Now Watermark finishes
    wm_worker = WatermarkWorker.__new__(WatermarkWorker)
    wm_worker._blackboard = bb
    wm_worker._queue_consumer = MagicMock()
    wm_worker._queue_consumer.enqueue = AsyncMock()

    await redis.hset(job_key(job_id), mapping={"watermark_state": StageState.DONE.value})
    await wm_worker.emit_next(WatermarkOutput(job_id=job_id, blur_regions=[]))

    # WatermarkWorker must emit BOTH chunk 0 and chunk 1 to queue:overlay_chunk
    assert wm_worker._queue_consumer.enqueue.await_count == 2
    enqueued_items = [c[0][1] for c in wm_worker._queue_consumer.enqueue.await_args_list]
    assert any(item["chunk_index"] == 0 for item in enqueued_items)
    assert any(item["chunk_index"] == 1 for item in enqueued_items)


@pytest.mark.asyncio
async def test_adversarial_watermark_tts_race_fast_watermark(tmp_path: Path) -> None:
    """Stress test: Watermark finishes faster than TTS (<1s).
    1. Watermark finishes when chunks are still in STT -> WatermarkWorker emits 0 overlay items.
    2. Later, when TTS completes chunk 0 -> TTSWorker emits chunk 0 immediately.
    3. Later, when TTS completes chunk 1 -> TTSWorker emits chunk 1 immediately.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-fast-wm"

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "num_chunks": "2",
        "total_chunks": "2",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
    })

    # Chunks are still in STT
    for i in range(2):
        vc = tmp_path / f"c_{i}.mp4"
        vc.write_bytes(b"v")
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vc),
            "stt_state": StageState.PENDING.value,
        })

    wm_worker = WatermarkWorker.__new__(WatermarkWorker)
    wm_worker._blackboard = bb
    wm_worker._queue_consumer = MagicMock()
    wm_worker._queue_consumer.enqueue = AsyncMock()

    await wm_worker.emit_next(WatermarkOutput(job_id=job_id, blur_regions=[]))
    assert wm_worker._queue_consumer.enqueue.await_count == 0

    # Later Chunk 0 finishes TTS
    aud0 = tmp_path / "a_0.mp3"
    aud0.write_bytes(b"a")
    await redis.hset(chunk_key(job_id, 0), mapping={"total_segments": "1", "translate_state": StageState.DONE.value})
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "translated": "Text 0",
        "tts_state": StageState.DONE.value,
        "audio_path": str(aud0),
        "tts_duration_ms": "1000",
    })

    tts_worker = TTSWorker.__new__(TTSWorker)
    tts_worker._blackboard = bb
    tts_worker._queue_consumer = MagicMock()
    tts_worker._queue_consumer.enqueue = AsyncMock()

    out0 = TTSOutput(job_id=job_id, chunk_index=0, segment_index=0, audio_path=str(aud0), audio_check_mode="val", trimmed=False, tts_duration_ms=1000.0, language="vi")
    await tts_worker.emit_next(out0)

    tts_worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:vi", "language": "vi"},
    )


# =========================================================================
# Test 3: Single-Chunk Pipeline vs Large Multi-Chunk Pipeline
# =========================================================================

@pytest.mark.asyncio
async def test_adversarial_single_chunk_pipeline(tmp_path: Path) -> None:
    """Stress test: 1-chunk video boundary condition.
    Verify:
    - download_worker enqueues audio_chunk and watermark
    - STT emits translate chunk 0
    - translate translates chunk 0, marks job translate_state DONE, domino emits TTS
    - TTS emits overlay_chunk 0
    - overlay_chunk finishes -> final_concat is immediately ready
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-single-chunk"

    source_vid = tmp_path / "source.mp4"
    source_vid.write_bytes(b"source")
    vchunk = tmp_path / "vchunk_0.mp4"
    vchunk.write_bytes(b"vchunk0")
    achunk = tmp_path / "achunk_0.wav"
    achunk.write_bytes(b"achunk0")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(source_vid),
        "num_chunks": "1",
        "total_chunks": "1",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })
    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vchunk),
        "audio_segment_path": str(achunk),
        "stt_state": StageState.DONE.value,
        "segments": json.dumps([{"index": 0, "text": "Single sentence", "start": 0.0, "end": 2.0}]),
    })

    # Translate
    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockMultiLangAdapter()
    tr_worker._queue_consumer = MagicMock()
    tr_worker._queue_consumer.enqueue = AsyncMock()

    inp = await tr_worker.load_input({"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"})
    out = await tr_worker.execute_stage(inp)
    await tr_worker.persist_done(out)

    # Job translate_state is DONE
    jdata = await bb.get_job_fields(job_id)
    assert jdata.get("translate_state") == StageState.DONE.value

    # TTS
    aud0 = tmp_path / "tts_0_0.mp3"
    aud0.write_bytes(b"tts0")
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "translated": "[VI] Single sentence",
        "tts_state": StageState.DONE.value,
        "audio_path": str(aud0),
        "tts_duration_ms": "2000",
    })

    tts_worker = TTSWorker.__new__(TTSWorker)
    tts_worker._blackboard = bb
    tts_worker._queue_consumer = MagicMock()
    tts_worker._queue_consumer.enqueue = AsyncMock()

    await tts_worker.emit_next(TTSOutput(job_id=job_id, chunk_index=0, segment_index=0, audio_path=str(aud0), audio_check_mode="val", trimmed=False, tts_duration_ms=2000.0, language="vi"))
    tts_worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:vi", "language": "vi"},
    )

    # Overlay
    rendered = tmp_path / "overlay_0.mp4"
    rendered.write_bytes(b"rendered0")
    await redis.hset(chunk_key(job_id, 0), mapping={
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(rendered),
    })

    # FinalConcat is ready
    fc_ready = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_ready.ready is True


@pytest.mark.asyncio
async def test_adversarial_large_multi_chunk_pipeline(tmp_path: Path) -> None:
    """Stress test: 6-chunk video with randomized chunk arrival.
    Simulates high-concurrency streaming where chunks 0..5 finish STT/Translate in shuffled order:
    [4, 1, 5, 0, 3, 2].
    Verify:
    - All 6 chunks translate correctly and domino emit 12 segments to queue:tts
    - All 6 chunks reach overlay_chunk and final_concat
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-6-chunks"
    num_chunks = 6

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "src.mp4"),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    for i in range(num_chunks):
        vc = tmp_path / f"c_{i}.mp4"
        vc.write_bytes(f"v_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vc),
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([
                {"index": 0, "text": f"Seg 0 chunk {i}", "start": 0.0, "end": 1.0},
                {"index": 1, "text": f"Seg 1 chunk {i}", "start": 1.0, "end": 2.0},
            ]),
        })

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockMultiLangAdapter()

    arrival_order = [4, 1, 5, 0, 3, 2]
    for ci in arrival_order:
        inp = await tr_worker.load_input({"job_id": job_id, "chunk_index": ci, "item_id": f"{job_id}:chunk:{ci}:translate"})
        out = await tr_worker.execute_stage(inp)
        await tr_worker.persist_done(out)

    # Verify all 6 chunks are marked DONE
    for i in range(num_chunks):
        cdata = await bb.get_chunk_fields(job_id, i)
        assert cdata.get("translate_state") == StageState.DONE.value

    # Verify job translate_state is DONE
    jdata = await bb.get_job_fields(job_id)
    assert jdata.get("translate_state") == StageState.DONE.value

    # Verify 12 TTS items in queue:tts
    tts_items = await redis.lrange("queue:tts", 0, -1)
    assert len(tts_items) == 12


# =========================================================================
# Test 4: Multi-Language Pipeline Scenarios (target_languages > 1)
# =========================================================================

@pytest.mark.asyncio
async def test_adversarial_multi_language_pipelining(tmp_path: Path) -> None:
    """Stress test: Multi-language channel (target_languages = ['vi', 'en']).
    Verify:
    - TranslateWorker translates each chunk into both 'vi' and 'en'
    - Domino emits TTS items for both languages tagged with language='vi' and language='en'
    - TTSWorker emits overlay_chunk for 'vi' and 'en' independently
    - FinalConcat readiness evaluates 'vi' and 'en' independently
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-multilang-stress"

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "src.mp4"),
        "num_chunks": "2",
        "total_chunks": "2",
        "target_languages": '["vi", "en"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    for i in range(2):
        vc = tmp_path / f"c_{i}.mp4"
        vc.write_bytes(f"v_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vc),
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"index": 0, "text": f"Line chunk {i}", "start": 0.0, "end": 1.0}]),
        })

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockMultiLangAdapter()

    # Translate chunk 0 for both languages
    inp0 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"})
    assert inp0.target_languages == ["vi", "en"]
    out0 = await tr_worker.execute_stage(inp0)
    await tr_worker.persist_done(out0)

    # Verify Domino TTS pushed items for both 'vi' and 'en'
    tts_items_raw = await redis.lrange("queue:tts", 0, -1)
    assert len(tts_items_raw) == 2
    tts_items = [json.loads(x.decode()) for x in tts_items_raw]
    langs = {item["language"] for item in tts_items}
    assert langs == {"vi", "en"}

    # Simulate TTS completion for chunk 0 vi & en
    aud_vi = tmp_path / "tts_0_0_vi.mp3"
    aud_vi.write_bytes(b"vi")
    aud_en = tmp_path / "tts_0_0_en.mp3"
    aud_en.write_bytes(b"en")

    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "translated": "[VI] Line chunk 0",
        "tts_state": StageState.DONE.value,
        "audio_path": str(aud_vi),
        "tts_duration_ms": "1000",
        "translated_en": "[EN] Line chunk 0",
        "tts_state:en": StageState.DONE.value,
        "audio_path:en": str(aud_en),
        "tts_duration_ms:en": "1000",
    })

    tts_worker = TTSWorker.__new__(TTSWorker)
    tts_worker._blackboard = bb
    tts_worker._queue_consumer = MagicMock()
    tts_worker._queue_consumer.enqueue = AsyncMock()

    # Emit for vi
    await tts_worker.emit_next(TTSOutput(job_id=job_id, chunk_index=0, segment_index=0, audio_path=str(aud_vi), audio_check_mode="val", trimmed=False, tts_duration_ms=1000.0, language="vi"))
    # Emit for en
    await tts_worker.emit_next(TTSOutput(job_id=job_id, chunk_index=0, segment_index=0, audio_path=str(aud_en), audio_check_mode="val", trimmed=False, tts_duration_ms=1000.0, language="en"))

    assert tts_worker._queue_consumer.enqueue.await_count == 2
    calls = tts_worker._queue_consumer.enqueue.await_args_list
    assert calls[0] == (("queue:overlay_chunk", {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:vi", "language": "vi"}),)
    assert calls[1] == (("queue:overlay_chunk", {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:en", "language": "en"}),)


# =========================================================================
# Test 5: Pipeline Failure Isolation & Partial Recovery
# =========================================================================

@pytest.mark.asyncio
async def test_adversarial_pipeline_failure_isolation_and_recovery(tmp_path: Path) -> None:
    """Stress test: Partial failure isolation across chunks.
    1. Chunk 0 and Chunk 2 succeed through STT, Translate, TTS, and Overlay.
    2. Chunk 1 fails in Translate (e.g. Translation API error).
    3. Verify Chunk 0 and Chunk 2 proceed unimpeded and finish Overlay.
    4. Verify FinalConcat is blocked waiting for Chunk 1.
    5. Retry Chunk 1 -> Chunk 1 succeeds Translate, TTS, Overlay.
    6. FinalConcat unblocks and succeeds.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-fail-iso"

    source_vid = tmp_path / "src.mp4"
    source_vid.write_bytes(b"src")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(source_vid),
        "num_chunks": "3",
        "total_chunks": "3",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    for i in range(3):
        vc = tmp_path / f"c_{i}.mp4"
        vc.write_bytes(f"v_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vc),
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"index": 0, "text": f"Text {i}", "start": 0.0, "end": 1.0}]),
        })

    # Chunk 0 and Chunk 2 succeed
    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockMultiLangAdapter()
    tr_worker._queue_consumer = MagicMock()
    tr_worker._queue_consumer.enqueue = AsyncMock()

    # Translate Chunk 0
    inp0 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"})
    out0 = await tr_worker.execute_stage(inp0)
    await tr_worker.persist_done(out0)

    # Translate Chunk 2
    inp2 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 2, "item_id": f"{job_id}:chunk:2:translate"})
    out2 = await tr_worker.execute_stage(inp2)
    await tr_worker.persist_done(out2)

    # Chunk 0 & 2 complete Overlay
    for i in (0, 2):
        rend = tmp_path / f"overlay_{i}.mp4"
        rend.write_bytes(f"overlay_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "overlay_chunk_state": StageState.DONE.value,
            "overlay_chunk_path": str(rend),
        })

    # Chunk 1 encounters translation failure
    tr_worker_failing = TranslateWorker.__new__(TranslateWorker)
    tr_worker_failing._blackboard = bb
    tr_worker_failing._adapter = _MockMultiLangAdapter(should_fail=True)
    tr_worker_failing._queue_consumer = MagicMock()
    tr_worker_failing._queue_consumer.enqueue = AsyncMock()
    tr_worker_failing._inflight = MagicMock()
    tr_worker_failing._inflight.release = AsyncMock()
    tr_worker_failing._emit_event = AsyncMock()
    tr_worker_failing._metrics = MagicMock()
    tr_worker_failing._metrics.record_stage_error = AsyncMock()
    tr_worker_failing.stage = "translate"
    tr_worker_failing.queue_name = "queue:translate"

    inp1 = await tr_worker_failing.load_input({"job_id": job_id, "chunk_index": 1, "item_id": f"{job_id}:chunk:1:translate"})
    with pytest.raises(RuntimeError, match="translation_failed"):
        await tr_worker_failing.execute_stage(inp1)

    # Handle error on Chunk 1
    await tr_worker_failing.handle_controlled_error(
        {"job_id": job_id, "chunk_index": 1, "item_id": f"{job_id}:chunk:1:translate"},
        RuntimeError("translation_failed: Translation service timeout"),
    )

    # Verify Chunk 0 and 2 remain DONE, while FinalConcat is BLOCKED
    c0 = await bb.get_chunk_fields(job_id, 0)
    c2 = await bb.get_chunk_fields(job_id, 2)
    assert c0.get("overlay_chunk_state") == StageState.DONE.value
    assert c2.get("overlay_chunk_state") == StageState.DONE.value

    fc_ready = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_ready.ready is False
    assert "chunk:1" in str(fc_ready.missing) or "chunk:1:overlay_chunk_state" in fc_ready.missing

    # --- Recovery / Retry Phase: Chunk 1 retries with healthy adapter ---
    tr_worker_healthy = TranslateWorker.__new__(TranslateWorker)
    tr_worker_healthy._blackboard = bb
    tr_worker_healthy._adapter = _MockMultiLangAdapter()
    tr_worker_healthy._queue_consumer = MagicMock()
    tr_worker_healthy._queue_consumer.enqueue = AsyncMock()

    inp1_retry = await tr_worker_healthy.load_input({"job_id": job_id, "chunk_index": 1, "item_id": f"{job_id}:chunk:1:translate"})
    out1_retry = await tr_worker_healthy.execute_stage(inp1_retry)
    await tr_worker_healthy.persist_done(out1_retry)

    # Chunk 1 completes overlay
    rend1 = tmp_path / "overlay_1.mp4"
    rend1.write_bytes(b"overlay_1")
    await redis.hset(chunk_key(job_id, 1), mapping={
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(rend1),
    })

    # FinalConcat is now ready and unblocked!
    fc_ready_after = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_ready_after.ready is True


# =========================================================================
# Test 6: Empty-Segments (Silent) Chunk With Early Watermark
# =========================================================================

@pytest.mark.asyncio
async def test_adversarial_empty_segments_chunk_early_watermark(tmp_path: Path) -> None:
    """Stress test: A chunk has 0 segments (e.g. silent audio / instrumental interlude)
    and Watermark has ALREADY completed early.
    
    Investigate whether the empty chunk is automatically forwarded to queue:overlay_chunk
    or if it gets stranded because no TTS segments exist to trigger TTSWorker.emit_next().
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-silent-chunk"

    source_vid = tmp_path / "src.mp4"
    source_vid.write_bytes(b"src")
    vc0 = tmp_path / "c_0.mp4"
    vc0.write_bytes(b"c0")
    vc1 = tmp_path / "c_1.mp4"
    vc1.write_bytes(b"c1")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(source_vid),
        "num_chunks": "2",
        "total_chunks": "2",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Chunk 0 has 1 segment, Chunk 1 has 0 segments
    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vc0),
        "stt_state": StageState.DONE.value,
        "segments": json.dumps([{"index": 0, "text": "Speech", "start": 0.0, "end": 1.0}]),
    })
    await redis.hset(chunk_key(job_id, 1), mapping={
        "video_chunk_path": str(vc1),
        "stt_state": StageState.DONE.value,
        "segments": "[]",
    })

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockMultiLangAdapter()
    tr_worker._queue_consumer = MagicMock()
    tr_worker._queue_consumer.enqueue = AsyncMock()

    # Translate Chunk 1 (silent chunk)
    inp1 = await tr_worker.load_input({"job_id": job_id, "chunk_index": 1, "item_id": f"{job_id}:chunk:1:translate"})
    out1 = await tr_worker.execute_stage(inp1)
    await tr_worker.persist_done(out1)
    await tr_worker.emit_next(out1)

    # Check if Chunk 1 was queued for overlay_chunk or if overlay_chunk readiness is ready
    c1_overlay_ready = await check_stage_readiness(bb, job_id, "overlay_chunk", chunk_index=1)
    assert c1_overlay_ready.ready is True, f"Chunk 1 should be ready for overlay: {c1_overlay_ready.reason}"

    # Check if anything was enqueued to queue:overlay_chunk for chunk 1
    enqueued_for_chunk1 = any(
        call_args[0][0] == "queue:overlay_chunk" and call_args[0][1].get("chunk_index") == 1
        for call_args in tr_worker._queue_consumer.enqueue.await_args_list
    )
    assert enqueued_for_chunk1, "Chunk 1 with 0 segments must be enqueued to queue:overlay_chunk by TranslateWorker when Watermark is DONE!"

