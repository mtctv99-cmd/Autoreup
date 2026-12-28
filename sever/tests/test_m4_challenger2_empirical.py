"""Adversarial Empirical Stress Test Suite for Milestone 4 (R2: Scale Overlay Workers).

Challenger 2 Verification:
- File isolation & atomic writes under concurrent access, race conditions, and abrupt failures.
- Duplicate queue storm, legacy variant deduplication, and inflight claim exclusivity.
- Static config fuzzing, boundary clamping [1, 8], and invalid value fallback.
- Out-of-order 8-chunk barrier synchronization under concurrent multi-worker completion.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from sever.config.static import get_overlay_chunk_workers
from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.inflight import InflightService
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.queue_consumer import (
    QueueConsumerBase,
    _canonical_queue_item,
    _legacy_queue_item_variants,
)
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



class _AdversarialOverlayRenderService:
    def __init__(self, delay_min: float = 0.005, delay_max: float = 0.02, fail_pct: float = 0.0) -> None:
        self.delay_min = delay_min
        self.delay_max = delay_max
        self.fail_pct = fail_pct
        self.active_renders = 0
        self.peak_renders = 0
        self.render_count = 0
        self.fail_count = 0

    async def _render_single_pass(
        self,
        source_video: str,
        segments: list[dict],
        temp_output_path: str,
        render_config: dict,
        duration_ms: float,
    ) -> bool:
        self.active_renders += 1
        self.peak_renders = max(self.peak_renders, self.active_renders)
        self.render_count += 1
        try:
            delay = random.uniform(self.delay_min, self.delay_max)
            await asyncio.sleep(delay)

            if self.fail_pct > 0 and random.random() < self.fail_pct:
                self.fail_count += 1
                # Partially write some corrupt bytes to test failure cleanup
                Path(temp_output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(temp_output_path).write_bytes(b"CORRUPT_HALF_WRITTEN_BYTES_HERE")
                return False

            Path(temp_output_path).parent.mkdir(parents=True, exist_ok=True)
            # Write a distinct payload
            chunk_idx = segments[0].get("chunk_index", 0) if segments else 0
            payload = f"VALID_RENDER_CHUNK_{chunk_idx}_{random.randint(1000, 9999)}".encode() * 10
            Path(temp_output_path).write_bytes(payload)
            return True
        finally:
            self.active_renders -= 1


def _create_test_worker(
    redis: _FakeRedis,
    bb: BlackboardClient,
    consumer: QueueConsumerBase,
    service: any,
    worker_id: str = "overlay_chunk-test",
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
    w._claim_backoff = 0
    w.stage = "overlay_chunk"
    w.queue_name = "queue:overlay_chunk"
    w.worker_id = worker_id
    w._inflight_ttl = 60
    return w


# ==============================================================================
# SECTION 1: File Isolation & Atomic Writes Stress Testing
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_concurrent_atomic_writes_no_partial_or_corrupt_files(tmp_path: Path) -> None:
    """Stress test atomic staging: multiple concurrent workers write to distinct and shared chunk paths.
    Verify that files are always atomically replaced and never observed in a half-written state.
    """
    service = _AdversarialOverlayRenderService(delay_min=0.01, delay_max=0.03)
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = service

    output_dir = tmp_path / "concurrent_atomic" / "overlay_chunks"
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"source_video_data_12345")

    async def render_task(chunk_id: int) -> OverlayChunkOutput:
        out_file = output_dir / f"chunk_{chunk_id:04d}_vi.mp4"
        stage_input = OverlayChunkInput(
            job_id="concurrent_atomic",
            chunk_index=chunk_id,
            source_video=str(src_video),
            segments=[{"abs_start_ms": 0, "abs_end_ms": 1000, "tts_path": str(src_video), "chunk_index": chunk_id}],
            output_path=str(out_file),
            render_config={},
            duration_ms=3000.0,
            language="vi",
        )
        return await worker.execute_stage(stage_input)

    # Launch 8 concurrent renders
    tasks = [asyncio.create_task(render_task(i)) for i in range(8)]
    results = await asyncio.gather(*tasks)

    assert len(results) == 8
    for i in range(8):
        expected_file = output_dir / f"chunk_{i:04d}_vi.mp4"
        assert expected_file.exists(), f"File {expected_file} does not exist"
        data = expected_file.read_bytes()
        assert data.startswith(f"VALID_RENDER_CHUNK_{i}".encode())
        assert b"CORRUPT" not in data

    # Verify zero temporary scratch files left behind
    remaining_tmps = list(output_dir.glob("*.tmp*"))
    assert remaining_tmps == [], f"Found lingering temporary files: {remaining_tmps}"


@pytest.mark.asyncio
async def test_adversarial_render_failure_cleans_temporary_file_without_touching_destination(tmp_path: Path) -> None:
    """When rendering fails or aborts, ensure the temporary file is unlinked immediately,
    and no partial or corrupted file is moved to the target destination.
    """
    service = _AdversarialOverlayRenderService(delay_min=0.005, delay_max=0.01, fail_pct=1.0)
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = service

    output_dir = tmp_path / "failure_job" / "overlay_chunks"
    output_dir.mkdir(parents=True, exist_ok=True)
    out_file = output_dir / "chunk_0005_vi.mp4"
    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"source_video_data")

    stage_input = OverlayChunkInput(
        job_id="failure_job",
        chunk_index=5,
        source_video=str(src_video),
        segments=[{"abs_start_ms": 0, "abs_end_ms": 1000, "tts_path": str(src_video), "chunk_index": 5}],
        output_path=str(out_file),
        render_config={},
        duration_ms=3000.0,
        language="vi",
    )

    with pytest.raises(RuntimeError) as exc_info:
        await worker.execute_stage(stage_input)
    assert "Overlay chunk render failed" in str(exc_info.value)

    # Assert destination file was NEVER created
    assert not out_file.exists(), "Target file must NOT exist after failed render"

    # Assert all temporary files were unlinked
    tmps = list(output_dir.glob("*.tmp*"))
    assert tmps == [], f"Lingering temporary files found after failure: {tmps}"


@pytest.mark.asyncio
async def test_adversarial_continuous_reader_during_atomic_overwrite(tmp_path: Path) -> None:
    """Simulate a continuous reader inspecting the output chunk file while a worker
    atomically replaces it with a newer rendered version. The reader must NEVER see a 0-byte or corrupt state.
    """
    service = _AdversarialOverlayRenderService(delay_min=0.01, delay_max=0.02)
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = service

    output_dir = tmp_path / "overwrite_job" / "overlay_chunks"
    output_dir.mkdir(parents=True, exist_ok=True)
    target_file = output_dir / "chunk_0000_vi.mp4"

    # Seed with initial version
    initial_content = b"INITIAL_CHUNK_CONTENT_VERSION_1" * 10
    target_file.write_bytes(initial_content)

    stop_reader = asyncio.Event()
    observed_initial = asyncio.Event()
    observed_updated = asyncio.Event()
    read_observations: list[int] = []

    async def continuous_reader() -> None:
        while not stop_reader.is_set():
            if target_file.exists():
                content = target_file.read_bytes()
                # File size must either be initial size or valid render size (never 0 or partial)
                assert len(content) > 0, "Reader observed empty 0-byte file during atomic replace!"
                assert content.startswith(b"INITIAL_CHUNK_CONTENT") or content.startswith(b"VALID_RENDER_CHUNK"), (
                    f"Reader observed corrupted content: {content[:30]!r}"
                )
                read_observations.append(len(content))
                if content == initial_content:
                    observed_initial.set()
                elif content.startswith(b"VALID_RENDER_CHUNK"):
                    observed_updated.set()
            await asyncio.sleep(0.001)

    reader_task = asyncio.create_task(continuous_reader())
    await asyncio.wait_for(observed_initial.wait(), timeout=2)

    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"source_video")

    stage_input = OverlayChunkInput(
        job_id="overwrite_job",
        chunk_index=0,
        source_video=str(src_video),
        segments=[{"abs_start_ms": 0, "abs_end_ms": 1000, "tts_path": str(src_video), "chunk_index": 0}],
        output_path=str(target_file),
        render_config={},
        duration_ms=2000.0,
        language="vi",
    )

    # Perform atomic replace
    output = await worker.execute_stage(stage_input)
    assert output.output_path == str(target_file)

    await asyncio.wait_for(observed_updated.wait(), timeout=2)
    stop_reader.set()
    await reader_task

    assert observed_initial.is_set() and observed_updated.is_set()
    assert read_observations[0] == len(initial_content)
    final_content = target_file.read_bytes()
    assert final_content.startswith(b"VALID_RENDER_CHUNK_0")


# ==============================================================================
# SECTION 2: Duplicate Queue Storm & Inflight Exclusivity
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_duplicate_storm_lrem_and_inflight_protection() -> None:
    """Inject 30 duplicate queue items with varying formats, legacy item_ids, and retry_count tags.
    Verify:
    1. QueueConsumerBase canonicalizes and deduplicates in Redis.
    2. InflightService rejects any concurrent duplicate claims.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    inflight = InflightService(bb)

    job_id = "job-storm-101"
    chunk_index = 2
    language = "vi"

    # Enqueue a storm of duplicates with different formatting variants
    duplicate_payloads = [
        {"job_id": job_id, "chunk_index": chunk_index, "item_id": "legacy_bare_id", "language": language},
        {"job_id": job_id, "chunk_index": chunk_index, "item_id": f"{job_id}:chunk:{chunk_index}:{language}", "language": language},
        {"job_id": job_id, "chunk_index": chunk_index, "item_id": f"job:{job_id}:chunk:{chunk_index}:{language}", "language": language},
        {"job_id": job_id, "chunk_index": chunk_index, "item_id": f"job:{job_id}:chunk:{chunk_index}:{language}", "language": language, "retry_count": 1},
        {"job_id": job_id, "chunk_index": chunk_index, "item_id": f"job:{job_id}:chunk:{chunk_index}:{language}", "language": language, "retry_count": 2},
    ] * 6  # 30 total enqueues

    for p in duplicate_payloads:
        await consumer.enqueue("queue:overlay_chunk", p)

    # After deduplicated enqueues, queue length should be exactly 1
    queued_items = await redis.lrange("queue:overlay_chunk", 0, -1)
    assert len(queued_items) == 1, f"Expected 1 deduplicated queue item, found {len(queued_items)}"

    decoded = json.loads(queued_items[0].decode())
    assert decoded["item_id"] == f"job:{job_id}:chunk:{chunk_index}:{language}"

    # Now simulate 5 concurrent workers trying to claim the same chunk item_id simultaneously
    claims = await asyncio.gather(*(
        inflight.claim(
            stage="overlay_chunk",
            item_id=decoded["item_id"],
            worker_id=f"overlay_worker_{w_idx}",
            ttl=60,
            payload=decoded,
        )
        for w_idx in range(5)
    ))

    # Exactly 1 claim must succeed (True), 4 must be rejected (False)
    assert claims.count(True) == 1, f"Expected exactly 1 True claim, got: {claims}"
    assert claims.count(False) == 4, f"Expected 4 False claims, got: {claims}"


