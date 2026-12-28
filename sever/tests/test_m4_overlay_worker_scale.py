"""Milestone 4 (R2: Scale Worker Overlay Chunk Render - Registry, Config & Concurrency) Test Suite.

Covers:
1. Static Configuration & Bounds Clamping (SEVER_OVERLAY_CHUNK_WORKERS)
2. Registry WorkerTypeDefinition & Reconciler Scale Seeding
3. Concurrent execution of 4 OverlayChunkWorker instances popping 4 chunks in parallel
4. Zero file collisions, UUID temporary scratch files, and atomic os.replace moves
5. Out-of-order chunk completion and final_concat barrier gating
6. Inflight claim deduplication and race-free state transitions
7. Multi-language concurrent overlay chunk rendering and barrier isolation
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sever.config.static import get_overlay_chunk_workers
from sever.control.reconciler import WorkerControlReconciler
from sever.control.registry import (
    WORKER_TYPE_DEFINITIONS,
    get_worker_type_definition,
    is_singleton_worker,
)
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
    """Scale tests use fake media; keep OCR/ffprobe out of worker concurrency."""
    detector = MagicMock()
    detector.detect_segment_subtitles = AsyncMock(return_value=[])
    with patch("sever.workers.overlay_chunk_worker.WatermarkVisionService", return_value=detector):
        yield detector


def _make_test_overlay_worker(
    redis: _FakeRedis,
    bb: BlackboardClient,
    consumer: QueueConsumerBase,
    service: any,
    worker_id: str = "overlay_chunk-0",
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


# ==============================================================================
# Group 1: Static Configuration Parsing & Bounds Clamping
# ==============================================================================

def test_overlay_chunk_workers_default() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert get_overlay_chunk_workers() == 4


def test_overlay_chunk_workers_env_overrides() -> None:
    for count in (2, 3, 4, 6, 8):
        with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": str(count)}):
            assert get_overlay_chunk_workers() == count


def test_overlay_chunk_workers_bounds_and_clamping() -> None:
    # Scale is clamped to [1, 8]
    with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": "16"}):
        assert get_overlay_chunk_workers() == 8

    with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": "1"}):
        assert get_overlay_chunk_workers() == 1

    # Zero falls back to default 4
    with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": "0"}):
        assert get_overlay_chunk_workers() == 4

    # Negative falls back to default 4
    with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": "-4"}):
        assert get_overlay_chunk_workers() == 4


def test_overlay_chunk_workers_invalid_fallbacks() -> None:
    for invalid_val in ("", "   ", "abc", "two", "2.5", "@!#"):
        with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": invalid_val}):
            assert get_overlay_chunk_workers() == 4


# ==============================================================================
# Group 2: Registry & Reconciler Default Scale Alignment
# ==============================================================================

def test_overlay_chunk_registry_definition() -> None:
    defn = get_worker_type_definition("overlay_chunk")
    assert defn is not None
    assert defn.name == "overlay_chunk"
    assert defn.category == "pipeline"
    assert defn.supports_scale is True
    assert defn.singleton is False
    assert is_singleton_worker("overlay_chunk") is False


def test_overlay_chunk_registry_dynamic_default_scale() -> None:
    with patch.dict(os.environ, {"SEVER_OVERLAY_CHUNK_WORKERS": "4"}):
        from sever.control.registry import WorkerTypeDefinition
        dynamic_defn = WorkerTypeDefinition("overlay_chunk", "pipeline", default_scale=get_overlay_chunk_workers())
        assert dynamic_defn.default_scale == 4


@pytest.mark.asyncio
async def test_reconciler_seeds_overlay_chunk_scale() -> None:
    redis = _FakeRedis()
    reconciler = WorkerControlReconciler(redis)

    scale_map = await reconciler.build_desired_scale_map()
    assert "overlay_chunk" in scale_map
    assert scale_map["overlay_chunk"] == get_overlay_chunk_workers()


@pytest.mark.asyncio
async def test_reconciler_allows_scaling_overlay_chunk_to_four() -> None:
    redis = _FakeRedis()
    reconciler = WorkerControlReconciler(redis)

    state = await reconciler.write_control_state("overlay_chunk", desired_state="running", desired_scale=4)
    assert state.desired_scale == 4
    assert state.desired_state == "running"

    raw = await redis.hgetall("sv2:worker-control:overlay_chunk")
    assert raw[b"desired_scale"] == b"4"


# ==============================================================================
# Group 3: Queue Item Canonicalization & Inflight Deduplication
# ==============================================================================

def test_canonical_queue_item_overlay_chunk_with_language() -> None:
    item = {
        "job_id": "job-100",
        "chunk_index": 2,
        "item_id": "legacy:id",
        "language": "en",
        "retry_count": "1",
    }
    canonical = _canonical_queue_item("overlay_chunk", item)
    assert canonical["item_id"] == "job:job-100:chunk:2:en"
    assert canonical["language"] == "en"
    assert "retry_count" not in canonical


def test_canonical_queue_item_overlay_chunk_default_without_language() -> None:
    item = {
        "job_id": "job-100",
        "chunk_index": 3,
        "item_id": "legacy:id",
    }
    canonical = _canonical_queue_item("overlay_chunk", item)
    assert canonical["item_id"] == "job:job-100:chunk:3"


def test_legacy_variants_overlay_chunk() -> None:
    item = {
        "job_id": "job-100",
        "chunk_index": 1,
        "language": "vi",
    }
    variants = _legacy_queue_item_variants("overlay_chunk", item)
    variant_ids = [v["item_id"] for v in variants]
    assert "job-100:chunk:1:vi" in variant_ids
    assert "job:job-100:chunk:1:vi" in variant_ids
    assert "job-100:chunk:1" in variant_ids
    assert "job:job-100:chunk:1" in variant_ids


@pytest.mark.asyncio
async def test_queue_consumer_deduplicates_overlay_chunk_enqueues() -> None:
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    item1 = {"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0:vi", "language": "vi"}
    item2 = {"job_id": "job-1", "chunk_index": 0, "item_id": "job:job-1:chunk:0:vi", "language": "vi"}

    await consumer.enqueue("queue:overlay_chunk", item1)
    await consumer.enqueue("queue:overlay_chunk", item2)

    items = await redis.lrange("queue:overlay_chunk", 0, -1)
    assert len(items) == 1
    decoded = json.loads(items[0].decode())
    assert decoded["item_id"] == "job:job-1:chunk:0:vi"


@pytest.mark.asyncio
async def test_concurrent_duplicate_queue_items_inflight_claim_rejection() -> None:
    """When two workers dequeue duplicate items for the same chunk simultaneously,
    the second worker's inflight claim is rejected and the duplicate item is dropped.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    inflight = InflightService(bb)

    item_id = "job:job-dedup:chunk:1:vi"
    payload = {"job_id": "job-dedup", "chunk_index": "1"}

    # Worker 1 claims
    claim1 = await inflight.claim(
        stage="overlay_chunk",
        item_id=item_id,
        worker_id="overlay_chunk-w1",
        ttl=60,
        payload=payload,
    )
    assert claim1 is True

    # Worker 2 attempts concurrent claim on identical item_id
    claim2 = await inflight.claim(
        stage="overlay_chunk",
        item_id=item_id,
        worker_id="overlay_chunk-w2",
        ttl=60,
        payload=payload,
    )
    assert claim2 is False, "Duplicate inflight claim must be rejected"

    # Worker 1 releases after finishing
    await inflight.release(stage="overlay_chunk", item_id=item_id)

    # Next attempt succeeds
    claim3 = await inflight.claim(
        stage="overlay_chunk",
        item_id=item_id,
        worker_id="overlay_chunk-w3",
        ttl=60,
        payload=payload,
    )
    assert claim3 is True


