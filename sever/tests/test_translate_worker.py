from __future__ import annotations

import json
from unittest.mock import AsyncMock, Mock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.services.translation_service import TranslatedSegment, TranslationBatch, TranslationSegment, TranslationService, translate_title
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.translate_worker import TranslateInput, TranslateOutput, TranslateWorker


def _worker(redis: _FakeRedis) -> TranslateWorker:
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._heartbeat = AsyncMock()
    worker.queue_name = "queue:translate"
    return worker


@pytest.mark.asyncio
async def test_translate_preconditions_accept_empty_segments_for_speechless_chunks() -> None:
    """Empty segments are valid — speechless chunks produce no STT output."""
    worker = TranslateWorker.__new__(TranslateWorker)

    # Should not raise; empty segment list is allowed (speechless chunk path)
    await worker.validate_preconditions(
        TranslateInput(
            job_id="job-1",
            chunk_index=0,
            segments=[],
            history=[],
            context="",
        )
    )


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
    assert b"segment_render_state" not in first_segment


@pytest.mark.asyncio
async def test_translate_worker_only_emits_tts_items_after_translation(monkeypatch) -> None:
    async def fake_get_render_profile(profile_id: str):
        return {"workflow": {"mode": "tts_dubbed"}}

    monkeypatch.setattr("sever.workers.translate_worker.get_render_profile", fake_get_render_profile)
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._blackboard = type("Blackboard", (), {"get_job_fields": AsyncMock(return_value={"render_profile_id": "0"})})()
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


@pytest.mark.asyncio
async def test_translate_title_returns_original_when_no_tiers(monkeypatch) -> None:
    async def no_tiers():
        return []

    monkeypatch.setattr("sever.adapters.get_shared_translate_tiers", no_tiers)

    assert await translate_title("原始标题") == "原始标题"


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

        async def _request_translation(self, tier, sub, history, context, title_mode=False):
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
        async def _request_translation(self, tier, segments, history, context, title_mode=False):
            return '[{"index": 0, "translated": "还是中文"}]'

    service = InvalidTranslationService(tier_configs=[{"provider": "gpt"}])
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is False
    assert result.error == "translation_failed"
    assert result.segments == []


@pytest.mark.asyncio
async def test_translation_service_supports_google_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeGoogleTranslator:
        def __init__(self, source: str, target: str) -> None:
            assert source == "auto"
            assert target == "vi"

        def translate(self, text: str) -> str:
            return {"你好": "xin chào", "世界": "thế giới"}[text]

    monkeypatch.setattr("deep_translator.GoogleTranslator", FakeGoogleTranslator)
    service = TranslationService(tier_configs=[{"provider": "google"}])

    result = await service.translate_batch(
        TranslationBatch(
            segments=[
                TranslationSegment(index=0, text="你好", start=0.0, end=1.0),
                TranslationSegment(index=1, text="世界", start=1.0, end=2.0),
            ]
        )
    )

    assert result.success is True
    assert [segment.translated for segment in result.segments] == ["xin chào", "thế giới"]
    assert {segment.tier_used for segment in result.segments} == {"google"}


@pytest.mark.asyncio
async def test_translation_service_requests_ollama_generate_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"response": '[{"index": 0, "translated": "xin chào"}]'}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
    assert len(result.segments) == 1
    assert result.segments[0].translated == "xin chào"
    assert result.segments[0].tier_used == "ollama"


@pytest.mark.asyncio
async def test_translation_service_requests_openai_compatible_chat_completions_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"choices": [{"message": {"content": '[{"index": 0, "translated": "xin chào"}]'}}]}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
            assert url == "http://localhost:8002/v1/chat/completions"
            assert json["model"] == "copilot"
            assert json["messages"][0]["role"] == "system"
            assert json["stream"] is False
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "custom", "base_url": "http://localhost:8002/v1", "model": "copilot"}]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert len(result.segments) == 1
    assert result.segments[0].translated == "xin chào"
    assert result.segments[0].tier_used == "custom"


@pytest.mark.asyncio
async def test_translation_service_requests_copilot_with_default_endpoint_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"choices": [{"message": {"content": '[{"index": 0, "translated": "xin chào"}]'}}]}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
            assert url == "http://localhost:8002/v1/chat/completions"
            assert json["model"] == "copilot"
            assert json["messages"][0]["role"] == "system"
            assert json["stream"] is False
            assert headers == {}
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(tier_configs=[{"provider": "copilot"}])

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert result.segments[0].translated == "xin chào"
    assert result.segments[0].tier_used == "copilot"