@pytest.mark.asyncio
async def test_adversarial_parallel_worker_stampede_single_execution(tmp_path: Path) -> None:
    """Simulate 4 parallel workers racing on 4 identical duplicate items in the queue (simulating raw un-deduplicated edge case).
    Verify that only ONE worker executes and succeeds, while the other 3 cleanly drop the duplicate item.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    service = _AdversarialOverlayRenderService(delay_min=0.02, delay_max=0.04)

    job_id = "job-stampede"
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"stampede_src")
    vchunk = tmp_path / "chunk_0.mp4"
    vchunk.write_bytes(b"vchunk_0")
    tts_audio = tmp_path / "tts_0.mp3"
    tts_audio.write_bytes(b"tts_audio_0")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": "1",
        "total_chunks": "1",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })
    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vchunk),
        "chunk_start_ms": "0.0",
        "chunk_duration_ms": "2000.0",
        "total_segments": "1",
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.PENDING.value,
    })
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "start_ms": "100",
        "end_ms": "1500",
        "translated": "Stampede Test",
        "tts_state": StageState.DONE.value,
        "audio_path": str(tts_audio),
        "tts_duration_ms": "1400",
    })

    # Manually push 4 identical items directly to Redis queue (bypassing enqueue dedup to stress worker-side claim)
    item_payload = json.dumps({
        "job_id": job_id,
        "chunk_index": 0,
        "item_id": f"job:{job_id}:chunk:0:vi",
        "language": "vi",
    })
    for _ in range(4):
        await redis.rpush("queue:overlay_chunk", item_payload)

    workers = [
        _create_test_worker(redis, bb, consumer, service, worker_id=f"overlay_stampede_{i}")
        for i in range(4)
    ]

    processed_statuses: list[str] = []

    async def run_worker(w: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(w.queue_name, timeout=1)
        if item:
            res = await w._process_item(item)
            processed_statuses.append("PROCESSED" if res else "SKIPPED_OR_DROPPED")

    await asyncio.gather(*(run_worker(w) for w in workers))

    # Exactly 1 render should have occurred in the service
    assert service.render_count == 1, f"Expected exactly 1 render call, got {service.render_count}"

    # Verify output file exists and is intact
    expected_file = Path((await bb.get_chunk_fields(job_id, 0))["overlay_chunk_path"])
    assert expected_file.exists()


@pytest.mark.asyncio
async def test_adversarial_cross_language_concurrency_no_inflight_interference() -> None:
    """Ensure that chunk 0 for language 'vi' and chunk 0 for language 'en' have distinct item_ids
    and can be claimed simultaneously without interfering with each other.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    inflight = InflightService(bb)

    job_id = "job-cross-lang"
    item_id_vi = _canonical_queue_item("overlay_chunk", {"job_id": job_id, "chunk_index": 0, "language": "vi"})["item_id"]
    item_id_en = _canonical_queue_item("overlay_chunk", {"job_id": job_id, "chunk_index": 0, "language": "en"})["item_id"]

    assert item_id_vi == f"job:{job_id}:chunk:0:vi"
    assert item_id_en == f"job:{job_id}:chunk:0:en"
    assert item_id_vi != item_id_en

    claim_vi = await inflight.claim(
        stage="overlay_chunk",
        item_id=item_id_vi,
        worker_id="worker-vi",
        ttl=60,
        payload={"job_id": job_id, "chunk_index": 0, "language": "vi"},
    )
    claim_en = await inflight.claim(
        stage="overlay_chunk",
        item_id=item_id_en,
        worker_id="worker-en",
        ttl=60,
        payload={"job_id": job_id, "chunk_index": 0, "language": "en"},
    )

    assert claim_vi is True, "Claim for VI must succeed"
    assert claim_en is True, "Claim for EN must succeed concurrently without blocking"