# ==============================================================================
# Group 4: Concurrent Execution of 4 OverlayChunkWorkers
# ==============================================================================

class _MockOverlayRenderService:
    def __init__(self, delay: float = 0.02, fail_chunk: int | None = None) -> None:
        self.delay = delay
        self.fail_chunk = fail_chunk
        self.rendered_chunks: list[int] = []
        self.concurrent_active = 0
        self.max_concurrent_active = 0

    async def _render_single_pass(
        self,
        source_video: str,
        segments: list[dict],
        temp_output_path: str,
        render_config: dict,
        duration_ms: float,
    ) -> bool:
        self.concurrent_active += 1
        self.max_concurrent_active = max(self.max_concurrent_active, self.concurrent_active)
        try:
            if self.delay > 0:
                await asyncio.sleep(self.delay)

            # Check if this chunk is simulated to fail
            for seg in segments:
                if seg.get("chunk_index") == self.fail_chunk:
                    return False

            Path(temp_output_path).parent.mkdir(parents=True, exist_ok=True)
            Path(temp_output_path).write_bytes(f"rendered-{Path(temp_output_path).name}".encode())
            return True
        finally:
            self.concurrent_active -= 1


@pytest.mark.asyncio
async def test_four_concurrent_overlay_workers_process_four_chunks(tmp_path: Path) -> None:
    """Simulate 4 independent OverlayChunkWorker instances popping 4 chunks from queue:overlay_chunk concurrently."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    mock_service = _MockOverlayRenderService(delay=0.03)

    job_id = "job-scale-4w"
    num_chunks = 4
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "source.mp4"
    src_video.write_bytes(b"source_media")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare 4 video chunks and 1 TTS segment per chunk
    for i in range(num_chunks):
        vchunk = tmp_path / f"chunk_{i}.mp4"
        vchunk.write_bytes(f"video_chunk_{i}".encode())
        aseg = tmp_path / f"tts_{i}.mp3"
        aseg.write_bytes(f"tts_audio_{i}".encode())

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
            "translated": f"Sub text chunk {i}",
            "tts_state": StageState.DONE.value,
            "audio_path": str(aseg),
            "tts_duration_ms": "1900",
        })

        # Enqueue chunk to queue:overlay_chunk
        await consumer.enqueue("queue:overlay_chunk", {
            "job_id": job_id,
            "chunk_index": i,
            "item_id": f"{job_id}:chunk:{i}:vi",
            "language": "vi",
        })

    # Instantiate 4 workers
    workers: list[OverlayChunkWorker] = [
        _make_test_overlay_worker(redis, bb, consumer, mock_service, worker_id=f"overlay_chunk-{w_idx}")
        for w_idx in range(num_chunks)
    ]

    async def worker_run(worker: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(worker.queue_name, timeout=1)
        if item:
            await worker._process_item(item)

    # Run all 4 workers concurrently
    await asyncio.gather(*(worker_run(w) for w in workers))

    # Verify concurrency was achieved (max_concurrent_active > 1)
    assert mock_service.max_concurrent_active >= 2, f"Expected concurrency >= 2, got {mock_service.max_concurrent_active}"

    # Verify all chunks were rendered to the exact expected files
    for i in range(num_chunks):
        expected_file = Path((await bb.get_chunk_fields(job_id, i))["overlay_chunk_path"])
        assert expected_file.exists(), f"Missing output chunk file: {expected_file}"
        assert expected_file.read_bytes().startswith(b"rendered-")

        # Verify Blackboard chunk state is DONE
        chunk_fields = await bb.get_chunk_fields(job_id, i)
        assert chunk_fields.get("overlay_chunk_state") == StageState.DONE.value
        assert chunk_fields.get("overlay_chunk_path") == str(expected_file)

    # Verify no temp files remain in output_dir
    tmp_files = list((output_dir / "overlay_chunks").glob("*.tmp*"))
    assert tmp_files == [], f"Found uncleaned temporary files: {tmp_files}"

    # Verify final_concat was triggered exactly ONCE
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 1
    final_payload = json.loads(final_items[0].decode())
    assert final_payload["job_id"] == job_id
    assert final_payload["language"] == "vi"


# ==============================================================================
# Group 5: Zero Collision & Atomic File Replacement Safety
# ==============================================================================

@pytest.mark.asyncio
async def test_atomic_temp_file_creation_and_clean_replace(tmp_path: Path) -> None:
    """Verify that execute_stage stages render to UUID temp file and performs atomic replace."""
    service = _MockOverlayRenderService(delay=0.0)
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = service

    output_dir = tmp_path / "atomic_job" / "overlay_chunks"
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "chunk_0001_vi.mp4"
    src_video = tmp_path / "src1.mp4"
    src_video.write_bytes(b"vid1")
    tts_audio = tmp_path / "a.mp3"
    tts_audio.write_bytes(b"tts-audio")

    stage_input = OverlayChunkInput(
        job_id="atomic_job",
        chunk_index=1,
        source_video=str(src_video),
        segments=[{"abs_start_ms": 0, "abs_end_ms": 1000, "tts_path": str(tts_audio), "chunk_index": 1}],
        output_path=str(out_path),
        render_config={},
        duration_ms=2000.0,
        language="vi",
    )

    out = await worker.execute_stage(stage_input)
    assert out.output_path == str(out_path)
    assert out_path.exists()
    assert out_path.read_bytes().startswith(b"rendered-")

    # Temp file should have been replaced
    tmp_files = list(output_dir.glob("*.tmp*"))
    assert len(tmp_files) == 0


@pytest.mark.asyncio
async def test_temp_file_cleaned_up_on_render_failure(tmp_path: Path) -> None:
    """Verify that when rendering fails, the temporary file is unlinked and no corrupt output exists."""
    service = _MockOverlayRenderService(delay=0.0, fail_chunk=2)
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = service

    output_dir = tmp_path / "fail_job" / "overlay_chunks"
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "chunk_0002_vi.mp4"
    src_video = tmp_path / "src2.mp4"
    src_video.write_bytes(b"vid2")
    tts_audio = tmp_path / "a.mp3"
    tts_audio.write_bytes(b"tts-audio")

    stage_input = OverlayChunkInput(
        job_id="fail_job",
        chunk_index=2,
        source_video=str(src_video),
        segments=[{"abs_start_ms": 0, "abs_end_ms": 1000, "tts_path": str(tts_audio), "chunk_index": 2}],
        output_path=str(out_path),
        render_config={},
        duration_ms=2000.0,
        language="vi",
    )

    with pytest.raises(RuntimeError) as excinfo:
        await worker.execute_stage(stage_input)
    assert "Overlay chunk render failed" in str(excinfo.value)

    # Neither final file nor temp file should exist
    assert not out_path.exists()
    assert list(output_dir.glob("*.tmp*")) == []


# ==============================================================================
# Group 6: Out-of-Order Barrier Gating & Single FinalConcat Emission
# ==============================================================================

@pytest.mark.asyncio
async def test_out_of_order_completion_emits_final_concat_only_on_last_chunk(tmp_path: Path) -> None:
    """When chunks complete in out-of-order sequence (Chunk 3 -> Chunk 1 -> Chunk 2 -> Chunk 0),
    emit_next checks readiness and ensures queue:final_concat is enqueued ONLY once by the final chunk.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    job_id = "job-ooo-barrier"
    num_chunks = 4

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(tmp_path),
        "video_path": str(tmp_path / "source.mp4"),
        "num_chunks": str(num_chunks),
        "total_chunks": str(num_chunks),
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    # Prepare files and initialize chunks
    chunk_files = {}
    for i in range(num_chunks):
        p = tmp_path / f"chunk_{i:04d}_vi.mp4"
        p.write_bytes(f"chunk_{i}".encode())
        chunk_files[i] = str(p)
        await redis.hset(chunk_key(job_id, i), mapping={
            "stt_state": StageState.DONE.value,
            "translate_state": StageState.DONE.value,
            "overlay_chunk_state": StageState.PENDING.value,
        })

    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = bb
    worker._queue_consumer = consumer

    # Chunks complete in out-of-order sequence: 3, 1, 2, 0
    completion_order = [3, 1, 2, 0]

    for step, ci in enumerate(completion_order):
        # Mark chunk DONE in blackboard (simulating persist_done)
        output = OverlayChunkOutput(
            job_id=job_id,
            chunk_index=ci,
            output_path=chunk_files[ci],
            duration_ms=3000.0,
            language="vi",
        )
        await worker.persist_done(output)
        await redis.hset(chunk_key(job_id, ci), mapping={
            "overlay_chunk_state": StageState.DONE.value,
        })

        # Call emit_next
        await worker.emit_next(output)

        queued_final = await redis.lrange("queue:final_concat", 0, -1)
        if step < len(completion_order) - 1:
            # Not all chunks ready -> barrier holds -> queue:final_concat must be empty
            assert len(queued_final) == 0, f"final_concat prematurely emitted at step {step} for chunk {ci}"
        else:
            # Last chunk completed -> barrier releases -> queue:final_concat must have 1 item
            assert len(queued_final) == 1, "final_concat was not emitted on final chunk completion"


