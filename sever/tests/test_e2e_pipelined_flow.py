"""End-to-end simulated pipelined flow tests for Milestone 3 (R1).

Verifies multi-chunk overlapping stage execution and Redis Blackboard state safety.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadOutput, DownloadWorker
from sever.workers.final_concat_worker import FinalConcatWorker
from sever.workers.overlay_chunk_worker import OverlayChunkOutput, OverlayChunkWorker
from sever.workers.stt_worker import STTOutput, STTWorker
from sever.workers.translate_worker import TranslateInput, TranslateOutput, TranslateWorker
from sever.workers.tts_worker import TTSOutput, TTSWorker
from sever.workers.watermark_worker import WatermarkOutput, WatermarkWorker


@pytest.mark.asyncio
async def test_e2e_pipelined_flow_multi_chunk_overlap(tmp_path: Path) -> None:
    """Full 4-chunk pipelining test: chunk 0 reaches overlay_chunk while chunk 3 is still pending STT."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-e2e-4ch"

    # Setup job files
    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(b"source_video_data")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(source_video),
        "num_chunks": "4",
        "total_chunks": "4",
        "target_languages": '["vi"]',
        "download_state": StageState.DONE.value,
    })

    # Initialize 4 chunks in Redis
    for i in range(4):
        vchunk = tmp_path / f"chunk_{i}.mp4"
        vchunk.write_bytes(f"vchunk_{i}".encode())
        achunk = tmp_path / f"chunk_{i}.wav"
        achunk.write_bytes(f"achunk_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vchunk),
            "audio_segment_path": str(achunk),
            "stt_state": StageState.PENDING.value,
            "translate_state": StageState.PENDING.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })

    # Step 1: DownloadWorker emits next -> enqueues audio_chunk and watermark
    dl_worker = DownloadWorker.__new__(DownloadWorker)
    dl_worker._queue_consumer = MagicMock()
    dl_worker._queue_consumer.enqueue = AsyncMock()
    await dl_worker.emit_next(DownloadOutput(job_id=job_id, video_path=str(source_video), duration=240.0))
    assert dl_worker._queue_consumer.enqueue.await_count == 2

    # Step 2: WatermarkWorker completes early (< 1s)
    wm_worker = WatermarkWorker.__new__(WatermarkWorker)
    wm_worker._blackboard = bb
    wm_worker._queue_consumer = MagicMock()
    wm_worker._queue_consumer.enqueue = AsyncMock()
    await redis.hset(job_key(job_id), mapping={"watermark_state": StageState.DONE.value})
    await wm_worker.emit_next(WatermarkOutput(job_id=job_id, blur_regions=[]))
    # No chunks ready for overlay yet, so watermark emits 0 items
    assert wm_worker._queue_consumer.enqueue.await_count == 0

    # Step 3: STT finishes Chunk 0 only (Chunks 1, 2, 3 still PENDING)
    stt_worker = STTWorker.__new__(STTWorker)
    stt_worker._blackboard = bb
    stt_worker._queue_consumer = MagicMock()
    stt_worker._queue_consumer.enqueue = AsyncMock()
    stt_worker._stt_service = MagicMock()
    stt_worker._stt_service.save_segments_to_file = AsyncMock(return_value="/tmp/stt.json")

    seg_c0 = [{"index": 0, "text": "Cau 1 chunk 0", "start": 0.0, "end": 2.0}]
    await stt_worker.persist_done(STTOutput(job_id=job_id, chunk_index=0, segments=seg_c0, output_dir=str(tmp_path)))
    await redis.hset(chunk_key(job_id, 0), mapping={"stt_state": StageState.DONE.value})
    await stt_worker.emit_next(STTOutput(job_id=job_id, chunk_index=0, segments=seg_c0, output_dir=str(tmp_path)))

    # Verify chunk 0 emitted to queue:translate immediately
    stt_worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:translate",
        {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"},
    )

    # Step 4: TranslateWorker translates Chunk 0
    class _SimTranslator:
        async def translate_batch(self, batch, on_partial_success=None):
            translated = [
                type("S", (), {"index": 0, "text": "Cau 1 chunk 0", "translated": "Câu 1 đoạn 0", "start": 0.0, "end": 2.0, "tier_used": "e2e"}),
            ]
            if on_partial_success:
                await on_partial_success(translated)
            return type("R", (), {"success": True, "segments": translated, "error": None})

    class _SimAdapter:
        async def get_translator(self):
            return _SimTranslator()
        def to_translation_batch(self, segments, history, context):
            return type("B", (), {"segments": segments, "source_language": "zh", "target_language": "vi"})

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _SimAdapter()
    tr_worker._queue_consumer = MagicMock()
    tr_worker._queue_consumer.enqueue = AsyncMock()

    tr_input = await tr_worker.load_input({"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"})
    tr_output = await tr_worker.execute_stage(tr_input)
    await tr_worker.persist_done(tr_output)

    # Domino emit pushed segment to queue:tts
    tts_queued = await redis.lrange("queue:tts", 0, -1)
    assert len(tts_queued) == 1

    # Step 5: TTSWorker finishes Chunk 0 segment 0
    audio_seg = tmp_path / "seg_0_0.mp3"
    audio_seg.write_bytes(b"audio_bytes")
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "translated": "Câu 1 đoạn 0",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg),
        "tts_duration_ms": "2000",
    })

    tts_worker = TTSWorker.__new__(TTSWorker)
    tts_worker._blackboard = bb
    tts_worker._queue_consumer = MagicMock()
    tts_worker._queue_consumer.enqueue = AsyncMock()

    tts_out = TTSOutput(
        job_id=job_id,
        chunk_index=0,
        segment_index=0,
        audio_path=str(audio_seg),
        audio_check_mode="validated",
        trimmed=False,
        tts_duration_ms=2000.0,
        language="vi",
    )
    await tts_worker.emit_next(tts_out)

    # Verify Chunk 0 is already emitted to queue:overlay_chunk while chunks 1, 2, 3 are still in STT!
    tts_worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:vi", "language": "vi"},
    )

    # Verify FinalConcat is NOT ready yet (chunks 1, 2, 3 not rendered)
    fc_readiness = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_readiness.ready is False

    # Step 6: Simulate chunks 0..3 all completing overlay render
    for i in range(4):
        rendered = tmp_path / f"overlay_chunk_{i}_vi.mp4"
        rendered.write_bytes(f"rendered_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "overlay_chunk_state": StageState.DONE.value,
            "overlay_chunk_path": str(rendered),
        })

    # FinalConcat is now ready!
    fc_readiness = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_readiness.ready is True