# ==============================================================================
# SECTION 3: Environment Bounds Fuzzing & Static Config Stress
# ==============================================================================

def test_adversarial_static_config_fuzzing_matrix() -> None:
    """Fuzz SEVER_OVERLAY_CHUNK_WORKERS with a large matrix of adversarial and boundary inputs.

    Ground truth (sever/config/static.py:get_overlay_chunk_workers): default is 4
    when unset or invalid, clamped to [1,8].
    """
    test_cases: list[tuple[str | None, int]] = [
        (None, 4),                 # Unset -> default 4
        ("", 4),                   # Blank -> default 4
        ("   ", 4),                # Whitespace -> default 4
        ("\t\n", 4),               # Control whitespace -> default 4
        ("-1", 4),                 # Negative -> default 4
        ("-9999", 4),              # Large negative -> default 4
        ("0", 4),                  # Zero -> default 4
        ("1", 1),                  # Min valid -> 1
        ("2", 2),                  # Normal -> 2
        ("3", 3),                  # Normal -> 3
        ("4", 4),                  # Normal -> 4
        ("7", 7),                  # Normal -> 7
        ("8", 8),                  # Max valid -> 8
        ("9", 8),                  # Above max -> clamped to 8
        ("16", 8),                 # 16 -> clamped to 8
        ("100", 8),                # 100 -> clamped to 8
        ("999999", 8),             # Huge -> clamped to 8
        ("2.5", 4),                # Float string -> fallback 4
        ("3.0", 4),                # Float string -> fallback 4
        ("NaN", 4),                # Invalid -> fallback 4
        ("inf", 4),                # Invalid -> fallback 4
        ("four", 4),               # English string -> fallback 4
        ("4 workers", 4),          # Mixed -> fallback 4
        ("4; rm -rf /", 4),        # Injection attempt -> fallback 4
        (" 4 ", 4),                # Trimmed valid int -> 4
        (" 8 ", 8),                # Trimmed valid int -> 8
    ]

    for env_val, expected in test_cases:
        if env_val is None:
            with patch.dict(os.environ, {}, clear=True):
                assert get_overlay_chunk_workers() == expected, f"Failed for unset env"
        else:
            with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": env_val}):
                actual = get_overlay_chunk_workers()
                assert actual == expected, f"Failed for SEVER_OVERLAY_CHUNK_WORKERS={env_val!r}: expected {expected}, got {actual}"