# ==============================================================================
# Group 7: Multi-Language Parallel Overlay Scaling
# ==============================================================================

@pytest.mark.asyncio
async def test_multi_language_concurrent_overlay_rendering(tmp_path: Path) -> None:
    """Verify that chunks for different languages (vi and en) render to separate files and trigger independent barriers."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    mock_service = _MockOverlayRenderService(delay=0.01)

    job_id = "job-multi-lang"
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    src_video = tmp_path / "src_ml.mp4"
    src_video.write_bytes(b"src_ml")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "video_path": str(src_video),
        "num_chunks": "1",
        "total_chunks": "1",
        "target_languages": '["vi", "en"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })

    vchunk = tmp_path / "chunk_0.mp4"
    vchunk.write_bytes(b"vchunk0")
    tts_vi = tmp_path / "tts_vi.mp3"
    tts_vi.write_bytes(b"audio_vi")
    tts_en = tmp_path / "tts_en.mp3"
    tts_en.write_bytes(b"audio_en")

    await redis.hset(chunk_key(job_id, 0), mapping={
        "video_chunk_path": str(vchunk),
        "chunk_start_ms": "0.0",
        "chunk_duration_ms": "2000.0",
        "total_segments": "1",
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "translate_state:en": StageState.DONE.value,
        "overlay_chunk_state": StageState.PENDING.value,
        "overlay_chunk_state:en": StageState.PENDING.value,
    })
    await redis.hset(segment_key(job_id, 0, 0), mapping={
        "start_ms": "100",
        "end_ms": "1500",
        "translated": "Xin chao",
        "translated_en": "Hello",
        "tts_state": StageState.DONE.value,
        "tts_state:en": StageState.DONE.value,
        "audio_path": str(tts_vi),
        "audio_path:en": str(tts_en),
        "tts_duration_ms": "1400",
        "tts_duration_ms:en": "1400",
    })

    # Enqueue both languages
    await consumer.enqueue("queue:overlay_chunk", {
        "job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:vi", "language": "vi"
    })
    await consumer.enqueue("queue:overlay_chunk", {
        "job_id": job_id, "chunk_index": 0, "item_id": f"{job_id}:chunk:0:en", "language": "en"
    })

    # Create 2 workers
    w_vi = _make_test_overlay_worker(redis, bb, consumer, mock_service, worker_id="overlay_chunk-vi")
    w_en = _make_test_overlay_worker(redis, bb, consumer, mock_service, worker_id="overlay_chunk-en")

    async def run_worker(w: OverlayChunkWorker) -> None:
        item = await consumer.dequeue(w.queue_name, timeout=1)
        if item:
            await w._process_item(item)

    await asyncio.gather(run_worker(w_vi), run_worker(w_en))

    # Verify both outputs exist independently
    fields = await bb.get_chunk_fields(job_id, 0)
    file_vi = Path(fields["overlay_chunk_path"])
    file_en = Path(fields["overlay_chunk_path:en"])
    assert file_vi != file_en
    assert file_vi.exists()
    assert file_en.exists()

    # Verify both final_concat messages were enqueued
    final_items = await redis.lrange("queue:final_concat", 0, -1)
    assert len(final_items) == 2
    languages_enqueued = {json.loads(it.decode())["language"] for it in final_items}
    assert languages_enqueued == {"vi", "en"}


# ==============================================================================
# Group 8: Chunk-Relative Timestamp Ordering Regression
# ==============================================================================

@pytest.mark.asyncio
async def test_chunk_relative_timestamps_keep_tail_segment_order(tmp_path: Path) -> None:
    """Regression: STT/translate timestamps are chunk-relative (each chunk is
    transcribed from t=0). Chunk 1's offset (~300s) is smaller than its own
    duration, so a tail segment whose relative start exceeds the offset must
    NOT be misread as an absolute time and relocated to the chunk head.
    """
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    consumer = QueueConsumerBase(redis)
    worker = _make_test_overlay_worker(redis, bb, consumer, _MockOverlayRenderService(delay=0.0))

    job_id = "job-tail-order"
    output_dir = tmp_path / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    vchunk = tmp_path / "vchunk1.mp4"
    vchunk.write_bytes(b"vchunk1")
    tts0 = tmp_path / "tts0.mp3"
    tts0.write_bytes(b"audio0")
    tts1 = tmp_path / "tts1.mp3"
    tts1.write_bytes(b"audio1")

    await redis.hset(job_key(job_id), mapping={
        "output_dir": str(output_dir),
        "num_chunks": "2",
        "total_chunks": "2",
        "target_languages": '["vi"]',
        "watermark_state": StageState.DONE.value,
        "download_state": StageState.DONE.value,
    })
    await redis.hset(chunk_key(job_id, 1), mapping={
        "video_chunk_path": str(vchunk),
        "chunk_start_ms": "300000.0",
        "chunk_duration_ms": "310000.0",
        "total_segments": "2",
        "stt_state": StageState.DONE.value,
        "translate_state": StageState.DONE.value,
        "overlay_chunk_state": StageState.PENDING.value,
    })
    await redis.hset(segment_key(job_id, 1, 0), mapping={
        "start": "1.0",
        "end": "4.0",
        "translated": "Mo dau",
        "tts_state": StageState.DONE.value,
        "audio_path": str(tts0),
        "tts_duration_ms": "2500",
    })
    await redis.hset(segment_key(job_id, 1, 1), mapping={
        "start": "305.0",
        "end": "309.0",
        "translated": "Ket thuc",
        "tts_state": StageState.DONE.value,
        "audio_path": str(tts1),
        "tts_duration_ms": "2500",
    })

    stage_input = await worker.load_input(
        {"job_id": job_id, "chunk_index": 1, "item_id": f"{job_id}:chunk:1:vi", "language": "vi"}
    )

    assert [s["segment_index"] for s in stage_input.segments] == [0, 1]
    assert stage_input.segments[0]["abs_start_ms"] == pytest.approx(1000.0)
    assert stage_input.segments[1]["abs_start_ms"] == pytest.approx(305000.0)