@pytest.mark.asyncio
async def test_translation_service_accepts_event_stream_content_type_from_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            raise Exception("unexpected mimetype: text/event-stream")

        async def text(self) -> str:
            return """data: {"choices":[{"delta":{"role":"assistant","content":"```"},"finish_reason":null}]}

data: {"choices":[{"delta":{"content":"json\\n["},"finish_reason":null}]}

data: {"choices":[{"delta":{"content":"{\\"index\\":0,\\"translated\\":\\""},"finish_reason":null}]}

data: {"choices":[{"delta":{"content":"Xin chào\\"}]\\n```"},"finish_reason":null}]}

data: {"choices":[{"delta":{},"finish_reason":"stop"}]}

data: [DONE]
"""

        async def read(self) -> bytes:
            text = await self.text()
            return text.encode()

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
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[
            {
                "provider": "proxyapi",
                "base_url": "http://localhost:20128/v1",
                "api_key": "secret",
                "model": "gh/oswe-vscode-prime",
            }
        ]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert result.segments[0].translated == "Xin chào"


@pytest.mark.asyncio
async def test_translate_worker_fails_stage_when_translation_service_reports_failure() -> None:
    class _FailingService:
        async def translate_batch(self, batch, on_partial_success=None):
            return type("Result", (), {"segments": [], "success": False, "error": "translation_failed"})()
    class _Adapter:
        async def get_translator(self):
            return _FailingService()

        def to_translation_batch(self, segments, history, context):
            return object()

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._adapter = _Adapter()
    worker._blackboard = type("Blackboard", (), {"get_job_fields": AsyncMock(return_value={})})()

    with pytest.raises(RuntimeError, match="translation_failed"):
        await worker.execute_stage(
            type(
                "Input",
                (),
                {"job_id": "job-1", "chunk_index": 0, "segments": [{"text": "你好"}], "history": [], "context": None},
            )()
        )


@pytest.mark.asyncio
async def test_translation_service_chat_payload_sets_max_tokens_and_system_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chat payload must request enough tokens and split rules into a system role.

    Regression: copilot tier responses got truncated mid-JSON because no
    ``max_tokens`` was sent (server default was too small for a batch).
    Splitting the persona/output rules into a ``system`` message also keeps
    the model from drifting away from the JSON contract on long batches.
    """
    captured: dict = {}

    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"choices": [{"message": {"content": '[{"index": 0, "translated": "xin chào"}]'}}]}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "copilot", "base_url": "http://localhost:8002/v1", "model": "copilot"}]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    payload = captured["json"]
    # max_tokens must be present and large enough for a typical batch.
    assert isinstance(payload.get("max_tokens"), int)
    assert payload["max_tokens"] >= 2048
    # Persona/format rules belong on the system role; user message carries inputs.
    roles = [m["role"] for m in payload["messages"]]
    assert roles[0] == "system"
    assert "user" in roles[1:]
    system_text = payload["messages"][0]["content"]
    user_text = next(m["content"] for m in payload["messages"] if m["role"] == "user")
    assert "JSON" in system_text  # output contract stated up front
    assert "INPUT" in user_text or '"index"' in user_text  # actual segments live in user msg


@pytest.mark.asyncio
async def test_translation_service_title_mode_against_a_real_provider_returns_clean_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Title mode must round-trip through a JSON-only provider response.

    Regression: the title prompt forbade quotation marks, which conflicted
    with the JSON envelope and made strict providers (e.g. local copilot)
    refuse to wrap the answer — translate_title silently fell back to the
    original title. The fix is to keep the JSON wrapper as the only contract
    and forbid quotes only inside the title value.
    """
    captured: dict = {}

    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"choices": [{"message": {"content": '[{"index": 0, "translated": "Diệp Phàm Truyền Kỳ"}]'}}]}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "copilot", "base_url": "http://localhost:8002/v1", "model": "copilot"}]
    )

    result = await service.translate_batch(
        TranslationBatch(
            segments=[TranslationSegment(index=0, text="叶凡传奇", start=0.0, end=0.0)],
            title_mode=True,
        )
    )

    assert result.success is True
    assert result.segments[0].translated == "Diệp Phàm Truyền Kỳ"
    system_text = captured["json"]["messages"][0]["content"]
    # System message must request JSON; "no quotes" rule must NOT contradict the JSON envelope.
    assert "JSON" in system_text
    assert "Chỉ trả về tiêu đề đã dịch" not in system_text
    assert "trường translated" in system_text


@pytest.mark.asyncio
async def test_translate_title_returns_translated_value_from_json_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """``translate_title`` must surface the translated string, not the JSON envelope."""
    async def fake_get_shared_translate_tiers():
        return [{"provider": "copilot", "base_url": "http://localhost:8002/v1", "model": "copilot"}]

    monkeypatch.setattr("sever.adapters.get_shared_translate_tiers", fake_get_shared_translate_tiers)

    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"choices": [{"message": {"content": '[{"index": 0, "translated": "Đại Kết Cục Bùng Nổ"}]'}}]}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))

    assert await translate_title("【燃爆都市】大结局完整版") == "Đại Kết Cục Bùng Nổ"


