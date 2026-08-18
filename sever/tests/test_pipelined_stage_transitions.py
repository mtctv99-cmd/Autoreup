"""Unit tests for Milestone 3 (R1): Chunk-Level Pipelining & Overlapping Stage Transitions."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadOutput, DownloadWorker
from sever.workers.stt_worker import STTOutput, STTWorker
from sever.workers.translate_worker import TranslateInput, TranslateOutput, TranslateWorker
from sever.workers.tts_worker import TTSOutput, TTSWorker
from sever.workers.watermark_worker import WatermarkOutput, WatermarkWorker


@pytest.mark.asyncio
async def test_download_worker_emits_both_audio_chunk_and_watermark() -> None:
    """DownloadWorker.emit_next() emits both audio_chunk and watermark for early overlap."""
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = DownloadOutput(job_id="job-100", video_path="/data/source.mp4", duration=120.0)
    await worker.emit_next(output)

    assert worker._queue_consumer.enqueue.await_count == 2
    calls = worker._queue_consumer.enqueue.await_args_list
    assert calls[0] == call("queue:audio_chunk", {"job_id": "job-100", "item_id": "job-100"})
    assert calls[1] == call("queue:watermark", {"job_id": "job-100", "item_id": "job-100"})


@pytest.mark.asyncio
async def test_watermark_readiness_only_requires_download_done(tmp_path: Path) -> None:
    """Watermark stage is ready as soon as download is done, without waiting for chunks/translate."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    video = tmp_path / "vid.mp4"
    video.write_bytes(b"vid")

    await redis.hset(job_key("job-wm"), mapping={
        "download_state": StageState.DONE.value,
        "video_path": str(video),
        "num_chunks": "4",
    })
    # Chunks are not translated or even created yet
    readiness = await check_stage_readiness(bb, "job-wm", "watermark")
    assert readiness.ready is True


@pytest.mark.asyncio
async def test_translate_readiness_per_chunk() -> None:
    """Chunk 0 is ready for translate as soon as chunk 0 STT is done, regardless of chunk 1."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("job-ch"), mapping={"num_chunks": "2"})

    # Chunk 0 has completed STT with segments
    await redis.hset(chunk_key("job-ch", 0), mapping={
        "stt_state": StageState.DONE.value,
        "segments": json.dumps([{"text": "Xin chao", "start": 0.0, "end": 1.0}]),
    })
    # Chunk 1 is still pending STT
    await redis.hset(chunk_key("job-ch", 1), mapping={
        "stt_state": StageState.PENDING.value,
    })

    # Chunk 0 ready
    r0 = await check_stage_readiness(bb, "job-ch", "translate", chunk_index=0)
    assert r0.ready is True

    # Chunk 1 not ready
    r1 = await check_stage_readiness(bb, "job-ch", "translate", chunk_index=1)
    assert r1.ready is False
    assert "stt_state" in r1.missing


@pytest.mark.asyncio
async def test_stt_worker_emits_translate_per_chunk() -> None:
    """STTWorker immediately emits the completed chunk to queue:translate."""
    worker = STTWorker.__new__(STTWorker)
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = STTOutput(
        job_id="job-stream",
        chunk_index=2,
        segments=[{"text": "Sample text", "start": 10.0, "end": 15.0}],
        output_dir="/tmp",
    )
    await worker.emit_next(output)

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:translate",
        {"job_id": "job-stream", "chunk_index": 2, "item_id": "job-stream:chunk:2:translate"},
    )


@pytest.mark.asyncio
async def test_translate_worker_processes_chunk_and_emits_domino_tts() -> None:
    """TranslateWorker loads chunk segments, translates, emits domino to queue:tts, and marks chunk done."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)

    await redis.hset(job_key("job-domino"), mapping={
        "output_dir": "/tmp",
        "target_languages": '["vi"]',
        "num_chunks": "2",
    })
    await redis.hset(chunk_key("job-domino", 0), mapping={
        "segments": json.dumps([
            {"index": 0, "text": "Hello world", "start": 0.0, "end": 1.5},
            {"index": 1, "text": "How are you", "start": 1.5, "end": 3.0},
        ]),
    })

    class _MockTranslator:
        async def translate_batch(self, batch, on_partial_success=None):
            translated = [
                type("Seg", (), {"index": 0, "text": "Hello world", "translated": "Xin chao the gioi", "start": 0.0, "end": 1.5, "tier_used": "mock"}),
                type("Seg", (), {"index": 1, "text": "How are you", "translated": "Ban co khoe khong", "start": 1.5, "end": 3.0, "tier_used": "mock"}),
            ]
            if on_partial_success:
                await on_partial_success(translated)
            return type("Res", (), {"success": True, "segments": translated, "error": None})

    class _MockAdapter:
        async def get_translator(self):
            return _MockTranslator()

        def to_translation_batch(self, segments, history, context):
            return type("Batch", (), {"segments": segments, "source_language": "zh", "target_language": "vi"})

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._blackboard = bb
    worker._adapter = _MockAdapter()

    stage_input = await worker.load_input({"job_id": "job-domino", "chunk_index": 0, "item_id": "job-domino:chunk:0:translate"})
    assert len(stage_input.chunks) == 1
    assert stage_input.chunks[0]["chunk_index"] == 0

    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    # Verify chunk 0 translate_state is DONE
    chunk_data = await bb.get_chunk_fields("job-domino", 0)
    assert chunk_data.get("translate_state") == StageState.DONE.value
    assert "Xin chao the gioi" in chunk_data.get("translated_segments", "")

    # Verify TTS queue received domino items for both segments
    tts_items = await redis.lrange("queue:tts", 0, -1)
    assert len(tts_items) == 2
    items = [json.loads(i.decode()) for i in tts_items]
    assert items[0]["segment_index"] == 0
    assert items[1]["segment_index"] == 1


