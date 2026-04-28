from __future__ import annotations

import json
from unittest.mock import AsyncMock, Mock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, segment_key
from sever.services.translation_service import TranslatedSegment, TranslationBatch, TranslationSegment, TranslationService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.translate_worker import TranslateOutput, TranslateWorker


def _worker(redis: _FakeRedis) -> TranslateWorker:
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._blackboard = BlackboardClient(redis)
    return worker


@pytest.mark.asyncio
async def test_translate_persist_done_creates_segment_records_for_downstream_workers() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    output = TranslateOutput(
        job_id="job-1",
        chunk_index=0,
        translated_segments=[
            {
                "index": 0,
                "text": "你好",
                "translated": "xin chào",
                "start": 0.0,
                "end": 1.2,
                "tier": "gpt",
            },
            {
                "index": 1,
                "text": "世界",
                "translated": "thế giới",
                "start": 1.2,
                "end": 2.5,
                "tier": "gpt",
            },
        ],
    )

    await worker.persist_done(output)

    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert json.loads(chunk[b"translated_segments"].decode()) == output.translated_segments
    assert chunk[b"translated_segments_count"] == b"2"

    first_segment = await redis.hgetall(segment_key("job-1", 0, 0))
    assert first_segment[b"text"] == "你好".encode()
    assert first_segment[b"translated"] == "xin chào".encode()
    assert first_segment[b"start"] == b"0.0"
    assert first_segment[b"end"] == b"1.2"
    assert first_segment[b"tier"] == b"gpt"
    assert first_segment[b"tts_state"] == StageState.PENDING.value.encode()
    assert first_segment[b"qc_state"] == StageState.PENDING.value.encode()
    assert first_segment[b"segment_render_state"] == StageState.PENDING.value.encode()


@pytest.mark.asyncio
async def test_translate_worker_only_emits_tts_items_after_translation() -> None:
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    output = TranslateOutput(
        job_id="job-1",
        chunk_index=0,
        translated_segments=[
            {"text": "hello", "translated": "xin chào", "start": 0.0, "end": 1.0},
            {"text": "world", "translated": "thế giới", "start": 1.0, "end": 2.0},
        ],
    )

    await worker.emit_next(output)

    worker._queue_consumer.enqueue.assert_any_await(
        "queue:tts",
        {"job_id": "job-1", "chunk_index": 0, "segment_index": 0, "item_id": "job-1:chunk:0:segment:0"},
    )
    worker._queue_consumer.enqueue.assert_any_await(
        "queue:tts",
        {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "item_id": "job-1:chunk:0:segment:1"},
    )
    assert worker._queue_consumer.enqueue.await_count == 2


def test_translation_service_records_web_provider_key_from_shared_tier_config() -> None:
    service = TranslationService(tier_configs=[])
    result = service._parse_json(
        '[{"index": 0, "translated": "xin chào"}]',
        [TranslationSegment(index=0, text="你好", start=0.0, end=1.0)],
        "my-web-provider",
    )

    assert result is not None
    assert result[0].tier_used == "my-web-provider"


def test_translation_service_rejects_mismatched_segment_count() -> None:
    service = TranslationService(tier_configs=[])
    result = service._parse_json(
        '[{"index": 0, "translated": "xin chào"}]',
        [
            TranslationSegment(index=0, text="你好", start=0.0, end=1.0),
            TranslationSegment(index=1, text="世界", start=1.0, end=2.0),
        ],
        "gpt",
    )

    assert result is None


def test_translation_service_rejects_malformed_items() -> None:
    service = TranslationService(tier_configs=[])
    result = service._parse_json(
        '[{"index": 0, "text": "xin chào"}]',
        [TranslationSegment(index=0, text="你好", start=0.0, end=1.0)],
        "gpt",
    )

    assert result is None


@pytest.mark.asyncio
async def test_translation_service_retries_invalid_output_before_falling_back_to_next_tier() -> None:
    class RetryThenFallbackService(TranslationService):
        def __init__(self) -> None:
            super().__init__(tier_configs=[{"provider": "gpt"}, {"provider": "ollama"}])
            self.calls: list[str] = []

        async def _request_translation(self, tier, sub, history, context):
            self.calls.append(tier["provider"])
            if tier["provider"] == "gpt":
                return '[{"index": 0, "translated": "还是中文"}]'
            return '[{"index": 0, "translated": "xin chào"}]'

    service = RetryThenFallbackService()
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert result.segments[0].translated == "xin chào"
    assert service.calls == ["gpt", "gpt", "ollama"]


@pytest.mark.asyncio
async def test_translation_service_reports_failure_when_all_tiers_return_invalid_text() -> None:
    class InvalidTranslationService(TranslationService):
        async def _request_translation(self, tier, segments, history, context):
            return '[{"index": 0, "translated": "还是中文"}]'

    service = InvalidTranslationService(tier_configs=[{"provider": "gpt"}])
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is False
    assert result.error == "translation_failed"
    assert result.segments == []


@pytest.mark.asyncio
async def test_translation_service_requests_ollama_generate_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"response": '[{"index": 0, "translated": "xin chào"}]'}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict, timeout: int):
            assert url == "http://localhost:11434/api/generate"
            assert json["model"] == "llama3.2:latest"
            assert json["stream"] is False
            assert "prompt" in json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(tier_configs=[{"provider": "ollama", "model": "llama3.2:latest"}])

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert result.segments[0].translated == "xin chào"
    assert result.segments[0].tier_used == "ollama"


@pytest.mark.asyncio
async def test_translate_worker_fails_stage_when_translation_service_reports_failure() -> None:
    class _FailingService:
        async def translate_batch(self, batch):
            return type("Result", (), {"segments": [], "success": False, "error": "translation_failed"})()

    class _Adapter:
        async def get_service(self):
            return _FailingService()

        def build_batch(self, segments, history, context):
            return object()

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._adapter = _Adapter()

    with pytest.raises(RuntimeError, match="translation_failed"):
        await worker.execute_stage(
            type(
                "Input",
                (),
                {"job_id": "job-1", "chunk_index": 0, "segments": [{"text": "你好"}], "history": [], "context": None},
            )()
        )
