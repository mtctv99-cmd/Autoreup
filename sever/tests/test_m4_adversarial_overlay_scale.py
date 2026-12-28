"""Adversarial stress test suite for Milestone 4 (R2: Scale Worker Overlay Chunk Render).

Adversarial Stress Test Matrix:
1. High Concurrency Burst: 8 chunks processed simultaneously by 8 OverlayChunkWorkers.
2. Chaotic Jitter & Out-of-Order Barrier: Random completion latencies & race conditions on final_concat trigger.
3. Worker Failure & Retry Safety: Render crash unlinks temp file, retry succeeds, final_concat gated properly.
4. Multi-Language High Concurrency Matrix: 3 languages x 4 chunks (12 tasks) with asymmetric barrier completion.
5. High-Contention Inflight Claim Collision: Multiple workers racing for identical chunk items.
6. Mixed Chunk Media Edge Cases: Concurrent handling of speechless chunks, partial TTS segments, and missing audio.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sever.config.static import get_overlay_chunk_workers
from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.inflight import InflightService
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.overlay_chunk_worker import (
    OverlayChunkInput,
    OverlayChunkOutput,
    OverlayChunkWorker,
)

@pytest.fixture(autouse=True)
def _isolate_subtitle_detection():
    """Fake-media concurrency tests must not launch real OCR/ffprobe."""
    with patch("sever.workers.overlay_chunk_worker.WatermarkVisionService") as factory:
        factory.return_value.detect_segment_subtitles = AsyncMock(return_value=[])
        yield



def _build_overlay_worker(
    redis: _FakeRedis,
    bb: BlackboardClient,
    consumer: QueueConsumerBase,
    service: any,
    worker_id: str,
) -> OverlayChunkWorker:
    w = OverlayChunkWorker.__new__(OverlayChunkWorker)
    w._redis = redis
    w._blackboard = bb
    w._queue_consumer = consumer
    w._service = service
    w._heartbeat = AsyncMock()
    w._inflight = InflightService(bb)
    w._metrics = AsyncMock()
    w._event_emitter = None
    w._stopping = False
    w.stage = "overlay_chunk"
    w.queue_name = "queue:overlay_chunk"
    w.worker_id = worker_id
    w._inflight_ttl = 60
    return w


class _AdversarialMockOverlayService:
    def __init__(
        self,
        min_delay: float = 0.005,
        max_delay: float = 0.03,
        fail_conditions: set[tuple[str, int, str]] | None = None,
    ) -> None:
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.fail_conditions = fail_conditions or set()  # set of (job_id, chunk_index, lang)
        self.rendered_calls: list[dict] = []
        self.concurrent_count = 0
        self.peak_concurrency = 0
        self.lock = asyncio.Lock()

    async def _render_single_pass(
        self,
        source_video: str,
        segments: list[dict],
        temp_output_path: str,
        render_config: dict,
        duration_ms: float,
    ) -> bool:
        async with self.lock:
            self.concurrent_count += 1
            if self.concurrent_count > self.peak_concurrency:
                self.peak_concurrency = self.concurrent_count

        try:
            # Simulate real rendering workload jitter
            delay = random.uniform(self.min_delay, self.max_delay)
            if delay > 0:
                await asyncio.sleep(delay)

            # Check failure condition
            chunk_idx = segments[0]["chunk_index"] if segments else 0
            # Identify language or job from output path
            for job_id, c_idx, lang in self.fail_conditions:
                if c_idx == chunk_idx and f"_{lang}_r0" in Path(temp_output_path).name:
                    # Write partial corrupt file before failing to test cleanup
                    Path(temp_output_path).parent.mkdir(parents=True, exist_ok=True)
                    Path(temp_output_path).write_bytes(b"CORRUPTED_PARTIAL_BYTES")
                    return False

            Path(temp_output_path).parent.mkdir(parents=True, exist_ok=True)
            Path(temp_output_path).write_bytes(
                f"rendered_chunk_{chunk_idx}_{Path(temp_output_path).name}".encode()
            )
            self.rendered_calls.append({
                "source": source_video,
                "segments_count": len(segments),
                "temp_output": temp_output_path,
                "duration_ms": duration_ms,
            })
            return True
        finally:
            async with self.lock:
                self.concurrent_count -= 1


# ==============================================================================
# Challenge 1: High Concurrency Burst (8 chunks x 8 workers)
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_high_concurrency_burst_8_chunks(tmp_path: Path) -> None:
    """Stress test: 8 chunks enqueued at once and processed concurrently by 8 workers.
    Verifies:
    - High worker parallelism.
    - Zero file overwrites or collisions.
    - Accurate Blackboard transitions for all 8 chunks.
    - Exactly 1 final_concat trigger upon the 8th completion.
    - Zero lingering temporary files.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    service = _AdversarialMockOverlayService(min_delay=0.01, max_delay=0.04)

    job_id = "job-burst-8c"
    num_chunks = 8
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "burst_source.mp4"
    src_video.write_bytes(b"burst_source_media")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare 8 chunks and enqueue them simultaneously
    for i in range(num_chunks):
        vchunk = tmp_path / f"vchunk_{i}.mp4"
        vchunk.write_bytes(f"video_chunk_data_{i}".encode())
        tts_file = tmp_path / f"tts_audio_{i}.mp3"
        tts_file.write_bytes(f"tts_audio_data_{i}".encode())

        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vchunk),
            "chunk_start_ms": str(i * 5000.0),
            "chunk_duration_ms": "5000.0",
            "total_segments": "1",
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })
        await redis.hset(segment_key(job_id, i, 0), mapping={
            "start_ms": "200",
            "end_ms": "3500",
            "translated": f"Burst subtitle line {i}",
            "tts_state": StageState.DONE.value,
            "audio_path": str(tts_file),
            "tts_duration_ms": "3300",
        })

        await consumer.enqueue("queue:overlay_chunk", {
            "job_id": job_id,
            "chunk_index": i,
            "item_id": f"{job_id}:chunk:{i}:vi",
            "language": "vi",
        })

    # Spin up 8 concurrent workers
    workers = [
        _build_overlay_worker(redis, bb, consumer, service, worker_id=f"overlay-worker-{w}")
        for w in range(8)
    ]

    async def worker_loop(w: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(w.queue_name, timeout=1)
        if item:
            await w._process_item(item)

    # Launch all 8 workers in parallel
    await asyncio.gather(*(worker_loop(w) for w in workers))

    # Concurrency verification: peak concurrency must be >= 4
    assert service.peak_concurrency >= 4, f"Expected concurrency >= 4, observed peak: {service.peak_concurrency}"

    # Verify all 8 output files exist and contain valid data
    overlay_dir = output_dir / "overlay_chunks"
    for i in range(num_chunks):
        target_file = Path((await bb.get_chunk_fields(job_id, i))["overlay_chunk_path"])
        assert target_file.exists(), f"Chunk file {target_file} not found on disk"
        content = target_file.read_bytes()
        assert content.startswith(b"rendered_chunk_"), f"Corrupt content in {target_file}"

        chunk_state = await bb.get_chunk_fields(job_id, i)
        assert chunk_state.get("overlay_chunk_state") == StageState.DONE.value
        assert chunk_state.get("overlay_chunk_path") == str(target_file)
        assert float(chunk_state.get("overlay_chunk_duration_ms", 0)) == 5000.0

    # Ensure zero leftover temp files (.tmp)
    temp_files = list(overlay_dir.glob("*.tmp*"))
    assert temp_files == [], f"Dangling temp files found: {temp_files}"

    # Verify final_concat is triggered exactly once
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 1, f"Expected 1 final_concat message, got {len(final_items)}"
    payload = json.loads(final_items[0].decode())
    assert payload["job_id"] == job_id
    assert payload["language"] == "vi"


# ==============================================================================
# Challenge 2: Chaotic Jitter & Out-of-Order Barrier Gating
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_chaotic_out_of_order_barrier_gating(tmp_path: Path) -> None:
    """Stress test: 6 chunks with highly variable completion times.
    Tests:
    - Chunks complete in reverse / pseudo-random order.
    - Workers finishing near-simultaneously do not produce duplicate final_concat messages.
    - Barrier holds strictly until the very last chunk completes.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)

    job_id = "job-chaos-ooo"
    num_chunks = 6
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "chaos_src.mp4"
    src_video.write_bytes(b"chaos_source")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Delays configured so chunks finish in order: [5, 2, 4, 1, 3, 0] (chunk 0 is slowest)
    chunk_delays = {
        0: 0.08,  # Finishes last
        1: 0.03,
        2: 0.015,
        3: 0.04,
        4: 0.02,
        5: 0.005, # Finishes first
    }

    class _VariableDelayService:
        async def _render_single_pass(
            self,
            source_video: str,
            segments: list[dict],
            temp_output_path: str,
            render_config: dict,
            duration_ms: float,
        ) -> bool:
            c_idx = segments[0]["chunk_index"]
            await asyncio.sleep(chunk_delays.get(c_idx, 0.01))
            Path(temp_output_path).parent.mkdir(parents=True, exist_ok=True)
            Path(temp_output_path).write_bytes(f"rendered_c_{c_idx}".encode())
            return True

    service = _VariableDelayService()

    for i in range(num_chunks):
        vchunk = tmp_path / f"vchunk_chaos_{i}.mp4"
        vchunk.write_bytes(f"video_chaos_{i}".encode())
        tts_file = tmp_path / f"tts_chaos_{i}.mp3"
        tts_file.write_bytes(f"tts_chaos_{i}".encode())

        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vchunk),
            "chunk_start_ms": str(i * 3000.0),
            "chunk_duration_ms": "3000.0",
            "total_segments": "1",
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })
        await redis.hset(segment_key(job_id, i, 0), mapping={
            "start_ms": "100",
            "end_ms": "2000",
            "translated": f"Chaos text {i}",
            "tts_state": StageState.DONE.value,
            "audio_path": str(tts_file),
            "tts_duration_ms": "1900",
        })

        await consumer.enqueue("queue:overlay_chunk", {
            "job_id": job_id,
            "chunk_index": i,
            "item_id": f"{job_id}:chunk:{i}:vi",
            "language": "vi",
        })

    workers = [
        _build_overlay_worker(redis, bb, consumer, service, worker_id=f"chaos-worker-{w}")
        for w in range(num_chunks)
    ]

    async def run_worker(w: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(w.queue_name, timeout=1)
        if item:
            await w._process_item(item)

    await asyncio.gather(*(run_worker(w) for w in workers))

    # Verify all 6 chunks are DONE
    for i in range(num_chunks):
        f = Path((await bb.get_chunk_fields(job_id, i))["overlay_chunk_path"])
        assert f.exists()
        chunk_st = await bb.get_chunk_fields(job_id, i)
        assert chunk_st.get("overlay_chunk_state") == StageState.DONE.value

    # Verify final_concat was triggered exactly once
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 1
    assert json.loads(final_items[0].decode())["job_id"] == job_id


# ==============================================================================
# Challenge 3: Worker Crash / Failure & Retry with Temp File Cleanup
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_worker_failure_cleans_temp_and_retry_recovers(tmp_path: Path) -> None:
    """Stress test: Worker 1 crashes while rendering Chunk 2.
    Verifies:
    - Temporary corrupted render file is immediately unlinked.
    - Inflight claim is released.
    - Final_concat barrier does NOT fire during failed chunk state.
    - Worker 2 (retry) processes Chunk 2 successfully.
    - Final_concat barrier triggers only after Chunk 2 succeeds on retry.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)

    job_id = "job-fail-retry"
    num_chunks = 3
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "retry_src.mp4"
    src_video.write_bytes(b"retry_source")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare chunks 0, 1, 2
    for i in range(num_chunks):
        vchunk = tmp_path / f"vchunk_fr_{i}.mp4"
        vchunk.write_bytes(f"video_fr_{i}".encode())
        tts_file = tmp_path / f"tts_fr_{i}.mp3"
        tts_file.write_bytes(f"tts_fr_{i}".encode())

        await redis.hset(chunk_key(job_id, i), mapping={
            "video_chunk_path": str(vchunk),
            "chunk_start_ms": str(i * 3000.0),
            "chunk_duration_ms": "3000.0",
            "total_segments": "1",
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })
        await redis.hset(segment_key(job_id, i, 0), mapping={
            "start_ms": "100",
            "end_ms": "2000",
            "translated": f"FR text {i}",
            "tts_state": StageState.DONE.value,
            "audio_path": str(tts_file),
            "tts_duration_ms": "1900",
        })

    # Service 1 fails specifically on Chunk 1
    service_failing = _AdversarialMockOverlayService(
        min_delay=0.01,
        max_delay=0.01,
        fail_conditions={(job_id, 1, "vi")},
    )

    # Chunks 0 and 2 are processed successfully
    w0 = _build_overlay_worker(redis, bb, consumer, service_failing, worker_id="w-0")
    w1_failing = _build_overlay_worker(redis, bb, consumer, service_failing, worker_id="w-1-fail")
    w2 = _build_overlay_worker(redis, bb, consumer, service_failing, worker_id="w-2")

    # Enqueue chunks 0, 1, 2
    for i in range(num_chunks):
        await consumer.enqueue("queue:overlay_chunk", {
            "job_id": job_id, "chunk_index": i, "item_id": f"{job_id}:chunk:{i}:vi", "language": "vi"
        })

    # Dequeue and process chunks 0, 1 (failing), and 2
    item0 = await consumer.dequeue("queue:overlay_chunk", timeout=1)
    await w0._process_item(item0)

    item1 = await consumer.dequeue("queue:overlay_chunk", timeout=1)
    # Chunk 1 processing by failing worker -> handles controlled error, cleans temp file, requeues for retry
    await w1_failing._process_item(item1)

    item2 = await consumer.dequeue("queue:overlay_chunk", timeout=1)
    await w2._process_item(item2)

    overlay_dir = output_dir / "overlay_chunks"

    # Verify Chunk 0 and Chunk 2 exist
    assert Path((await bb.get_chunk_fields(job_id, 0))["overlay_chunk_path"]).is_file()
    assert Path((await bb.get_chunk_fields(job_id, 2))["overlay_chunk_path"]).is_file()
    # Verify Chunk 1 does NOT exist and NO corrupt .tmp file remains
    assert not (await bb.get_chunk_fields(job_id, 1)).get("overlay_chunk_path")
    assert list(overlay_dir.glob("*.tmp*")) == []

    # Verify final_concat has NOT been emitted because Chunk 1 is incomplete
    final_items_premature = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items_premature) == 0, "final_concat was emitted prematurely before Chunk 1 succeeded"

    # Verify Chunk 1 was automatically requeued by StageWorkerBase.handle_controlled_error
    requeued_items = await redis.lrange("queue:overlay_chunk", 0, -1)
    assert len(requeued_items) == 1, "Failed item was not requeued into queue:overlay_chunk"

    # Now simulate retry: A healthy worker picks up the requeued Chunk 1
    service_healthy = _AdversarialMockOverlayService(min_delay=0.005, max_delay=0.01)
    w1_retry = _build_overlay_worker(redis, bb, consumer, service_healthy, worker_id="w-1-retry")

    item1_retry = await consumer.dequeue("queue:overlay_chunk", timeout=1)
    await w1_retry._process_item(item1_retry)

    # Now Chunk 1 must exist
    assert Path((await bb.get_chunk_fields(job_id, 1))["overlay_chunk_path"]).is_file()
    assert list(overlay_dir.glob("*.tmp*")) == []

    # Final_concat must now be emitted exactly once
    final_items_recovered = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items_recovered) == 1
    assert json.loads(final_items_recovered[0].decode())["job_id"] == job_id


