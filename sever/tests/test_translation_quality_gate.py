import asyncio
import json
from unittest.mock import AsyncMock

import aiohttp
import pytest

from sever.services.translation_service import (
    AUTH_COOLDOWN_SECONDS,
    QUOTA_COOLDOWN_SECONDS,
    UPSTREAM_COOLDOWN_SECONDS,
    TranslatedSegment,
    TranslationBatch,
    TranslationSegment,
    TranslationService,
    TranslationValidator,
)

@pytest.mark.parametrize("value", [None, True, 12, [], {}])
def test_schema_rejects_nonstring(value):
    assert TranslationService([])._parse_tier_response(json.dumps([{"index": 1, "translated": value}]), [TranslationSegment(1, "你好")], "test") is None

@pytest.mark.parametrize("index", [True, "1", 1.0])
def test_schema_rejects_noninteger_id(index):
    assert TranslationService([])._parse_tier_response(json.dumps([{"index": index, "translated": "Xin chào"}]), [TranslationSegment(1, "你好")], "test") is None

def test_duplicate_id_rejected():
    assert TranslationService([])._parse_tier_response('[{"index":1,"translated":"Xin chào"},{"index":1,"translated":"Chào"}]', [TranslationSegment(1,"你好")], "test") is None

def test_kanji_only_japanese_valid():
    assert TranslationValidator().is_valid("学校", "学校", "ja")

def test_obvious_negation_flag_and_joined_context():
    v = TranslationValidator()
    assert v.source_quality_flags("我没有去", "Tôi đã đi") == ["needs_review:missing_explicit_negation"]
    assert v.source_quality_flags("我没有 去", "Tôi chưa đi") == []
    assert v.source_quality_flags("不知道", "Ai biết được") == []

def test_numbers_unknown_language_and_repetition_controls():
    v = TranslationValidator()
    assert v.source_quality_flags("我有12只猫", "Tôi có 21 con mèo") == ["needs_review:numeric_contradiction"]
    assert v.source_quality_flags("hello 12", "hello 21", "en") == []
    assert v.source_quality_flags("哈哈", "ha ha") == []
    assert v.source_quality_flags("王王", "Vương Vương") == []
    assert v.source_quality_flags("今天我们一起去公园散步聊天", "ha " * 20) == ["needs_review:degenerate_repetition"]


def test_prefix_salvage_never_parses_objects_inside_broken_string():
    service = TranslationService([])
    assert service._parse_tier_response('[{"index":0,"translated":"broken { \"index\":1,\"translated\":\"hello\"}', [TranslationSegment(1,"hello")], "test") is None


def test_prefix_salvage_rejects_duplicate_and_nonstring_ids():
    service = TranslationService([])
    for content in ('[{"index":0,"translated":"Hello"},{"index":0,"translated":"Again"},', '[{"index":0,"translated":true},'):
        assert service._parse_tier_response(content, [TranslationSegment(0,"hello")], "test", "en") is None


@pytest.mark.asyncio
async def test_worker_wires_confirmed_glossary_and_adjacent_source_context():
    from unittest.mock import AsyncMock
    from sever.adapters_translate import TranslateAdapter
    from sever.workers.translate_worker import TranslateWorker, TranslateInput
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._workflow_mode = AsyncMock(return_value="full")
    worker._blackboard = type("BB", (), {
        "get_job_fields": AsyncMock(return_value={"translation_glossary:vi": '{"Alice":"An"}'}),
        "get_chunk_fields": AsyncMock(return_value={}),
    })()
    adapter = TranslateAdapter()
    class Capture:
        tiers = []
        async def translate_batch(self, batch, **kwargs):
            assert batch.glossary == {"Alice":"An"}
            assert [(s.index,s.text) for s in batch.neighbor_context] == [(0,"Alice"),(1,"next")]
            raise RuntimeError("captured")
    adapter.get_translator = AsyncMock(return_value=Capture())
    worker._adapter = adapter
    with pytest.raises(RuntimeError, match="captured"):
        await worker.execute_stage(TranslateInput("job", [{"chunk_index":0,"segments":[{"text":"Alice"}]},{"chunk_index":1,"segments":[{"text":"next"}]}], None))


@pytest.fixture
def scripted_http(monkeypatch):
    """Run the real request/parser path against ordered in-memory replies."""
    replies = []
    requests = []

    class Response:
        def __init__(self, status, body):
            self.status = status
            self.body = body

        async def text(self):
            if isinstance(self.body, Exception):
                raise self.body
            return self.body if isinstance(self.body, str) else json.dumps(self.body, ensure_ascii=False)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, url, json, headers):
            requests.append(json)
            assert replies, "unexpected provider request"
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return Response(*reply)

    monkeypatch.setattr("sever.services.translation_service.aiohttp.ClientSession", Session)
    return replies, requests


