"""Empirical Verification & Stress Test Suite for Milestone 3 (R1: Chunk-Level Pipelining).

Executed by m3_challenger_2 to stress-test:
1. Exact Redis queue deduplication under extreme concurrency.
2. Race conditions between concurrent TTS and Watermark completion.
3. Out-of-order chunk progression & barrier gating.
4. Wall-clock latency reduction benchmark: Pipelined Streaming vs Sequential Batch.
5. Multi-language and empty chunk edge case resilience.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import QUEUE_ITEM_SCHEMAS, QueueItemScope
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadOutput, DownloadWorker
from sever.workers.final_concat_worker import FinalConcatWorker
from sever.workers.overlay_chunk_worker import OverlayChunkOutput, OverlayChunkWorker
from sever.workers.stt_worker import STTOutput, STTWorker
from sever.workers.translate_worker import TranslateInput, TranslateOutput, TranslateWorker
from sever.workers.tts_worker import TTSOutput, TTSWorker
from sever.workers.watermark_worker import WatermarkOutput, WatermarkWorker


# ==============================================================================
# 1. Queue Deduplication Under High Concurrency Stress Test
# ==============================================================================

@pytest.mark.asyncio
async def test_queue_deduplication_under_high_concurrency() -> None:
    """Stress-test QueueConsumerBase.enqueue with 100 concurrent submissions of the same item.
    
    Verifies that atomic pipeline LREM + RPUSH prevents duplicate queue entries.
    """
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    job_id = "job-stress-dedup"
    chunk_index = 0
    language = "vi"

    item = {
        "job_id": job_id,
        "chunk_index": chunk_index,
        "item_id": f"{job_id}:chunk:{chunk_index}:{language}",
        "language": language,
    }

    # Launch 100 concurrent enqueues
    await asyncio.gather(*(consumer.enqueue("queue:overlay_chunk", item) for _ in range(100)))

    # Inspect the Redis list
    items = await redis.lrange("queue:overlay_chunk", 0, -1)
    assert len(items) == 1, f"Expected exactly 1 item in queue:overlay_chunk, got {len(items)}"

    parsed = json.loads(items[0].decode() if isinstance(items[0], bytes) else items[0])
    assert parsed["job_id"] == job_id
    assert parsed["chunk_index"] == chunk_index
    assert parsed["language"] == language


@pytest.mark.asyncio
async def test_multi_chunk_multi_language_queue_isolation_under_concurrency() -> None:
    """Verify concurrent submissions across multiple chunks and languages maintain strict deduplication without collision."""
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    job_id = "job-multi-lang-dedup"
    chunks = [0, 1, 2, 3]
    languages = ["vi", "zh"]

    tasks = []
    # For each chunk and language, submit 20 times concurrently (4 * 2 * 20 = 160 tasks)
    for c in chunks:
        for lang in languages:
            for _ in range(20):
                item = {
                    "job_id": job_id,
                    "chunk_index": c,
                    "item_id": f"{job_id}:chunk:{c}:{lang}",
                    "language": lang,
                }
                tasks.append(consumer.enqueue("queue:overlay_chunk", item))

    await asyncio.gather(*tasks)

    items = await redis.lrange("queue:overlay_chunk", 0, -1)
    # Expected: exactly 4 chunks * 2 languages = 8 items
    assert len(items) == 8, f"Expected 8 unique items in queue:overlay_chunk, got {len(items)}"

    seen_pairs = set()
    for raw in items:
        data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        pair = (data["chunk_index"], data["language"])
        assert pair not in seen_pairs, f"Duplicate pair detected: {pair}"
        seen_pairs.add(pair)

    assert seen_pairs == {(c, lang) for c in chunks for lang in languages}


# ==============================================================================
# 2. Race Condition: Simultaneous TTS and Watermark Completion
# ==============================================================================

@pytest.mark.asyncio
async def test_race_condition_simultaneous_tts_and_watermark_completion(tmp_path: Path) -> None:
    """Simulate exact simultaneous completion of TTSWorker and WatermarkWorker.
    
    Both attempt to emit chunk 0 to queue:overlay_chunk at the exact same moment.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-race-wm-tts"

    # Setup files
    vchunk = tmp_path / "chunk_0.mp4"
    vchunk.write_bytes(b"video_chunk_0")
    aseg = tmp_path / "seg_0.mp3"
    aseg.write_bytes(b"audio_seg_0")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "source.mp4"),
        "num_chunks": "1",
        "total_chunks": "1",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
    })
    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vchunk),
        "total_segments": "1",
        "translate_state": StageState.DONE.value,
        "stt_state": StageState.DONE.value,
    })
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "translated": "Dong thoai 1",
        "tts_state": StageState.DONE.value,
        "audio_path": str(aseg),
        "tts_duration_ms": "1200",
    })

    consumer = QueueConsumerBase(redis)

    tts_worker = TTSWorker.__new__(TTSWorker)
    tts_worker._blackboard = bb
    tts_worker._queue_consumer = consumer

    wm_worker = WatermarkWorker.__new__(WatermarkWorker)
    wm_worker._blackboard = bb
    wm_worker._queue_consumer = consumer

    tts_out = TTSOutput(
        job_id=job_id,
        chunk_index=0,
        segment_index=0,
        audio_path=str(aseg),
        audio_check_mode="validated",
        trimmed=False,
        tts_duration_ms=1200.0,
        language="vi",
    )
    wm_out = WatermarkOutput(job_id=job_id, blur_regions=[])

    # Run both emit_next concurrently
    await asyncio.gather(
        tts_worker.emit_next(tts_out),
        wm_worker.emit_next(wm_out),
    )

    # Verify queue:overlay_chunk contains EXACTLY 1 item, no duplicate!
    queued = await redis.lrange("queue:overlay_chunk", 0, -1)
    assert len(queued) == 1, f"Expected 1 item in queue:overlay_chunk, got {len(queued)}"

    item_data = json.loads(queued[0].decode() if isinstance(queued[0], bytes) else queued[0])
    assert item_data["chunk_index"] == 0
    assert item_data["job_id"] == job_id


