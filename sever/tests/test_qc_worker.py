from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import segment_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.qc_worker import QCOutput, QCWorker


class _Service:
    def __init__(self) -> None:
        self.validate_audio = AsyncMock(return_value=(True, "ok"))
        self.detect_silence = AsyncMock(return_value=(0.0, 0.0))
        self.trim_silence = AsyncMock(side_effect=self._trim_silence)

    async def _trim_silence(self, input_path: str, output_path: str, start: float, end: float) -> bool:
        Path(output_path).write_bytes(b"trimmed")
        return True


def _worker(redis: _FakeRedis, service: _Service | None = None) -> QCWorker:
    worker = QCWorker.__new__(QCWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._service = service or _Service()
    return worker


@pytest.mark.asyncio
async def test_qc_worker_loads_tts_audio_path_from_segment_record() -> None:
    redis = _FakeRedis()
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={"audio_path": "/tmp/seg.mp3", "translated": "xin chào"},
    )
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.audio_path == "/tmp/seg.mp3"
    assert stage_input.text == "xin chào"


@pytest.mark.asyncio
async def test_qc_worker_fails_when_audio_path_is_missing() -> None:
    worker = _worker(_FakeRedis())

    with pytest.raises(ValueError, match="Missing audio_path"):
        await worker.validate_preconditions(
            await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})
        )


@pytest.mark.asyncio
async def test_qc_worker_fails_invalid_audio_for_recovery() -> None:
    service = _Service()
    service.validate_audio.return_value = (False, "corrupt_file")
    worker = _worker(_FakeRedis(), service)

    with pytest.raises(RuntimeError, match="Audio validation failed: corrupt_file"):
        await worker.execute_stage(
            type("Input", (), {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "audio_path": "/tmp/bad.mp3"})()
        )


@pytest.mark.asyncio
async def test_qc_worker_trims_silence_and_persists_metadata_without_qc_state() -> None:
    redis = _FakeRedis()
    service = _Service()
    service.detect_silence.return_value = (0.2, 0.1)
    worker = _worker(redis, service)

    output = await worker.execute_stage(
        type("Input", (), {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "audio_path": "/tmp/seg.mp3"})()
    )
    await worker.persist_done(output)

    service.trim_silence.assert_awaited_once_with("/tmp/seg.mp3", "/tmp/seg_trimmed.mp3", 0.2, 0.1)
    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"audio_path"] == b"/tmp/seg.mp3"
    assert segment[b"qc_mode"] == b"trim_silence"
    assert segment[b"qc_trimmed"] == b"true"
    assert b"qc_state" not in segment


@pytest.mark.asyncio
async def test_qc_worker_persists_fast_check_metadata_without_trim() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker.persist_done(QCOutput("job-1", 0, 1, "/tmp/seg.mp3", qc_mode="fast_check", trimmed=False))

    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"audio_path"] == b"/tmp/seg.mp3"
    assert segment[b"qc_mode"] == b"fast_check"
    assert segment[b"qc_trimmed"] == b"false"
    assert b"qc_state" not in segment


@pytest.mark.asyncio
async def test_qc_worker_emits_segment_render_only_after_video_clip_done() -> None:
    redis = _FakeRedis()
    await redis.hset(segment_key("job-1", 0, 1), mapping={"video_clip_state": StageState.DONE.value})
    worker = _worker(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(QCOutput("job-1", 0, 1, "/tmp/seg.mp3"))

    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:segment_render",
        {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "item_id": "job-1:chunk:0:segment:1"},
    )


@pytest.mark.asyncio
async def test_qc_worker_waits_when_video_clip_is_not_done() -> None:
    worker = _worker(_FakeRedis())
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    await worker.emit_next(QCOutput("job-1", 0, 1, "/tmp/seg.mp3"))

    worker._queue_consumer.enqueue.assert_not_awaited()