def _tiers(*names, batch_size=100):
    return [
        {"provider": name, "model": name, "base_url": "https://translation.invalid/v1", "batch_size": batch_size}
        for name in names
    ]


def _requested_ids(request):
    content = request["messages"][1]["content"]
    return [row["index"] for row in json.loads(content.split("SEGMENTS TO TRANSLATE:\n", 1)[1])]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,kind,cooldown", [
    (502, "Bad Gateway", "transient", UPSTREAM_COOLDOWN_SECONDS),
    (503, "Service Unavailable", "transient", UPSTREAM_COOLDOWN_SECONDS),
    (429, {"error": "Too many requests"}, "quota", QUOTA_COOLDOWN_SECONDS),
    (401, {"error": "Unauthorized"}, "authentication", AUTH_COOLDOWN_SECONDS),
    (403, {"error": "Forbidden"}, "authentication", AUTH_COOLDOWN_SECONDS),
    (400, {"error": "Unsupported request"}, "configuration", AUTH_COOLDOWN_SECONDS),
    (404, {"error": "Model not found"}, "configuration", AUTH_COOLDOWN_SECONDS),
    (200, {"error": {"code": 503, "message": "upstream unavailable"}}, "transient", UPSTREAM_COOLDOWN_SECONDS),
    (200, {"error": {"code": 429, "message": "exhausted"}}, "quota", QUOTA_COOLDOWN_SECONDS),
    (503, {"error": "upstream [429]"}, "quota", QUOTA_COOLDOWN_SECONDS),
    (502, {"error": {"status_code": 401}}, "authentication", AUTH_COOLDOWN_SECONDS),
    (200, {"error": {"type": "model_not_found"}}, "configuration", AUTH_COOLDOWN_SECONDS),
    (503, {"error": "gateway failed while checking credit limit"}, "transient", UPSTREAM_COOLDOWN_SECONDS),
])
async def test_provider_failures_are_classified_without_content_retry(scripted_http, status, body, kind, cooldown):
    replies, requests = scripted_http
    replies.append((status, body))
    service = TranslationService(_tiers("primary"))
    service._start_tier_cooldown = AsyncMock(wraps=service._start_tier_cooldown)

    result = await service.translate_batch(TranslationBatch([TranslationSegment(0, "你好")]))

    assert not result.success
    assert result.failure_kind == f"provider_{kind}"
    assert result.segments == []
    assert result.quality_flags == []
    assert len(requests) == 1
    service._start_tier_cooldown.assert_awaited_once_with("primary", cooldown)
    assert await service._is_tier_cooling("primary")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 503])
async def test_outages_skip_directly_through_fallback_and_stay_cooled_for_next_batch(scripted_http, status):
    replies, requests = scripted_http
    valid = [{"index": 0, "translated": "Xin chào"}]
    replies.extend([(status, "upstream unavailable"), (status, "upstream unavailable"), (200, valid), (200, valid)])
    service = TranslationService(_tiers("primary", "secondary", "last"))
    batch = TranslationBatch([TranslationSegment(0, "你好")])

    first = await service.translate_batch(batch)
    second = await service.translate_batch(batch)

    assert first.success and second.success
    assert [request["model"] for request in requests] == ["primary", "secondary", "last", "last"]
    assert first.segments[0].tier_used == "last"
    assert first.failure_kind is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error,kind", [
    (aiohttp.ClientConnectionError("connection reset"), "transient"),
    (asyncio.TimeoutError(), "transient"),
    (aiohttp.InvalidURL("invalid endpoint"), "configuration"),
])
async def test_transport_failure_skips_content_repair(scripted_http, error, kind):
    replies, requests = scripted_http
    replies.append(error)
    service = TranslationService(_tiers("primary"))

    result = await service.translate_batch(TranslationBatch([TranslationSegment(0, "你好")]))

    assert not result.success
    assert result.failure_kind == f"provider_{kind}"
    assert len(requests) == 1
    assert await service._is_tier_cooling("primary")