def test_translation_service_rejects_truncated_single_translation_recovery() -> None:
    service = TranslationService(tier_configs=[])

    assert service._recover_complete_translation('[{"index":0,"translated":"Bùng Nổ Đô Th') is None


def test_translation_service_recovers_fully_quoted_single_translation_value() -> None:
    service = TranslationService(tier_configs=[])

    assert (
        service._recover_complete_translation('[{"index":0,"translated":"Đại Kết Cục Bùng Nổ"}')
        == "Đại Kết Cục Bùng Nổ"
    )


@pytest.mark.asyncio
async def test_translation_service_ollama_payload_sets_num_predict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ollama tier must cap output via ``num_predict`` for the same reason."""
    captured: dict = {}

    class FakeResponse:
        status = 200

        async def json(self) -> dict:
            return {"response": '[{"index": 0, "translated": "xin chào"}]'}

        async def read(self) -> bytes:
            return json.dumps(await self.json()).encode()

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
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "ollama", "base_url": "http://localhost:11434", "model": "qwen2.5"}]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    options = captured["json"].get("options") or {}
    assert isinstance(options.get("num_predict"), int)
    assert options["num_predict"] >= 2048


def test_translation_parser_extracts_json_from_copilot_prefix() -> None:
    service = TranslationService(tier_configs=[])
    original = [TranslationSegment(index=0, text="你好"), TranslationSegment(index=1, text="吃饭")]

    parsed = service._parse_json(
        'Generating response [{"index":0,"translated":"Xin chào"},{"index":1,"translated":"Ăn cơm"}] done',
        original,
        "copilot",
    )

    assert parsed is not None
    assert [item.translated for item in parsed] == ["Xin chào", "Ăn cơm"]

@pytest.mark.asyncio
async def test_translate_worker_handle_controlled_error_does_not_silently_keep_chinese() -> None:
    """When all translation tiers fail, the chunk must fail loudly.

    Regression: the worker used to fall back to ``translated = source text``
    after 5 retries, which left Chinese characters in the chunk's
    ``translated_segments`` and skipped writing per-segment hashes. The
    overlay_chunk worker then waited forever for TTS audio paths that no
    one would ever produce, stranding the job. The worker must instead
    re-raise so recovery can roll the chunk back to translate and retry.
    """
    from sever.workers.translate_worker import TranslateWorker

    persisted: dict = {}

    class _Blackboard:
        async def get_chunk_fields(self, job_id, chunk_index):
            return {
                "retry_count": "5",
                "segments": json.dumps(
                    [{"text": "你好", "start": 0.0, "end": 1.0}],
                    ensure_ascii=False,
                ),
            }

        async def set_chunk_fields(self, job_id, chunk_index, fields):
            persisted.setdefault("chunk_fields", []).append(fields)

        async def set_segment_fields(self, job_id, chunk_index, segment_index, fields):
            persisted.setdefault("segment_fields", []).append(fields)

    base_called: dict = {"hit": False}

    async def _fake_super(self, item, error):  # pragma: no cover - smoke wrapper
        base_called["hit"] = True

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._blackboard = _Blackboard()
    worker._heartbeat = AsyncMock()
    worker._inflight = type(
        "Inflight",
        (),
        {"release": AsyncMock(return_value=None)},
    )()
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker.queue_name = "queue:translate"

    item = {
        "job_id": "job-1",
        "chunk_index": 0,
        "item_id": "job:job-1:chunk:0",
    }

    import sever.workers.translate_worker as tw_mod
    from sever.core.stage_worker_base import StageWorkerBase

    original = StageWorkerBase.handle_controlled_error
    StageWorkerBase.handle_controlled_error = _fake_super  # type: ignore[assignment]
    try:
        await worker.handle_controlled_error(item, RuntimeError("translation_failed"))
    finally:
        StageWorkerBase.handle_controlled_error = original  # type: ignore[assignment]

    # No fallback persistence: per-segment / chunk-level state must NOT have been
    # filled with Chinese source text masquerading as a translation.
    assert "segment_fields" not in persisted
    chunk_writes = persisted.get("chunk_fields", [])
    for fields in chunk_writes:
        translated_blob = fields.get("translated_segments", "")
        assert "你好" not in translated_blob, "must not silently store Chinese as translation"

    # Base error path was invoked so recovery can pick the chunk up.
    assert base_called["hit"] is True