# ==============================================================================
# SECTION 4: Out-of-Order 8-Chunk Barrier Synchronization Under Concurrency
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_eight_chunks_barrier_race_condition_under_concurrency(tmp_path: Path) -> None:
    """Stress test out-of-order completion across 8 chunks completing in randomized shuffled order.
    Verify that `final_concat` is triggered exactly ONCE and strictly upon the 8th completed chunk.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)

    job_id = "job-barrier-8chunks"
    num_chunks = 8

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "source.mp4"),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    chunk_files: dict[int, str] = {}
    for i in range(num_chunks):
        p = tmp_path / f"chunk_{i:04d}_vi.mp4"
        p.write_bytes(f"chunk_data_{i}".encode())
        chunk_files[i] = str(p)
        await redis.hset(chunk_key(job_id, i), mapping={
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = bb
    worker._queue_consumer = consumer

    # Random permutation of chunk indices 0..7
    random_order = list(range(num_chunks))
    random.shuffle(random_order)

    for step, ci in enumerate(random_order):
        out = OverlayChunkOutput(
            job_id=job_id,
            chunk_index=ci,
            output_path=chunk_files[ci],
            duration_ms=2500.0,
            language="vi",
        )
        await worker.persist_done(out)
        await redis.hset(chunk_key(job_id, ci), mapping={
            "overlay_chunk_state": StageState.DONE.value,
        })
        await worker.emit_next(out)

        final_queue = await redis.lrange("queue:final_concat", 0, -1)
        if step < num_chunks - 1:
            assert len(final_queue) == 0, f"Premature final_concat trigger at step {step}/{num_chunks} with chunk {ci}"
        else:
            assert len(final_queue) == 1, "final_concat queue must contain exactly 1 item upon completing the last chunk"

    # Confirm final item details
    item = json.loads(final_queue[0].decode())
    assert item["job_id"] == job_id
    assert item["language"] == "vi"


# ==============================================================================
# SECTION 5: Multi-Job Isolation & Fallback Copy Path Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_adversarial_concurrent_jobs_chunk_isolation(tmp_path: Path) -> None:
    """Ensure two distinct jobs (job-AAA and job-BBB) running chunk 0 concurrently do not collide
    in output files, Blackboard keys, or inflight claims.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    service = _AdversarialOverlayRenderService(delay_min=0.01, delay_max=0.02)

    job_a = "job-AAA"
    job_b = "job-BBB"
    dir_a = tmp_path / job_a / "overlay_chunks"
    dir_b = tmp_path / job_b / "overlay_chunks"
    dir_a.mkdir(parents=True, exist_ok=True)
    dir_b.mkdir(parents=True, exist_ok=True)

    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"shared_source_video")

    for jid, d in [(job_a, dir_a), (job_b, dir_b)]:
        await redis.hset(job_key(jid), mapping={
            "output_dir": str(d.parent),
            "video_path": str(src_video),
            "num_chunks": "1",
            "total_chunks": "1",
            "target_languages": '["vi"]',
            "watermark_state": StageState.DONE.value,
            "download_state": StageState.DONE.value,
        })
        await redis.hset(chunk_key(jid, 0), mapping={
            "video_chunk_path": str(src_video),
            "chunk_start_ms": "0.0",
            "chunk_duration_ms": "1000.0",
            "total_segments": "1",
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })
        await redis.hset(segment_key(jid, 0, 0), mapping={
            "start_ms": "0",
            "end_ms": "800",
            "translated": f"Text for {jid}",
            "tts_state": StageState.DONE.value,
            "audio_path": str(src_video),
            "tts_duration_ms": "800",
        })
        await consumer.enqueue("queue:overlay_chunk", {
            "job_id": jid,
            "chunk_index": 0,
            "item_id": f"{jid}:chunk:0:vi",
            "language": "vi",
        })

    worker_a = _create_test_worker(redis, bb, consumer, service, worker_id="worker_A")
    worker_b = _create_test_worker(redis, bb, consumer, service, worker_id="worker_B")

    async def run_worker(w: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(w.queue_name, timeout=1)
        if item:
            await w._process_item(item)

    await asyncio.gather(run_worker(worker_a), run_worker(worker_b))

    out_file_a = Path((await bb.get_chunk_fields(job_a, 0))["overlay_chunk_path"])
    out_file_b = Path((await bb.get_chunk_fields(job_b, 0))["overlay_chunk_path"])
    assert out_file_a.exists()
    assert out_file_b.exists()
    assert out_file_a != out_file_b

    fields_a = await bb.get_chunk_fields(job_a, 0)
    fields_b = await bb.get_chunk_fields(job_b, 0)
    assert fields_a.get("overlay_chunk_state") == StageState.DONE.value
    assert fields_b.get("overlay_chunk_state") == StageState.DONE.value
    assert fields_a.get("overlay_chunk_path") == str(out_file_a)
    assert fields_b.get("overlay_chunk_path") == str(out_file_b)


@pytest.mark.asyncio
async def test_adversarial_zero_segments_atomic_copy_fallback(tmp_path: Path) -> None:
    """When a chunk has no TTS segments, execute_stage still renders through the
    full visual pipeline (reframe/scale/blur) so output dimensions match the
    render profile, avoiding dimension mismatches in final_concat.
    """
    from unittest.mock import AsyncMock
    from sever.services.overlay_render_service import OverlayRenderService

    mock_service = OverlayRenderService.__new__(OverlayRenderService)

    async def _fake_render(source, segments, output, config, duration):
        Path(output).write_bytes(b"RENDERED_PASSTHROUGH")
        return True

    mock_service._render_single_pass = _fake_render

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = mock_service
    output_dir = tmp_path / "zero_seg_job" / "overlay_chunks"
    output_dir.mkdir(parents=True, exist_ok=True)
    out_file = output_dir / "chunk_0000_vi.mp4"

    src_video = tmp_path / "src_silent.mp4"
    src_video.write_bytes(b"SILENT_VIDEO_CONTENT_12345")

    stage_input = OverlayChunkInput(
        job_id="zero_seg_job",
        chunk_index=0,
        source_video=str(src_video),
        segments=[],
        output_path=str(out_file),
        render_config={},
        duration_ms=2000.0,
        language="vi",
    )

    out = await worker.execute_stage(stage_input)
    assert out.output_path == str(out_file)
    assert out_file.exists()
    assert out_file.read_bytes() == b"RENDERED_PASSTHROUGH"

    assert list(output_dir.glob("*.tmp*")) == []