@pytest.mark.asyncio
@pytest.mark.parametrize("source,translated,language,valid", [
    ("你好", "这是中文", "vi", "Xin chào"),
    ("the", "", "km", "នោះ"),
    ("the", "the", "km", "នោះ"),
    ("the", None, "km", "នោះ"),
])
async def test_invalid_content_has_one_repair_no_provider_cooldown_and_no_passthrough(
    scripted_http, source, translated, language, valid,
):
    replies, requests = scripted_http
    invalid = [{"index": 0, "translated": translated}]
    replies.extend([(200, invalid), (200, invalid), (200, [{"index": 0, "translated": valid}])])
    service = TranslationService(_tiers("primary"))
    batch = TranslationBatch([TranslationSegment(0, source)], target_language=language)
    partial = AsyncMock()

    result = await service.translate_batch(batch, on_partial_success=partial)

    assert not result.success
    assert result.failure_kind == "invalid_content"
    assert result.segments == []
    partial.assert_not_awaited()
    assert len(requests) == 2
    assert "REPAIR REQUIRED" not in requests[0]["messages"][1]["content"]
    assert "REPAIR REQUIRED" in requests[1]["messages"][1]["content"]
    assert not await service._is_tier_cooling("primary")
    assert all(request["response_format"] == {"type": "json_object"} for request in requests)

    recovered = await service.translate_batch(batch)
    assert recovered.success
    assert recovered.segments[0].translated == valid
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_successful_repair_continues_later_subbatches_on_same_tier(scripted_http):
    replies, requests = scripted_http
    replies.extend([
        (200, [{"index": 0, "translated": "你好"}]),
        (200, [{"index": 0, "translated": "Xin chào"}]),
        (200, [{"index": 1, "translated": "Thế giới"}]),
    ])
    service = TranslationService(_tiers("primary", "fallback", batch_size=1))
    partial = AsyncMock()

    result = await service.translate_batch(
        TranslationBatch([TranslationSegment(0, "你好"), TranslationSegment(1, "世界")]),
        on_partial_success=partial,
    )

    assert result.success
    assert [_requested_ids(request) for request in requests] == [[0], [0], [1]]
    assert [request["model"] for request in requests] == ["primary"] * 3
    assert [[row.index for row in call.args[0]] for call in partial.await_args_list] == [[0], [1]]


@pytest.mark.asyncio
async def test_partial_success_ids_are_excluded_from_repair_and_fallback(scripted_http):
    replies, requests = scripted_http
    replies.extend([
        (200, [{"index": 0, "translated": "Xin chào"}, {"index": 1, "translated": "世界"}]),
        (200, [{"index": 1, "translated": "世界"}]),
        (200, [{"index": 1, "translated": "Thế giới"}]),
    ])
    service = TranslationService(_tiers("primary", "fallback"))
    partial = AsyncMock()

    result = await service.translate_batch(
        TranslationBatch([TranslationSegment(0, "你好"), TranslationSegment(1, "世界")]),
        on_partial_success=partial,
    )

    assert result.success
    assert [_requested_ids(request) for request in requests] == [[0, 1], [1], [1]]
    assert [request["model"] for request in requests] == ["primary", "primary", "fallback"]
    assert [row.tier_used for row in result.segments] == ["primary", "fallback"]
    assert [[row.index for row in call.args[0]] for call in partial.await_args_list] == [[0], [1]]
    assert not await service._is_tier_cooling("primary")


@pytest.mark.asyncio
async def test_repaired_quality_flags_do_not_contaminate_unresolved_ids(scripted_http):
    replies, requests = scripted_http
    replies.extend([
        (200, [{"index": 0, "translated": "Tôi đã đi"}]),
        (200, [{"index": 0, "translated": "Tôi chưa đi"}]),
        (200, [{"index": 1, "translated": "你好"}]),
        (200, [{"index": 1, "translated": "你好"}]),
    ])
    service = TranslationService(_tiers("primary", batch_size=1))

    result = await service.translate_batch(
        TranslationBatch([TranslationSegment(0, "我没有去"), TranslationSegment(1, "你好")]),
    )

    assert not result.success
    assert result.failure_kind == "invalid_content"
    assert result.quality_flags == []
    assert "needs_review:missing_explicit_negation" in requests[1]["messages"][1]["content"]


@pytest.mark.asyncio
async def test_outage_with_exhausted_semantic_flags_remains_provider_failure(scripted_http):
    replies, requests = scripted_http
    wrong = [{"index": 0, "translated": "Tôi đã đi"}]
    replies.extend([(200, wrong), (200, wrong), (503, "upstream unavailable")])
    service = TranslationService(_tiers("primary", "fallback"))

    result = await service.translate_batch(TranslationBatch([TranslationSegment(0, "我没有去")]))

    assert not result.success
    assert result.failure_kind == "provider_transient"
    assert result.quality_flags == ["needs_review:missing_explicit_negation"]
    assert [request["model"] for request in requests] == ["primary", "primary", "fallback"]