@pytest.mark.asyncio
async def test_tts_worker_emits_overlay_chunk_when_chunk_segments_done_and_watermark_done(tmp_path: Path) -> None:
    """TTSWorker emits chunk to queue:overlay_chunk when all segments of chunk are completed and watermark is DONE."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    video_chunk = tmp_path / "chunk_0.mp4"
    video_chunk.write_bytes(b"chunk0")
    audio_seg0 = tmp_path / "seg_0.mp3"
    audio_seg0.write_bytes(b"audio0")

    await redis.hset(job_key("job-ol"), mapping={
        "watermark_state": StageState.DONE.value,
        "output_dir": str(tmp_path),
    })
    await redis.hset(chunk_key("job-ol", 0), mapping={
        "video_chunk_path": str(video_chunk),
        "total_segments": "1",
        "translate_state": StageState.DONE.value,
    })
    await redis.hset(segment_key("job-ol", 0, 0), mapping={
        "translated": "Xin chao",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg0),
        "tts_duration_ms": "1000",
    })

    worker = TTSWorker.__new__(TTSWorker)
    worker._blackboard = bb
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = TTSOutput(
        job_id="job-ol",
        chunk_index=0,
        segment_index=0,
        audio_path=str(audio_seg0),
        audio_check_mode="validated",
        trimmed=False,
        tts_duration_ms=1000.0,
        language="vi",
    )
    await worker.emit_next(output)

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": "job-ol", "chunk_index": 0, "item_id": "job-ol:chunk:0:vi", "language": "vi"},
    )


@pytest.mark.asyncio
async def test_tts_worker_delays_overlay_emit_if_watermark_running(tmp_path: Path) -> None:
    """TTSWorker does not emit overlay_chunk if watermark is still running."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    video_chunk = tmp_path / "chunk_0.mp4"
    video_chunk.write_bytes(b"chunk0")
    audio_seg0 = tmp_path / "seg_0.mp3"
    audio_seg0.write_bytes(b"audio0")

    await redis.hset(job_key("job-wm-wait"), mapping={
        "watermark_state": StageState.RUNNING.value,
        "output_dir": str(tmp_path),
    })
    await redis.hset(chunk_key("job-wm-wait", 0), mapping={
        "video_chunk_path": str(video_chunk),
        "total_segments": "1",
        "translate_state": StageState.DONE.value,
    })
    await redis.hset(segment_key("job-wm-wait", 0, 0), mapping={
        "translated": "Xin chao",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg0),
        "tts_duration_ms": "1000",
    })

    worker = TTSWorker.__new__(TTSWorker)
    worker._blackboard = bb
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = TTSOutput(
        job_id="job-wm-wait",
        chunk_index=0,
        segment_index=0,
        audio_path=str(audio_seg0),
        audio_check_mode="validated",
        trimmed=False,
        tts_duration_ms=1000.0,
        language="vi",
    )
    await worker.emit_next(output)

    worker._queue_consumer.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_watermark_worker_emits_ready_overlay_chunks(tmp_path: Path) -> None:
    """WatermarkWorker checks for already-ready chunks when watermark finishes and enqueues them."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    video_chunk0 = tmp_path / "chunk_0.mp4"
    video_chunk0.write_bytes(b"chunk0")
    audio_seg0 = tmp_path / "seg_0.mp3"
    audio_seg0.write_bytes(b"audio0")

    # Set watermark_state to DONE (base class persists it before emit_next)
    await redis.hset(job_key("job-wm-emit"), mapping={
        "watermark_state": StageState.DONE.value,
        "output_dir": str(tmp_path),
        "num_chunks": "2",
    })
    # Chunk 0 has TTS done
    await redis.hset(chunk_key("job-wm-emit", 0), mapping={
        "video_chunk_path": str(video_chunk0),
        "total_segments": "1",
        "translate_state": StageState.DONE.value,
    })
    await redis.hset(segment_key("job-wm-emit", 0, 0), mapping={
        "translated": "Xin chao",
        "tts_state": StageState.DONE.value,
        "audio_path": str(audio_seg0),
        "tts_duration_ms": "1000",
    })
    # Chunk 1 is not ready
    await redis.hset(chunk_key("job-wm-emit", 1), mapping={
        "translate_state": StageState.PENDING.value,
    })

    worker = WatermarkWorker.__new__(WatermarkWorker)
    worker._blackboard = bb
    worker._queue_consumer = MagicMock()
    worker._queue_consumer.enqueue = AsyncMock()

    output = WatermarkOutput(job_id="job-wm-emit", blur_regions=[])
    await worker.emit_next(output)

    # Only chunk 0 is emitted
    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": "job-wm-emit", "chunk_index": 0, "item_id": "job-wm-emit:chunk:0:vi", "language": "vi"},
    )