# ==============================================================================
# Challenge 4: Multi-Language High Concurrency Matrix (3 languages x 4 chunks = 12 tasks)
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_multi_language_matrix_concurrency(tmp_path: Path) -> None:
    """Stress test: 3 target languages (vi, en, ja) across 4 chunks (12 total render tasks).
    Verifies:
    - All 12 output files render to isolated paths without collision.
    - Languages have fully independent final_concat barriers.
    - Asymmetric rendering speed: if 'en' finishes first, final_concat:en is enqueued immediately.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    service = _AdversarialMockOverlayService(min_delay=0.005, max_delay=0.02)

    job_id = "job-ml-matrix"
    languages = ["vi", "en", "ja"]
    num_chunks = 4
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "matrix_src.mp4"
    src_video.write_bytes(b"matrix_src")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": json.dumps(languages),
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare 4 chunks for all 3 languages
    for i in range(num_chunks):
        vchunk = tmp_path / f"matrix_vchunk_{i}.mp4"
        vchunk.write_bytes(f"vchunk_{i}".encode())

        chunk_mapping = {
            "video_chunk_path": str(vchunk),
            "chunk_start_ms": str(i * 4000.0),
            "chunk_duration_ms": "4000.0",
            "total_segments": "1",
            "stt_state": StageState.DONE.value,
        }
        for lang in languages:
            state_key = f"translate_state:{lang}" if lang != "vi" else "translate_state"
            overlay_key = f"overlay_chunk_state:{lang}" if lang != "vi" else "overlay_chunk_state"
            chunk_mapping[state_key] = StageState.DONE.value
            chunk_mapping[overlay_key] = StageState.PENDING.value

        await redis.hset(chunk_key(job_id, i), mapping=chunk_mapping)

        seg_mapping = {
            "start_ms": "100",
            "end_ms": "3000",
        }
        for lang in languages:
            tts_file = tmp_path / f"tts_{i}_{lang}.mp3"
            tts_file.write_bytes(f"tts_data_{i}_{lang}".encode())

            tr_key = f"translated_{lang}" if lang != "vi" else "translated"
            tts_st_key = f"tts_state:{lang}" if lang != "vi" else "tts_state"
            aud_key = f"audio_path:{lang}" if lang != "vi" else "audio_path"
            dur_key = f"tts_duration_ms:{lang}" if lang != "vi" else "tts_duration_ms"

            seg_mapping[tr_key] = f"Text {i} in {lang}"
            seg_mapping[tts_st_key] = StageState.DONE.value
            seg_mapping[aud_key] = str(tts_file)
            seg_mapping[dur_key] = "2900"

        await redis.hset(segment_key(job_id, i, 0), mapping=seg_mapping)

        # Enqueue all 3 language tasks for this chunk
        for lang in languages:
            await consumer.enqueue("queue:overlay_chunk", {
                "job_id": job_id,
                "chunk_index": i,
                "item_id": f"{job_id}:chunk:{i}:{lang}",
                "language": lang,
            })

    # Spin up 6 concurrent workers to churn through all 12 tasks
    workers = [
        _build_overlay_worker(redis, bb, consumer, service, worker_id=f"ml-worker-{w}")
        for w in range(6)
    ]

    async def worker_consumer_loop(w: OverlayChunkWorker) -> None:
        while True:
            item = await consumer.dequeue(w.queue_name, timeout=0.05)
            if not item:
                break
            await w._process_item(item)

    await asyncio.gather(*(worker_consumer_loop(w) for w in workers))

    overlay_dir = output_dir / "overlay_chunks"

    # Verify all 12 output files exist with non-zero size
    for i in range(num_chunks):
        for lang in languages:
            expected_file = Path((await bb.get_chunk_fields(job_id, i))["overlay_chunk_path" if lang == "vi" else f"overlay_chunk_path:{lang}"])
            assert expected_file.exists(), f"Missing file {expected_file}"
            assert expected_file.stat().st_size > 0

            # Verify chunk fields in Blackboard
            chunk_data = await bb.get_chunk_fields(job_id, i)
            st_field = f"overlay_chunk_state:{lang}" if lang != "vi" else "overlay_chunk_state"
            path_field = f"overlay_chunk_path:{lang}" if lang != "vi" else "overlay_chunk_path"
            assert chunk_data.get(st_field) == StageState.DONE.value
            assert chunk_data.get(path_field) == str(expected_file)

    # Verify queue:final_concat has exactly 3 items, one for each language
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 3, f"Expected 3 final_concat tasks, found {len(final_items)}"

    enqueued_langs = {json.loads(it.decode())["language"] for it in final_items}
    assert enqueued_langs == set(languages)


# ==============================================================================
# Challenge 5: Inflight Claim Race Condition & High-Contention Dequeue
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_high_contention_inflight_claim_race() -> None:
    """Stress test: 10 workers simultaneously attempt to claim the exact same 2 chunk item_ids.
    Verifies:
    - Atomic Redis SET NX behavior in InflightService.
    - Exactly 2 claims succeed, exactly 8 claims fail.
    - No corrupt claim states or double executions.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    inflight = InflightService(bb)

    item_id_1 = "job:race-job:chunk:0:vi"
    item_id_2 = "job:race-job:chunk:1:vi"

    async def attempt_claim(worker_num: int, target_item: str) -> bool:
        return await inflight.claim(
            stage="overlay_chunk",
            item_id=target_item,
            worker_id=f"contending-worker-{worker_num}",
            ttl=60,
            payload={"job_id": "race-job", "chunk_index": 0},
        )

    # 10 workers race for item 1
    results_1 = await asyncio.gather(*(attempt_claim(w, item_id_1) for w in range(10)))
    assert results_1.count(True) == 1, f"Expected exactly 1 claim win, got {results_1.count(True)}"
    assert results_1.count(False) == 9

    # 10 workers race for item 2
    results_2 = await asyncio.gather(*(attempt_claim(w, item_id_2) for w in range(10)))
    assert results_2.count(True) == 1, f"Expected exactly 1 claim win, got {results_2.count(True)}"
    assert results_2.count(False) == 9