@pytest.mark.asyncio
async def test_outer_deadline_cancels_provider_and_falls_back_once():
    cancelled = asyncio.Event()

    class DeadlineService(TranslationService):
        async def _call_tier(self, tier, segments, *args, **kwargs):
            if tier["provider"] == "primary":
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return [TranslatedSegment(row.index, row.text, "Xin chào", tier_used="fallback") for row in segments]

    tiers = _tiers("primary", "fallback")
    tiers[0]["timeout"] = 0.01
    service = DeadlineService(tiers)
    service._call_tier = AsyncMock(wraps=service._call_tier)

    result = await service.translate_batch(TranslationBatch([TranslationSegment(0, "你好")]))

    assert result.success
    assert cancelled.is_set()
    assert service._call_tier.await_count == 2
    assert await service._is_tier_cooling("primary")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    RuntimeError("storage unavailable"),
    ValueError("storage unavailable"),
    TypeError("storage unavailable"),
    asyncio.TimeoutError("storage unavailable"),
])
async def test_partial_storage_failure_is_not_retried_as_provider_content(scripted_http, error):
    replies, requests = scripted_http
    replies.append((200, [{"index": 0, "translated": "Xin chào"}]))
    service = TranslationService(_tiers("primary", "fallback"))

    with pytest.raises(type(error), match="storage unavailable"):
        await service.translate_batch(
            TranslationBatch([TranslationSegment(0, "你好")]),
            on_partial_success=AsyncMock(side_effect=error),
        )

    assert len(requests) == 1
    assert not await service._is_tier_cooling("primary")


