from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.inflight import InflightService
from sever.core.keys import chunk_key, job_key
from sever.services.audio_chunk_service import AudioChunkService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.audio_chunk_worker import AudioChunkWorker


class _Chunker:
    async def split_into_chunks(self, stage_input):
        return type(
            "Result",
            (),
            {
                "num_chunks": 1,
                "chunk_paths": ["/tmp/chunk0.wav"],
                "split_points": [0.0, 5.0],
                "video_chunk_paths": ["/tmp/video_chunk0.mp4"],
            },
        )()


def _worker(redis: _FakeRedis) -> AudioChunkWorker:
    worker = AudioChunkWorker.__new__(AudioChunkWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._inflight = AsyncMock(wraps=InflightService(worker._blackboard))
    worker._heartbeat = AsyncMock()
    worker.queue_name = "queue:stt"
    worker._metrics = type(
        "Metrics",
        (),
        {
            "record_stage_duration": AsyncMock(),
            "record_stage_error": AsyncMock(),
            "record_stage_success": AsyncMock(),
            "record_stage_latency": AsyncMock(),
        },
    )()
    worker._event_emitter = None
    worker._adapter = _Chunker()
    worker.stage = "audio_chunk"
    worker.worker_id = "audio-test"
    worker._inflight_ttl = 60
    return worker


def test_audio_chunk_service_resolves_local_ffmpeg(monkeypatch, tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    ffmpeg = tools_dir / "ffmpeg"
    ffmpeg.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("sever.config.static.get_tools_dir", lambda: tools_dir)

    assert AudioChunkService()._ffmpeg_command() == str(ffmpeg)


@pytest.mark.asyncio
async def test_resolve_audio_source_prefers_downloaded_audio_artifact(monkeypatch, tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    video_path = output_dir / "episode.f100026.mp4"
    audio_artifact = output_dir / "episode.f30280.m4a"
    video_path.write_bytes(b"video-only")
    audio_artifact.write_bytes(b"audio")
    commands: list[list[str]] = []

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        commands.append([str(part) for part in cmd])
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(AudioChunkService, "_ffmpeg_command", lambda self: "ffmpeg")

    audio_path = await AudioChunkService()._resolve_audio_source(
        str(video_path),
        None,
        str(output_dir),
    )

    assert audio_path == str(output_dir / "audio_original.wav")
    assert commands[0][2] == str(audio_artifact)


@pytest.mark.asyncio
async def test_resolve_audio_source_ignores_existing_audio_chunks(monkeypatch, tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    video_path = output_dir / "full_video.mp4"
    video_path.write_bytes(b"full-video")
    # Simulate leftovers from a failed previous audio_chunk run
    stale_chunk = output_dir / "audio_chunk_0.wav"
    stale_chunk.write_bytes(b"partial-audio")
    commands: list[list[str]] = []

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        commands.append([str(part) for part in cmd])
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(AudioChunkService, "_ffmpeg_command", lambda self: "ffmpeg")

    audio_path = await AudioChunkService()._resolve_audio_source(
        str(video_path),
        None,
        str(output_dir),
    )

    assert audio_path == str(output_dir / "audio_original.wav")
    # Must extract from full_video.mp4, NOT stale audio_chunk_0.wav
    assert commands[0][2] == str(video_path)


@pytest.mark.asyncio
async def test_persist_chunks_leaves_audio_chunk_lifecycle_to_stage_worker_base() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"audio_chunk_state": StageState.RUNNING.value})
    service = AudioChunkService(blackboard=BlackboardClient(redis))

    await service.persist_chunks(
        job_id="job-1",
        num_chunks=1,
        chunk_paths=["/tmp/chunk0.wav"],
        split_points=[0.0, 5.0],
        video_chunk_paths=["/tmp/video_chunk0.mp4"],
    )

    stored = await redis.hgetall(job_key("job-1"))
    assert stored[b"audio_chunk_state"] == StageState.RUNNING.value.encode()


@pytest.mark.asyncio
async def test_persist_chunks_initializes_all_chunk_stage_states() -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"audio_chunk_state": StageState.RUNNING.value})
    service = AudioChunkService(blackboard=BlackboardClient(redis))

    await service.persist_chunks(
        job_id="job-1",
        num_chunks=1,
        chunk_paths=["/tmp/chunk0.wav"],
        split_points=[0.0, 5.0],
        video_chunk_paths=["/tmp/video_chunk0.mp4"],
    )

    stored = await redis.hgetall(chunk_key("job-1", 0))
    assert stored[b"audio_segment_path"] == b"/tmp/chunk0.wav"
    assert stored[b"video_chunk_path"] == b"/tmp/video_chunk0.mp4"
    assert stored[b"chunk_start_ms"] == b"0.0"
    assert stored[b"chunk_end_ms"] == b"5000.0"
    assert stored[b"chunk_duration_ms"] == b"5000.0"
    assert stored[b"stt_state"] == StageState.PENDING.value.encode()
    assert stored[b"translate_state"] == StageState.PENDING.value.encode()
    assert stored[b"overlay_chunk_state"] == StageState.PENDING.value.encode()


@pytest.mark.asyncio
async def test_audio_chunk_process_item_marks_stage_done_after_persisting_chunks() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "audio_chunk_state": StageState.PENDING.value,
            "video_path": "/tmp/video.mp4",
            "output_dir": "/tmp/out",
        },
    )

    await worker._process_item({"job_id": "job-1", "item_id": "job-1"})

    job = await redis.hgetall(job_key("job-1"))
    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert job[b"audio_chunk_state"] == StageState.DONE.value.encode()
    assert job[b"num_chunks"] == b"1"
    import json
    assert chunk[b"audio_segment_path"] == b"/tmp/chunk0.wav"
    assert chunk[b"queue_state"] == b"queued"
    queued = [json.loads(item) for item in await redis.lrange("queue:stt", 0, -1)]
    assert queued == [{"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0"}]
    worker._queue_consumer.enqueue.assert_not_awaited()