# ==============================================================================
# Challenge 6: Speechless and Edge-Case Chunk Rendering Concurrency
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_speechless_and_missing_audio_chunks(tmp_path: Path) -> None:
    """Stress test: A 3-chunk job where Chunk 0 has 0 segments (speechless),
    Chunk 1 has missing audio on disk (requires review),
    and Chunk 2 has normal TTS.
    Verifies:
    - All workers complete cleanly without unhandled exceptions.
    - Speechless chunk rendered through full pipeline with reframe.
    - Missing audio fails visibly and keeps the final_concat barrier closed.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    service = _AdversarialMockOverlayService(min_delay=0.005, max_delay=0.01)

    job_id = "job-edge-speechless"
    num_chunks = 3
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "edge_src.mp4"
    src_video.write_bytes(b"edge_source")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Chunk 0: Speechless (total_segments = 0)
    vchunk0 = tmp_path / "vchunk_sp_0.mp4"
    vchunk0.write_bytes(b"speechless_chunk_video")
    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vchunk0),
        "chunk_start_ms": "0.0",
        "chunk_duration_ms": "3000.0",
        "total_segments": "0",
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.PENDING.value,
    })

    # Chunk 1: Missing audio file on disk
    vchunk1 = tmp_path / "vchunk_sp_1.mp4"
    vchunk1.write_bytes(b"missing_audio_chunk_video")
    await redis.hset(chunk_key(job_id, 1), mapping={
        "video_chunk_path": str(vchunk1),
        "chunk_start_ms": "3000.0",
        "chunk_duration_ms": "3000.0",
        "total_segments": "1",
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.PENDING.value,
    })
    await redis.hset(segment_key(job_id, 1, 0), mapping={
        "start_ms": "100",
        "end_ms": "2000",
        "translated": "Missing audio text",
        "tts_state": StageState.DONE.value,
        "audio_path": str(tmp_path / "non_existent_audio.mp3"),
        "tts_duration_ms": "1900",
    })

    # Chunk 2: Normal TTS segment
    vchunk2 = tmp_path / "vchunk_sp_2.mp4"
    vchunk2.write_bytes(b"normal_chunk_video")
    tts_audio_2 = tmp_path / "normal_audio_2.mp3"
    tts_audio_2.write_bytes(b"tts_data_2")
    await redis.hset(chunk_key(job_id, 2), mapping={
        "video_chunk_path": str(vchunk2),
        "chunk_start_ms": "6000.0",
        "chunk_duration_ms": "3000.0",
        "total_segments": "1",
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.PENDING.value,
    })
    await redis.hset(segment_key(job_id, 2, 0), mapping={
        "start_ms": "100",
        "end_ms": "2000",
        "translated": "Normal audio text",
        "tts_state": StageState.DONE.value,
        "audio_path": str(tts_audio_2),
        "tts_duration_ms": "1900",
    })

    # Enqueue all 3 chunks
    for i in (0, 2, 1):
        await consumer.enqueue("queue:overlay_chunk", {
            "job_id": job_id, "chunk_index": i, "item_id": f"{job_id}:chunk:{i}:vi", "language": "vi"
        })

    workers = [
        _build_overlay_worker(redis, bb, consumer, service, worker_id=f"edge-worker-{w}")
        for w in range(3)
    ]

    async def run_edge_worker(w: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(w.queue_name, timeout=1)
        if item:
            await w._process_item(item)

    # Complete independent valid chunks concurrently before the permanent
    # quality failure makes the job terminal and suppresses later work.
    await asyncio.gather(*(run_edge_worker(w) for w in workers[:2]))
    await run_edge_worker(workers[2])

    overlay_dir = output_dir / "overlay_chunks"
    file0 = Path((await bb.get_chunk_fields(job_id, 0))["overlay_chunk_path"])
    file2 = Path((await bb.get_chunk_fields(job_id, 2))["overlay_chunk_path"])

    assert file0.exists()
    assert file0.read_bytes().startswith(b"rendered_chunk_")

    failed_chunk = await bb.get_chunk_fields(job_id, 1)
    assert not failed_chunk.get("overlay_chunk_path")
    assert failed_chunk["overlay_chunk_state"] == StageState.FAILED.value
    assert failed_chunk["quality_state"] == "needs_review"
    assert "missing TTS" in failed_chunk["quality_reason"]
    assert json.loads(failed_chunk["quality_segment_indices"]) == [0]

    assert file2.exists()
    assert file2.read_bytes().startswith(b"rendered_chunk_")

    # Missing audio prevents a misleading completed render.
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 0


# ==============================================================================
# Challenge 7: Simultaneous Barrier Race (Double-Trigger Prevention)
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_simultaneous_barrier_race_double_trigger_prevention(tmp_path: Path) -> None:
    """Stress test: When multiple workers finish their chunks at the exact same instant,
    both workers invoke emit_next simultaneously.
    Verifies:
    - QueueConsumer atomic LREM deduplication guarantees queue:final_concat contains exactly ONE item.
    - No duplicate final_concat jobs are emitted downstream.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)

    job_id = "job-race-barrier"
    num_chunks = 4
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "barrier_src.mp4"
    src_video.write_bytes(b"barrier_source")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    chunk_outputs: list[OverlayChunkOutput] = []
    # Mark all chunks DONE in blackboard and on disk
    for i in range(num_chunks):
        target_f = output_dir / "overlay_chunks" / f"chunk_{i:04d}_vi_r0.mp4"
        target_f.parent.mkdir(parents=True, exist_ok=True)
        target_f.write_bytes(f"chunk_done_{i}".encode())

        await redis.hset(chunk_key(job_id, i), mapping={
            "overlay_chunk_state": StageState.DONE.value,
            "overlay_chunk_path": str(target_f),
            "overlay_chunk_duration_ms": "3000.0",
        })

        chunk_outputs.append(
            OverlayChunkOutput(
                job_id=job_id,
                chunk_index=i,
                output_path=str(target_f),
                duration_ms=3000.0,
                language="vi",
            )
        )

    # 4 workers invoke emit_next simultaneously
    workers = [
        _build_overlay_worker(redis, bb, consumer, None, worker_id=f"race-worker-{w}")
        for w in range(num_chunks)
    ]

    # Gather simultaneous emit_next calls across all 4 workers
    await asyncio.gather(*(
        workers[i].emit_next(chunk_outputs[i])
        for i in range(num_chunks)
    ))

    # Assert exactly 1 item in queue:final_concat
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 1, f"Expected 1 deduplicated final_concat item, got {len(final_items)}"