@pytest.mark.asyncio
async def test_worker_reuses_provider_cooldown_across_chunks_and_languages(scripted_http):
    from sever.adapters_translate import TranslateAdapter
    from sever.core.blackboard import BlackboardClient
    from sever.tests.test_blackboard import _FakeRedis
    from sever.workers.translate_worker import TranslateInput, TranslateWorker

    replies, requests = scripted_http
    replies.append((502, "Bad Gateway"))
    for translated in ("Xin chào", "Thế giới", "ជំរាបសួរ", "ពិភពលោក"):
        replies.append((200, [{"index": 0, "translated": translated}]))
    service = TranslationService(_tiers("primary", "fallback"))
    redis = _FakeRedis()
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._heartbeat = AsyncMock()
    worker.queue_name = "queue:translate"
    worker._blackboard = BlackboardClient(redis)
    worker._workflow_mode = AsyncMock(return_value="tts_dubbed")
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)
    for ci in (0, 1):
        for language in ("vi", "km"):
            await worker._blackboard.set_chunk_fields("multilingual", ci, {
                f"translation_failure_kind:{language}": "provider_transient",
                f"translation_quality_flags:{language}": '["needs_review:old"]',
                f"translation_needs_review:{language}": "true",
            })

    result = await worker.execute_stage(TranslateInput(
        "multilingual", [
            {"chunk_index": 0, "segments": [{"text": "你好"}]},
            {"chunk_index": 1, "segments": [{"text": "世界"}]},
        ], None, target_languages=["vi", "km"],
    ))

    assert len(result.chunks) == 4
    worker._adapter.get_translator.assert_awaited_once()
    assert [request["model"] for request in requests] == ["primary"] + ["fallback"] * 4
    for ci in (0, 1):
        fields = await worker._blackboard.get_segment_fields("multilingual", ci, 0)
        assert TranslationValidator().is_valid("你好", fields["translated"], "vi")
        assert TranslationValidator().is_valid("你好", fields["translated_km"], "km")
        assert fields["tts_state"] == fields["tts_state:km"] == "pending"
        chunk = await worker._blackboard.get_chunk_fields("multilingual", ci)
        for language in ("vi", "km"):
            assert chunk[f"translation_failure_kind:{language}"] == ""
            assert chunk[f"translation_quality_flags:{language}"] == "[]"
            assert chunk[f"translation_needs_review:{language}"] == "false"
    queued = [json.loads(item) for item in await redis.lrange("queue:tts", 0, -1)]
    assert {item["item_id"] for item in queued} == {
        f"multilingual:chunk:{ci}:segment:0:{language}"
        for ci in (0, 1) for language in ("vi", "km")
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("healthy_fallback", [False, True], ids=["exhausted", "fallback"])
@pytest.mark.parametrize("body", [
    pytest.param({"choices": None}, id="null-choices"),
    pytest.param({"choices": {}}, id="object-choices"),
    pytest.param({"choices": [None]}, id="null-choice"),
    pytest.param({"choices": [{"message": []}]}, id="list-message"),
    pytest.param({"choices": [{"message": None}]}, id="null-message"),
    pytest.param({"choices": [{"message": {"content": 12}}]}, id="numeric-content"),
    pytest.param({"choices": [{"message": {"content": True}}]}, id="boolean-content"),
    pytest.param({"choices": [{"message": {"content": [{"index": 0, "translated": "Xin chào"}]}}]}, id="list-content"),
    pytest.param({"choices": [{"message": {"content": {"translations": [{"index": 0, "translated": "Xin chào"}]}}}]}, id="object-content"),
    pytest.param({"error": 503}, id="numeric-error"),
    pytest.param({"error": True}, id="boolean-error"),
    pytest.param({"error": ["upstream failed"]}, id="list-error"),
    pytest.param(12, id="numeric-body"),
    pytest.param('data: {"choices":null}\n\ndata: [DONE]', id="sse-null-choices"),
    pytest.param('data: {"choices":{}}', id="sse-object-choices"),
    pytest.param('data: {"choices":[12]}', id="sse-numeric-choice"),
    pytest.param('data: {"choices":[{"delta":[]}]}', id="sse-list-delta"),
    pytest.param('data: {"choices":[{"delta":{"content":12}}]}', id="sse-numeric-content"),
    pytest.param('data: {"choices":[{"delta":{"content":["text"]}}]}', id="sse-list-content"),
    pytest.param('data: {"choices":[{"message":{"content":12}}]}', id="sse-numeric-message-content"),
    pytest.param('data: null', id="sse-null-frame"),
    pytest.param('data: []', id="sse-list-frame"),
    pytest.param('data: {"choices":', id="sse-broken-json"),
    pytest.param('data: {"error":503}', id="sse-numeric-error"),
    pytest.param('{"choices":[{"message":{"content":12}}]}\ndata: [DONE]', id="mixed-numeric-content"),
    pytest.param(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid response"), id="response-decoding-error"),
])
async def test_malformed_http_success_is_bounded_and_falls_back(scripted_http, body, healthy_fallback):
    replies, requests = scripted_http
    replies.extend([(200, body), (200, body)])
    if healthy_fallback:
        replies.append((200, {"choices": [{"message": {"content": '[{"index":0,"translated":"Xin chào"}]'}}]}))
    service = TranslationService(_tiers("primary", "fallback") if healthy_fallback else _tiers("primary"))
    callback = AsyncMock()

    result = await service.translate_batch(
        TranslationBatch([TranslationSegment(0, "你好")]), on_partial_success=callback,
    )

    assert result.success is healthy_fallback
    assert result.quality_flags == []
    assert not await service._is_tier_cooling("primary")
    assert [request["model"] for request in requests] == ["primary", "primary"] + (["fallback"] if healthy_fallback else [])
    assert "REPAIR REQUIRED" not in requests[0]["messages"][1]["content"]
    assert "REPAIR REQUIRED" in requests[1]["messages"][1]["content"]
    assert not replies
    if healthy_fallback:
        assert result.failure_kind is None
        assert [(row.index, row.translated, row.tier_used) for row in result.segments] == [(0, "Xin chào", "fallback")]
        callback.assert_awaited_once_with(result.segments)
    else:
        assert result.failure_kind == "invalid_content"
        assert result.segments == []
        callback.assert_not_awaited()


@pytest.mark.parametrize("content", [None, 12, True, [], {}])
def test_parser_rejects_nonstring_content_without_logging_failure(content):
    assert TranslationService([])._parse_tier_response(content, [TranslationSegment(0, "你好")], "primary") is None


@pytest.mark.asyncio
async def test_malformed_sse_frame_invalidates_preceding_valid_content(scripted_http):
    replies, requests = scripted_http
    valid_frame = 'data: {"choices":[{"delta":{"content":"[{\\"index\\":0,\\"translated\\":\\"Xin chào\\"}]"}}]}'
    malformed = valid_frame + '\n\ndata: {"choices":null}\n\ndata: [DONE]'
    replies.extend([(200, malformed), (200, malformed), (200, [{"index": 0, "translated": "Xin chào"}])])
    callback = AsyncMock()

    result = await TranslationService(_tiers("primary", "fallback")).translate_batch(
        TranslationBatch([TranslationSegment(0, "你好")]), on_partial_success=callback,
    )

    assert result.success
    assert [request["model"] for request in requests] == ["primary", "primary", "fallback"]
    assert result.segments[0].tier_used == "fallback"
    callback.assert_awaited_once_with(result.segments)
