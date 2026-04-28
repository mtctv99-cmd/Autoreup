from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key
from sever.services.stt_service import STTService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.stt_worker import STTOutput, STTWorker


class _STTAdapter:
    def __init__(self, segments: list[dict]) -> None:
        self.segments = segments

    async def transcribe(self, audio_path: str, merge_segments: bool = False):
        return SimpleNamespace(segments=self.segments, num_segments=len(self.segments))


def _worker(redis: _FakeRedis, segments: list[dict]) -> STTWorker:
    worker = STTWorker.__new__(STTWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._inflight = type("Inflight", (), {"claim": AsyncMock(return_value=True), "release": AsyncMock()})()
    worker._metrics = type(
        "Metrics",
        (),
        {"record_stage_duration": AsyncMock(), "record_stage_error": AsyncMock()},
    )()
    worker._event_emitter = None
    worker._adapter = _STTAdapter(segments)
    worker.stage = "stt"
    worker.worker_id = "stt-test"
    worker._inflight_ttl = 60
    return worker


@pytest.mark.asyncio
async def test_stt_worker_forks_video_clip_and_translate() -> None:
    worker = STTWorker.__new__(STTWorker)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    output = STTOutput(
        job_id="job-1",
        chunk_index=3,
        segments=[{"text": "hello", "start": 0.0, "end": 1.0}],
        output_dir="",
    )

    await worker.emit_next(output)

    item = {"job_id": "job-1", "chunk_index": 3, "item_id": "job-1:chunk:3"}
    worker._queue_consumer.enqueue.assert_any_await("queue:video_clip", item)
    worker._queue_consumer.enqueue.assert_any_await("queue:translate", item)
    assert worker._queue_consumer.enqueue.await_count == 2


@pytest.mark.asyncio
async def test_stt_empty_segments_are_persisted_and_do_not_fail(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = _worker(redis, [])
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"fake wav")
    await redis.hset(
        job_key("job-1"),
        mapping={"output_dir": str(tmp_path)},
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "audio_segment_path": str(audio_path),
            "stt_state": StageState.PENDING.value,
        },
    )

    await worker._process_item({"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0"})

    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert chunk[b"stt_state"] == StageState.DONE.value.encode()
    assert json.loads(chunk[b"segments"].decode()) == []
    assert chunk[b"stt_segments_count"] == b"0"
    assert chunk[b"total_segments"] == b"0"


@pytest.mark.asyncio
async def test_stt_persist_done_writes_segment_counts() -> None:
    redis = _FakeRedis()
    worker = _worker(redis, [])
    output = STTOutput(
        job_id="job-1",
        chunk_index=0,
        segments=[{"text": "hello", "start": 0.0, "end": 1.0}],
        output_dir="",
    )

    await worker.persist_done(output)

    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert json.loads(chunk[b"segments"].decode()) == output.segments
    assert chunk[b"stt_segments_count"] == b"1"
    assert chunk[b"total_segments"] == b"1"


def test_stt_service_parses_sentence_timestamp_fallback() -> None:
    service = STTService.__new__(STTService)

    segments = service._parse_result(
        [
            {
                "sentence_info": [
                    {
                        "text": "你好。",
                        "timestamp": [[120, 300], [300, 980]],
                    }
                ]
            }
        ]
    )

    assert segments == [
        {
            "idx": 0,
            "text": "你好。",
            "start": 0.12,
            "end": 0.98,
            "duration": 0.86,
        }
    ]