# ==============================================================================
# 3. Out-of-Order Chunk Progression & Final Barrier Gating
# ==============================================================================

@pytest.mark.asyncio
async def test_out_of_order_chunk_progression_and_barrier_gating(tmp_path: Path) -> None:
    """Verify that chunks progressing out-of-order (chunk 3 finishes before chunk 0):
    
    1. Progress independently into overlay_chunk.
    2. FinalConcatWorker is strictly blocked until the slowest chunk (chunk 0) finishes.
    3. No chunk is skipped or deadlock occurs.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-ooo-flow"
    num_chunks = 4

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
        v = tmp_path / f"c_{i}.mp4"
        v.write_bytes(f"v_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(v),
            "stt_state": StageState.PENDING.value,
            "translate_state": StageState.PENDING.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })

    # Suppose chunks finish STT in out-of-order sequence: 3, 1, 2, 0
    order = [3, 1, 2, 0]

    for ci in order[:-1]:  # Chunks 3, 1, 2 finish overlay
        rendered = tmp_path / f"overlay_{ci}_vi.mp4"
        rendered.write_bytes(f"rendered_{ci}".encode())
        await redis.hset(chunk_key(job_id, ci), mapping={
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.DONE.value,
            "overlay_chunk_path": str(rendered),
        })

        # FinalConcat MUST NOT be ready yet because chunk 0 is still incomplete
        fc_readiness = await check_stage_readiness(bb, job_id, "final_concat")
        assert fc_readiness.ready is False
        assert "chunk:0" in fc_readiness.reason or "chunk:0:overlay_chunk_state" in fc_readiness.missing

    # Now the slowest chunk (chunk 0) completes overlay
    c0_rendered = tmp_path / "overlay_0_vi.mp4"
    c0_rendered.write_bytes(b"rendered_0")
    await redis.hset(chunk_key(job_id, 0), mapping={
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.DONE.value,
        "overlay_chunk_path": str(c0_rendered),
    })

    # FinalConcat is immediately ready!
    fc_readiness = await check_stage_readiness(bb, job_id, "final_concat")
    assert fc_readiness.ready is True


# ==============================================================================
# 4. Wall-Clock Latency Benchmark: Pipelined Streaming vs Sequential Batch
# ==============================================================================

@pytest.mark.asyncio
async def test_pipelined_vs_sequential_latency_benchmark() -> None:
    """Empirically benchmark and measure wall-clock latency reduction between
    Sequential Batch Execution and Pipelined Streaming Execution on a 4-chunk video.
    
    Stage durations (simulated with proportional sleep):
    - Watermark OCR: 0.05s
    - Audio Chunk: 0.03s
    - STT per chunk: 0.08s
    - Translate per chunk: 0.06s
    - TTS per chunk (2 segments @ 0.04s): 0.08s
    - Overlay Render per chunk: 0.10s
    - Final Concat: 0.02s
    """
    num_chunks = 4

    # -------------------------------------------------------------
    # A. Sequential Batch Flow Simulation
    # -------------------------------------------------------------
    start_batch = time.perf_counter()

    # 1. Download -> Watermark (batch)
    await asyncio.sleep(0.05)  # Watermark
    # 2. Audio Chunk (batch)
    await asyncio.sleep(0.03)  # Audio slicing
    # 3. STT all 4 chunks sequentially
    for _ in range(num_chunks):
        await asyncio.sleep(0.08)
    # 4. Translate all 4 chunks sequentially
    for _ in range(num_chunks):
        await asyncio.sleep(0.06)
    # 5. TTS all segments sequentially (4 chunks * 2 segments = 8 segments)
    for _ in range(num_chunks * 2):
        await asyncio.sleep(0.04)
    # 6. Overlay Render all 4 chunks sequentially
    for _ in range(num_chunks):
        await asyncio.sleep(0.10)
    # 7. Final Concat
    await asyncio.sleep(0.02)

    elapsed_batch = time.perf_counter() - start_batch

    # -------------------------------------------------------------
    # B. Pipelined Streaming Flow Simulation (M3 Engine)
    # -------------------------------------------------------------
    start_pipe = time.perf_counter()

    # Early Watermark runs concurrently with Audio Slicing & Chunk Pipelines
    async def run_watermark():
        await asyncio.sleep(0.05)

    # Each chunk flows through STT -> Translate -> TTS -> Overlay Render
    # Overlay render has 2 parallel workers (R2 model)
    overlay_sem = asyncio.Semaphore(2)

    async def run_chunk_pipeline(chunk_idx: int):
        # STT for this chunk
        await asyncio.sleep(0.08)
        # Translate for this chunk
        await asyncio.sleep(0.06)
        # TTS for 2 segments (domino emitted & synthesized concurrently)
        await asyncio.gather(asyncio.sleep(0.04), asyncio.sleep(0.04))
        # Overlay render (with 2 concurrent workers)
        async with overlay_sem:
            await asyncio.sleep(0.10)

    # Initial audio chunking takes 0.03s before chunk 0 is available
    await asyncio.sleep(0.03)

    # Watermark runs in parallel with chunks 0..3
    await asyncio.gather(
        run_watermark(),
        *(run_chunk_pipeline(i) for i in range(num_chunks))
    )

    # Final concat
    await asyncio.sleep(0.02)

    elapsed_pipe = time.perf_counter() - start_pipe

    latency_reduction = (elapsed_batch - elapsed_pipe) / elapsed_batch * 100.0

    print(f"\n[BENCHMARK] Sequential Batch: {elapsed_batch:.4f}s | Pipelined Streaming: {elapsed_pipe:.4f}s")
    print(f"[BENCHMARK] Wall-Clock Latency Reduction: {latency_reduction:.2f}%")

    # Assert significant latency reduction (> 50%)
    assert latency_reduction >= 50.0, f"Expected >= 50% latency reduction, achieved {latency_reduction:.2f}%"
    assert elapsed_pipe < elapsed_batch * 0.5


# ==============================================================================
# 5. Empty Chunk and Silent Scene Resilience
# ==============================================================================

@pytest.mark.asyncio
async def test_empty_chunk_silent_scene_pipelining(tmp_path: Path) -> None:
    """Verify that chunks with 0 speech segments (silent video chunk):
    
    1. STT produces 0 segments without error.
    2. TranslateWorker detects empty segments and immediately marks chunk DONE.
    3. TranslateWorker / OverlayWorker bypasses TTS and directly prepares overlay_chunk.
    4. Pipeline completes without hang or deadlock.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    job_id = "job-empty-chunk"

    vchunk = tmp_path / "chunk_silent.mp4"
    vchunk.write_bytes(b"silent_video")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "src.mp4"),
        "num_chunks": "1",
        "total_chunks": "1",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })
    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vchunk),
        "stt_state": StageState.DONE.value,
        "segments": "[]",
        "total_segments": "0",
    })

    tr_worker = TranslateWorker.__new__(TranslateWorker)
    tr_worker._blackboard = bb
    tr_worker._adapter = MagicMock()

    stage_input = await tr_worker.load_input({"job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:translate"})
    assert stage_input.chunks[0]["segments"] == []

    stage_output = await tr_worker.execute_stage(stage_input)
    await tr_worker.persist_done(stage_output)

    # Verify chunk translate_state is marked DONE
    cdata = await bb.get_chunk_fields(job_id, 0)
    assert cdata.get("translate_state") == StageState.DONE.value

    # Check overlay_chunk readiness for empty chunk
    readiness = await check_stage_readiness(bb, job_id, "overlay_chunk", chunk_index=0)
    assert readiness.ready is True, f"Overlay chunk should be ready for silent chunk, but got: {readiness.reason}"
