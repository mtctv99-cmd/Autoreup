from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key, segment_key
from sever.config.runtime_settings import ConfigClass
from sever.config.activation import activate_config
from sever.services import tts_service
from sever.services.tts_service import TTSService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.tts_worker import TTSWorker


class _Adapter:
    async def _get_profile_tts_config(self, profile_id: str):
        return {"voice_id": "vi", "engine": "gtts"}

    async def generate_audio(self, *, text: str, voice_id: str, engine: str, output_path: str) -> bool:
        return True


def _worker(redis: _FakeRedis) -> TTSWorker:
    worker = TTSWorker.__new__(TTSWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._adapter = _Adapter()
    return worker


@pytest.mark.asyncio
async def test_tts_worker_loads_only_segment_hash_translated_text(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={"text": "你好", "translated": "xin chào"},
    )
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.text == "xin chào"
    assert stage_input.voice_id == "vi"
    assert stage_input.engine == "gtts"
    assert stage_input.output_path == str(tmp_path / "tts" / "chunk_0" / "seg_1.mp3")


@pytest.mark.asyncio
async def test_tts_worker_uses_render_profile_voice_when_job_voice_is_auto(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)
    activate_config(
        ConfigClass.BUSINESS_PROFILE,
        {
            "render_profiles": {
                "shorts": {
                    "name": "Shorts",
                    "config": {"tts": {"voice_id": "vi-VN-HoaiMyNeural", "engine": "edge"}},
                }
            }
        },
        source="test",
        actor="test",
        reason="render_profile_voice",
    )
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "profile-1",
            "render_profile_id": "shorts",
            "voice_id": "auto",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "vi-VN-HoaiMyNeural"
    assert stage_input.engine == "edge"


@pytest.mark.asyncio
async def test_tts_worker_fails_when_segment_hash_is_missing(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    worker = _worker(redis)

    with pytest.raises(ValueError, match="No translated segment found"):
        await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})


@pytest.mark.asyncio
async def test_tts_worker_rejects_empty_translated_text(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "   "})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    with pytest.raises(ValueError, match="Empty translated text"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_tts_worker_persists_audio_path_and_emits_qc(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)
    await worker.emit_next(output)

    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"audio_path"] == str(tmp_path / "tts" / "chunk_0" / "seg_1.mp3").encode()
    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:qc",
        {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "item_id": "job-1:chunk:0:segment:1"},
    )


def test_tts_service_keeps_explicit_engine_slots() -> None:
    service = TTSService()

    assert set(service._engine_resolvers()) == {"tiktok", "edge", "gtts", "f5"}


@pytest.mark.asyncio
async def test_tts_service_rejects_unknown_engine_without_fallback() -> None:
    service = TTSService()
    service._edge.generate = AsyncMock(return_value=True)

    result = await service.generate("hello", "vi", "unknown", "/tmp/out.mp3")

    assert result is False
    service._edge.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tts_service_gtts_maps_voice_to_language(tmp_path: Path) -> None:
    service = TTSService()
    generator = AsyncMock(return_value=True)
    service._gtts._generate_audio = generator

    result = await service.generate("xin chào", "vi_female_1", "gtts", str(tmp_path / "out.mp3"))

    assert result is True
    generator.assert_awaited_once_with("xin chào", "vi", str(tmp_path / "out.mp3"))


@pytest.mark.asyncio
async def test_f5_tts_slot_fails_clearly(tmp_path: Path) -> None:
    engine = tts_service.F5TTSEngine()

    with pytest.raises(RuntimeError, match="f5_tts_not_implemented"):
        await engine.generate("xin chào", "voice", str(tmp_path / "out.wav"))