@pytest.mark.asyncio
async def test_e2e_pipelined_flow_subtitle_only_mode(tmp_path: Path) -> None:
    """In subtitle_only mode, TranslateWorker directly emits chunk to queue:overlay_chunk."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-sub-only"

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "render_profile_id": "sub_profile",
        "num_chunks": "1",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
    })
    await redis.hset(chunk_key(job_id, 0), mapping={
        "segments": json.dumps([{"index": 0, "text": "Sub title line", "start": 0.0, "end": 2.0}]),
    })

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._blackboard = bb
    worker._workflow_mode = AsyncMock(return_value="subtitle_only")
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = TranslateOutput(
        job_id=job_id,
        chunks=[{"chunk_index": 0, "segments": [{"index": 0, "translated": "Dòng phụ đề"}], "language": "vi"}],
        languages=["vi"],
    )
    await worker.emit_next(output)

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:vi", "language": "vi"},
    )


@pytest.mark.asyncio
async def test_e2e_concurrent_multi_chunk_pipelining(tmp_path: Path) -> None:
    """Simulate concurrent STT/Translate/TTS across multiple chunks without state race or corruption."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-concurrent-e2e"

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "vid.mp4"),
        "num_chunks": "3",
        "total_chunks": "3",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare chunks
    for i in range(3):
        v = tmp_path / f"c_{i}.mp4"
        v.write_bytes(f"v_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(v),
            "stt_state": StageState.DONE.value,
            "segments": json.dumps([{"index": 0, "text": f"Text chunk {i}", "start": 0.0, "end": 1.0}]),
        })

    class _MockTranslator:
        async def translate_batch(self, batch, on_partial_success=None):
            translated = [
                type("S", (), {"index": 0, "text": "Text chunk", "translated": "Dịch đoạn", "start": 0.0, "end": 1.0, "tier_used": "mock"}),
            ]
            if on_partial_success:
                await on_partial_success(translated)
            return type("R", (), {"success": True, "segments": translated, "error": None})

    class _MockAdapter:
        async def get_translator(self):
            return _MockTranslator()
        def to_translation_batch(self, segments, history, context):
            return type("B", (), {"segments": segments, "source_language": "zh", "target_language": "vi"})

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = _MockAdapter()

    # Run translation for all 3 chunks concurrently with asyncio.gather
    async def translate_chunk(ci: int):
        inp = await tr_worker.load_input({"job_id": job_id, "chunk_index": ci, "item_id": f"{job_id}:chunk:{ci}:translate"})
        out = await tr_worker.execute_stage(inp)
        await tr_worker.persist_done(out)

    await asyncio.gather(*(translate_chunk(i) for i in range(3)))

    # Verify all 3 chunks have translate_state == DONE and job translate_state == DONE
    for i in range(3):
        cdata = await bb.get_chunk_fields(job_id, i)
        assert cdata.get("translate_state") == StageState.DONE.value

    jdata = await bb.get_job_fields(job_id)
    assert jdata.get("translate_state") == StageState.DONE.value

    # Verify queue:tts has 3 items
    tts_items = await redis.lrange("queue:tts", 0, -1)
    assert len(tts_items) == 3