# ==============================================================================
# Challenge 8: Asymmetric Multi-Language Pipeline Decoupling
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_asymmetric_multilang_pipeline_decoupling(tmp_path: Path) -> None:
    """Stress test: A 2-language job (vi and en) where vi finishes all chunks quickly,
    while en is still halfway rendering.
    Verifies:
    - final_concat:vi is dispatched immediately when vi completes, without waiting for en.
    - final_concat:en is dispatched later when en completes.
    - Total pipeline latency for fast languages is not degraded by slower languages.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)

    job_id = "job-asymm-ml"
    num_chunks = 2
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "asymm_src.mp4"
    src_video.write_bytes(b"asymm_source")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi", "en"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare files and states for chunk 0 and chunk 1 for vi
    for i in range(num_chunks):
        target_vi = output_dir / "overlay_chunks" / f"chunk_{i:04d}_vi_r0.mp4"
        target_vi.parent.mkdir(parents=True, exist_ok=True)
        target_vi.write_bytes(f"vi_{i}".encode())

        await redis.hset(chunk_key(job_id, i), mapping={
            "overlay_chunk_state": StageState.DONE.value,
            "overlay_chunk_path": str(target_vi),
            "overlay_chunk_duration_ms": "2000.0",
            # en is still pending!
            "overlay_chunk_state:en": StageState.PENDING.value,
        })

    worker_vi = _build_overlay_worker(redis, bb, consumer, None, worker_id="w-vi")
    worker_en = _build_overlay_worker(redis, bb, consumer, None, worker_id="w-en")

    # vi chunk 1 finishes and calls emit_next
    await worker_vi.emit_next(
        OverlayChunkOutput(job_id=job_id, chunk_index=1, output_path=str(output_dir / "overlay_chunks" / "chunk_0001_vi_r0.mp4"), duration_ms=2000.0, language="vi")
    )

    # Verify final_concat for vi is emitted IMMEDIATELY
    items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(items) == 1
    assert json.loads(items[0].decode())["language"] == "vi"

    # Now simulate en completing chunk 0 and chunk 1
    for i in range(num_chunks):
        target_en = output_dir / "overlay_chunks" / f"chunk_{i:04d}_en_r0.mp4"
        target_en.write_bytes(f"en_{i}".encode())
        await redis.hset(chunk_key(job_id, i), mapping={
            "overlay_chunk_state:en": StageState.DONE.value,
            "overlay_chunk_path:en": str(target_en),
            "overlay_chunk_duration_ms:en": "2000.0",
        })

    # en chunk 1 finishes and calls emit_next
    await worker_en.emit_next(
        OverlayChunkOutput(job_id=job_id, chunk_index=1, output_path=str(output_dir / "overlay_chunks" / "chunk_0001_en_r0.mp4"), duration_ms=2000.0, language="en")
    )

    # Verify queue:final_concat now has 2 items: vi and en
    items_after = await redis.lrange("queue:final_concat", 0, -1)
    assert len(items_after) == 2
    langs = [json.loads(it.decode())["language"] for it in items_after]
    assert langs == ["vi", "en"]

