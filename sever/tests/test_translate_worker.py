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
@pytest.mark.parametrize("retry_count", [1, 3])
async def test_provider_cooldown_defers_job_without_spending_retry_budget(monkeypatch, retry_count):
    from sever.adapters_translate import TranslateAdapter
    from sever.recovery.classifier import ClassifierDecisionType, classify
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.recovery_executor import execute_decision
    from sever.recovery.snapshot import RecoverySnapshotBuilder
    from sever.startup.resume import _resume_job

    monkeypatch.setenv("SEVER_STAGE_RETRY_BUDGETS", '{"translate": 3}')
    redis = _FakeRedis()
    worker = _worker(redis)
    worker.stage = "translate"
    worker._inflight = AsyncMock()
    worker._queue_consumer = AsyncMock()
    worker._metrics = AsyncMock()
    worker._event_emitter = None
    worker._workflow_mode = AsyncMock(return_value="tts_dubbed")
    tiers = [{"tier_key": name} for name in ("primary", "fallback")]
    service = TranslationService(tiers, redis=redis)
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)
    await redis.set("translation:tier:primary:cooldown", "1", ex=120)
    await redis.set("translation:tier:fallback:cooldown", "1", ex=21600)
    await redis.hset(job_key("job-1"), mapping={
        "status": "running", "translate_state": "running", "retry_count": str(retry_count), "num_chunks": "1",
    })
    await redis.hset(chunk_key("job-1", 0), mapping={
        "stt_state": "done", "segments": '[{"text":"你好"}]',
    })
    item = {"job_id": "job-1", "item_id": "job-1:translate", "language": "vi"}
    with pytest.raises(RuntimeError, match="provider_cooldown") as failure:
        await worker.execute_stage(await worker.load_input(item))
    await worker.handle_controlled_error(item, failure.value)

    fields = await worker._blackboard.get_job_fields("job-1")
    assert fields["retry_count"] == str(retry_count)
    worker._queue_consumer.enqueue.assert_not_awaited()
    assert fields["translate_state"] == "retry_scheduled"
    candidate = RecoveryCandidate("job-1", "job-1:translate", "translate", QueueState.NONE,
                                  RuntimeState.FAILED, retry_count, 0, "TranslationProviderWait", None, None)
    snapshot = RecoverySnapshotBuilder(redis, worker._blackboard)
    assert classify((await snapshot.build_for_candidate(candidate)).to_classifier_input()).decision_type == ClassifierDecisionType.SKIP
    assert not await worker._mark_stage_running(item)

    # Advance beyond the first tier, not the six-hour fallback.
    retry_at = float(fields["translation_retry_at"])
    import time
    assert 100 <= retry_at - time.time() <= 125
    monkeypatch.setattr("sever.recovery.snapshot.time.time", lambda: retry_at + 1)
    assert not await _resume_job(redis, "job:job-1", "translate", "job-1", item["item_id"], None, fields=fields)
    assert await redis.llen("queue:translate") == 0
    decision = classify((await snapshot.build_for_candidate(candidate)).to_classifier_input())
    assert decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE
    await execute_decision(redis, worker._blackboard, None, decision, candidate)
    queued = [json.loads(row) for row in await redis.lrange("queue:translate", 0, -1)]
    assert [row["job_id"] for row in queued] == ["job-1"]
    assert await redis.llen("queue:job_init") == 0
    assert (await worker._blackboard.get_job_fields("job-1"))["retry_count"] == str(retry_count)
    assert not await redis.keys("retry:attempt:*")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,delay", [("provider_authentication", 0), ("provider_configuration", 0), ("provider_transient", 60)])
async def test_provider_stops_without_spending_retry_budget_when_review_required(monkeypatch, reason, delay):
    from sever.recovery.classifier import ClassifierDecisionType, classify
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.snapshot import RecoverySnapshotBuilder
    from sever.startup.resume import _resume_job
    from sever.workers.translate_worker import TranslationProviderWait

    monkeypatch.setattr("sever.workers.translate_worker.time.time", lambda: 90000)
    redis = _FakeRedis()
    worker = _worker(redis)
    worker.stage = "translate"
    worker._inflight = AsyncMock()
    bb = worker._blackboard
    await bb.set_job_fields("job-1", {"status": "running", "translate_state": "running", "retry_count": "3",
                                     "translation_wait_started_at": "1000" if delay else ""})
    item = {"job_id": "job-1", "item_id": "job-1:translate", "language": "vi"}
    await worker.handle_controlled_error(item, TranslationProviderWait(reason, delay))
    state = await bb.get_job_fields("job-1")
    assert state["error_code"] == "TranslationProviderReview"
    assert state["translate_state"] == "failed"
    assert state["retry_count"] == "3"
    assert not state["translation_retry_at"]
    candidate = RecoveryCandidate("job-1", "job-1:translate", "translate", QueueState.NONE,
                                  RuntimeState.FAILED, 3, 0, None, None, None)
    snapshot = await RecoverySnapshotBuilder(redis, bb).build_for_candidate(candidate)
    assert classify(snapshot.to_classifier_input()).decision_type == ClassifierDecisionType.SKIP
    assert not await _resume_job(redis, "job:job-1", "translate", "job-1", item["item_id"], None)
    assert not await redis.llen("queue:translate")


@pytest.mark.asyncio
async def test_translate_preconditions_accept_empty_segments_for_speechless_chunks() -> None:
    """Empty segments are valid — speechless chunks produce no STT output."""
    worker = TranslateWorker.__new__(TranslateWorker)

    await worker.validate_preconditions(
        TranslateInput(
            job_id="job-1",
            chunks=[{"chunk_index": 0, "segments": []}],
            context="",
        )
    )


@pytest.mark.asyncio
async def test_translate_persist_done_creates_chunk_records() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    output = TranslateOutput(
        job_id="job-1",
        chunks=[
            {
                "chunk_index": 0,
                "segments": [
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
            },
        ],
    )

    await worker.persist_done(output)

    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert json.loads(chunk[b"translated_segments"].decode()) == output.chunks[0]["segments"]
    assert chunk[b"translated_segments_count"] == b"2"
    assert chunk[b"translate_state"] == StageState.DONE.value.encode()


@pytest.mark.asyncio
async def test_translate_worker_emits_each_tts_language_without_overwriting_vi_state() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="tts_dubbed")
    segment = TranslatedSegment(index=0, text="你好", translated="xin chào", start=0.0, end=1.0)

    await worker._persist_segments("job-1", 0, [segment], language="th")

    fields = await worker._blackboard.get_segment_fields("job-1", 0, 0)
    assert fields["tts_state:th"] == StageState.PENDING.value
    assert "tts_state" not in fields

    await worker._persist_segments("job-1", 0, [segment], language="vi")

    fields = await worker._blackboard.get_segment_fields("job-1", 0, 0)
    assert fields["tts_state:th"] == StageState.PENDING.value
    assert fields["tts_state"] == StageState.PENDING.value
    assert await redis.llen("queue:tts") == 2
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:tts", 0, -1)]
    assert {item["language"] for item in queued} == {"th", "vi"}
    assert {item["item_id"] for item in queued} == {
        "job-1:chunk:0:segment:0:th",
        "job-1:chunk:0:segment:0:vi",
    }


@pytest.mark.asyncio
async def test_translate_worker_emits_overlay_chunk_only_for_subtitle_only(monkeypatch) -> None:
    import sever.config.runtime_settings as settings

    async def fake_get_render_config(profile_id: str):
        return {"workflow": {"mode": "subtitle_only"}}

    monkeypatch.setattr(settings, "get_render_config", fake_get_render_config)
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._blackboard = type("Blackboard", (), {"get_job_fields": AsyncMock(return_value={"render_profile_id": "0", "workflow_mode": "subtitle_only"})})()
    output = TranslateOutput(
        job_id="job-1",
        chunks=[
            {
                "chunk_index": 0,
                "segments": [
                    {"text": "hello", "translated": "xin chào", "start": 0.0, "end": 1.0},
                    {"text": "world", "translated": "thế giới", "start": 1.0, "end": 2.0},
                ],
                "language": "vi",
            },
        ],
        languages=["vi"],
    )

    await worker.emit_next(output)

    worker._queue_consumer.enqueue.assert_any_await(
        "queue:overlay_chunk",
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0:vi", "language": "vi"},
    )
    assert worker._queue_consumer.enqueue.await_count == 1


@pytest.mark.asyncio
async def test_translate_worker_skips_overlay_chunk_emit_for_tts_dubbed(monkeypatch) -> None:
    """In tts_dubbed mode, tts_worker enqueues overlay_chunk when all segments finish;
    translate_worker must NOT pre-emit overlay_chunk or overlay_chunk will run before
    TTS audio exists, producing silent/duplicate renders."""
    import sever.config.runtime_settings as settings

    async def fake_get_render_config(profile_id: str):
        return {"workflow": {"mode": "tts_dubbed"}}

    monkeypatch.setattr(settings, "get_render_config", fake_get_render_config)
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._blackboard = type("Blackboard", (), {"get_job_fields": AsyncMock(return_value={"render_profile_id": "0"})})()
    output = TranslateOutput(
        job_id="job-1",
        chunks=[
            {
                "chunk_index": 0,
                "segments": [
                    {"text": "hello", "translated": "xin chào", "start": 0.0, "end": 1.0},
                ],
                "language": "vi",
            },
        ],
        languages=["vi"],
    )

    await worker.emit_next(output)
    assert worker._queue_consumer.enqueue.await_count == 0


@pytest.mark.asyncio
async def test_legacy_subtitle_only_persists_without_tts_and_emits_overlay(monkeypatch):
    from types import SimpleNamespace
    import sever.config.runtime_settings as settings

    async def subtitle_only_config(profile_id: str):
        return {"workflow": {"mode": "subtitle_only"}}

    monkeypatch.setattr(settings, "get_render_config", subtitle_only_config)
    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(job_key("legacy"), mapping={"status": "running", "render_profile_id": "0"})
    worker._queue_consumer = SimpleNamespace(enqueue=AsyncMock())
    segment = TranslatedSegment(index=0, text="source", translated="translated", start=0.0, end=1.0)

    await worker._persist_segments("legacy", 0, [segment])

    fields = await worker._blackboard.get_segment_fields("legacy", 0, 0)
    assert fields["translated"] == "translated"
    assert "tts_state" not in fields
    assert await redis.llen("queue:tts") == 0

    await worker.emit_next(TranslateOutput(
        job_id="legacy",
        chunks=[{"chunk_index": 0, "segments": [{"translated": "translated"}], "language": "vi"}],
    ))

    worker._queue_consumer.enqueue.assert_awaited_once_with("queue:overlay_chunk", {
        "job_id": "legacy", "chunk_index": 0,
        "item_id": "legacy:chunk:0:vi", "language": "vi",
    })


@pytest.mark.asyncio
async def test_translate_title_returns_original_when_no_tiers(monkeypatch) -> None:
    async def no_tiers():
        return []

    monkeypatch.setattr("sever.adapters.get_shared_translate_tiers", no_tiers)

    assert await translate_title("原始标题") == "原始标题"


def test_translation_service_records_web_provider_key_from_shared_tier_config() -> None:
    service = TranslationService(tier_configs=[])
    result = service._parse_tier_response(
        '[{"index": 0, "translated": "xin chào"}]',
        [TranslationSegment(index=0, text="你好", start=0.0, end=1.0)],
        "my-web-provider",
    )

    assert result is not None
    assert result[0].tier_used == "my-web-provider"


@pytest.fixture(autouse=True)
def _reset_translate_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure isolated translate state per test: no cooldown."""
    async def _noop_cooldown(self, tier_name, duration=60):
        pass
    monkeypatch.setattr(
        "sever.services.translation_service.TranslationService._start_tier_cooldown",
        _noop_cooldown,
    )


def test_translation_service_rejects_mismatched_segment_count() -> None:
    service = TranslationService(tier_configs=[])
    result = service._parse_tier_response(
        '[{"index": 0, "translated": "xin chào"}]',
        [
            TranslationSegment(index=0, text="你好", start=0.0, end=1.0),
            TranslationSegment(index=1, text="世界", start=1.0, end=2.0),
        ],
        "gpt",
    )

    assert result is not None
    assert len(result) == 1


def test_translation_service_rejects_malformed_items() -> None:
    service = TranslationService(tier_configs=[])
    result = service._parse_tier_response(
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

        async def _call_tier(self, tier, segments, history, context, title_mode=False, **kwargs):
            self.calls.append(tier["provider"])
            if tier["provider"] == "gpt":
                return None
            return [TranslatedSegment(index=s.index, text=s.text, translated="xin chào", start=s.start, end=s.end, tier_used=tier["provider"]) for s in segments]

    service = RetryThenFallbackService()
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert result.segments[0].translated.lower() == "xin chào"
    assert service.calls == ["gpt", "gpt", "ollama"]


@pytest.mark.asyncio
async def test_translation_service_reports_failure_when_all_tiers_return_invalid_text() -> None:
    class InvalidTranslationService(TranslationService):
        async def _call_tier(self, tier, segments, history, context, title_mode=False, **kwargs):
            return None

    service = InvalidTranslationService(tier_configs=[{"provider": "gpt"}])
    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is False
    assert result.segments == []


@pytest.mark.asyncio
async def test_translation_service_fails_when_no_tiers() -> None:
    service = TranslationService(tier_configs=[])

    result = await service.translate_batch(
        TranslationBatch(
            segments=[
                TranslationSegment(index=0, text="你好", start=0.0, end=1.0),
                TranslationSegment(index=1, text="世界", start=1.0, end=2.0),
            ]
        )
    )

    assert result.success is False
    assert result.segments == []


@pytest.mark.asyncio
async def test_translation_service_requests_ollama_generate_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "xin chào"}]'

        async def read(self) -> bytes:
            return (await self.text()).encode()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            assert url == "http://localhost:11434/api/generate"
            assert json["model"] == "llama3.2:latest"
            assert json["messages"][0]["role"] == "system"
            assert "Authorization" in headers
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(tier_configs=[{"provider": "ollama", "base_url": "http://localhost:11434/api/generate", "api_key": "sk-test", "model": "llama3.2:latest"}])

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert len(result.segments) == 1
    assert result.segments[0].translated.lower() == "xin chào"
    assert result.segments[0].tier_used == "ollama"


@pytest.mark.asyncio
async def test_translation_service_requests_openai_compatible_chat_completions_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "xin chào"}]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            assert url == "http://localhost:8002/v1/chat/completions"
            assert json["model"] == "copilot"
            assert json["messages"][0]["role"] == "system"
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "custom", "base_url": "http://localhost:8002/v1/chat/completions", "api_key": "sk-test", "model": "copilot"}]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert len(result.segments) == 1
    assert result.segments[0].translated.lower() == "xin chào"
    assert result.segments[0].tier_used == "custom"


@pytest.mark.asyncio
async def test_translation_service_requests_copilot_with_default_endpoint_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "xin chào"}]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            assert url == "http://localhost:8002/v1/chat/completions"
            assert json["messages"][0]["role"] == "system"
            assert "Authorization" in headers
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(tier_configs=[{"provider": "copilot", "base_url": "http://localhost:8002/v1/chat/completions", "api_key": "sk-test"}])

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert result.segments[0].translated.lower() == "xin chào"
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

        def post(self, url: str, json: dict, headers: dict):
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
            from sever.services.translation_service import TranslationBatch, TranslationSegment
            return TranslationBatch(
                segments=[TranslationSegment(index=s.get("index", i), text=s.get("text", "")) for i, s in enumerate(segments)],
                history=history,
                context=context,
            )

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._adapter = _Adapter()
    worker._blackboard = type(
        "Blackboard",
        (),
        {
            "get_job_fields": AsyncMock(return_value={}),
            "get_chunk_fields": AsyncMock(return_value={}),
            "set_chunk_fields": AsyncMock(),
            "redis_client": type("Redis", (), {"get": AsyncMock(return_value=None)})(),
        },
    )()

    with pytest.raises(RuntimeError, match="translation_failed"):
        await worker.execute_stage(
            type(
                "Input",
                (),
                {"job_id": "job-1", "chunks": [{"chunk_index": 0, "segments": [{"text": "你好"}]}], "context": None, "target_languages": ["vi"], "source_language": "zh"},
            )()
        )


@pytest.mark.asyncio
async def test_provider_recovers_after_four_probes_without_resending_partial(monkeypatch):
    from sever.adapters_translate import TranslateAdapter
    from sever.recovery.classifier import classify
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.recovery_executor import execute_decision
    from sever.recovery.snapshot import RecoverySnapshotBuilder
    from sever.services.translation_service import TranslationResult

    redis = _FakeRedis()
    worker = _worker(redis)
    worker.stage = "translate"
    worker._inflight = AsyncMock()
    bb = worker._blackboard
    service = AsyncMock(tiers=[], max_retries=3)
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)
    worker._workflow_mode = AsyncMock(return_value="subtitle_only")
    seen = []
    now = 1000
    monkeypatch.setattr("sever.workers.translate_worker.time.time", lambda: now)

    async def translate(batch, on_partial_success):
        seen.append([entry.index for entry in batch.segments])
        if len(seen) == 1:
            await on_partial_success([TranslatedSegment(0, "你好", "xin chào")])
        if len(seen) <= 4:
            return TranslationResult([], success=False, error="provider", failure_kind="provider_transient", retry_after_seconds=60)
        return TranslationResult([TranslatedSegment(entry.index, entry.text, "tạm biệt") for entry in batch.segments])

    service.translate_batch = translate
    await redis.hset(job_key("partial"), mapping={"status": "running", "translate_state": "pending", "retry_count": "3", "num_chunks": "1"})
    await redis.hset(chunk_key("partial", 0), mapping={"stt_state": "done", "segments": '[{"text":"你好"}, {"text":"再见"}]'})
    item = {"job_id": "partial", "item_id": "partial:translate", "language": "vi"}
    candidate = RecoveryCandidate("partial", "partial:translate", "translate", QueueState.NONE,
                                  RuntimeState.FAILED, 3, 0, "TranslationProviderWait", None, None)
    snapshots = RecoverySnapshotBuilder(redis, bb)
    for attempt in range(4):
        assert await worker._mark_stage_running(item)
        with pytest.raises(RuntimeError, match="provider_transient") as failure:
            await worker.execute_stage(await worker.load_input(item))
        await worker.handle_controlled_error(item, failure.value)
        fields = await bb.get_job_fields("partial")
        assert fields["translation_provider_probes"] == str(attempt + 1)
        assert float(fields["translation_wait_started_at"]) == 1000
        assert fields["retry_count"] == "3"
        now += 61
        decision = classify((await snapshots.build_for_candidate(candidate)).to_classifier_input())
        await execute_decision(redis, bb, None, decision, candidate)
        assert await redis.llen("queue:translate") == 1
        item = json.loads(await redis.lpop("queue:translate"))

    assert await worker._mark_stage_running(item)
    out = await worker.execute_stage(await worker.load_input(item))
    await worker.persist_done(out)
    assert seen == [[0, 1], [1], [1], [1], [1]]
    assert [seg["translated"] for seg in out.chunks[0]["segments"]] == ["xin chào", "tạm biệt"]
    fields = await bb.get_job_fields("partial")
    assert fields["translate_state"] == "done"
    assert fields["retry_count"] == "3"
    assert not fields["translation_retry_at"]
    assert not await redis.keys("retry:attempt:*")


@pytest.mark.asyncio
async def test_translate_worker_on_partial_does_not_emit_tts_on_batch_failure() -> None:
    enqueue_mock = AsyncMock()

    class _PartialFailingService:
        async def translate_batch(self, batch, on_partial_success=None):
            if on_partial_success:
                seg = TranslatedSegment(index=0, text="你好", translated="xin chào", start=0.0, end=1.0)
                await on_partial_success([seg])
            return type("Result", (), {"segments": [], "success": False, "error": "simulated_error"})()

    class _Adapter:
        async def get_translator(self):
            return _PartialFailingService()

        def to_translation_batch(self, segments, history, context):
            from sever.services.translation_service import TranslationBatch, TranslationSegment
            return TranslationBatch(
                segments=[TranslationSegment(index=s.get("index", i), text=s.get("text", "")) for i, s in enumerate(segments)],
                history=history,
                context=context,
            )

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._adapter = _Adapter()
    worker._blackboard = type(
        "Blackboard",
        (),
        {
            "get_job_fields": AsyncMock(return_value={}),
            "set_job_fields": AsyncMock(),
            "get_chunk_fields": AsyncMock(return_value={}),
            "set_chunk_fields": AsyncMock(),
            "get_segment_fields": AsyncMock(return_value={}),
            "set_segment_fields": AsyncMock(),
            "enqueue_stage_item": enqueue_mock,
            "redis_client": type("Redis", (), {"get": AsyncMock(return_value=None), "set": AsyncMock()})(),
        },
    )()

    with pytest.raises(RuntimeError, match="translation_failed"):
        await worker.execute_stage(
            type(
                "Input",
                (),
                {"job_id": "job-partial-fail", "chunks": [{"chunk_index": 0, "segments": [{"text": "你好"}]}], "context": None, "target_languages": ["vi"], "source_language": "zh"},
            )()
        )

    # enqueue_stage_item("tts") must NOT be called on failed batch
    enqueue_mock.assert_not_called()


@pytest.mark.asyncio
async def test_translation_service_chat_payload_sets_max_tokens_and_system_role(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "xin chào"}]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "copilot", "base_url": "http://localhost:8002/v1", "api_key": "sk-test", "model": "copilot"}]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    payload = captured["json"]
    roles = [m["role"] for m in payload["messages"]]
    assert roles[0] == "system"
    assert "user" in roles[1:]
    user_text = next(m["content"] for m in payload["messages"] if m["role"] == "user")
    assert "JSON" in user_text


@pytest.mark.asyncio
async def test_translation_service_title_mode_against_a_real_provider_returns_clean_value(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "Diệp Phàm Truyền Kỳ"}]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "copilot", "base_url": "http://localhost:8002/v1", "api_key": "sk-test", "model": "copilot"}]
    )

    result = await service.translate_batch(
        TranslationBatch(
            segments=[TranslationSegment(index=0, text="叶凡传奇", start=0.0, end=0.0)],
            title_mode=True,
        )
    )

    assert result.success is True
    assert result.segments[0].translated == "Diệp Phàm Truyền Kỳ"
    user_text = next(m["content"] for m in captured["json"]["messages"] if m["role"] == "user")
    assert "JSON" in user_text


@pytest.mark.asyncio
async def test_translate_title_returns_translated_value_from_json_response(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_shared_translate_tiers():
        return [{"provider": "copilot", "base_url": "http://localhost:8002/v1", "api_key": "sk-test", "model": "copilot"}]

    monkeypatch.setattr("sever.adapters.get_shared_translate_tiers", fake_get_shared_translate_tiers)

    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "Đại Kết Cục Bùng Nổ"}]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))

    assert await translate_title("【燃爆都市】大结局完整版") == "Đại Kết Cục Bùng Nổ"


def test_translation_service_rejects_truncated_single_translation_recovery() -> None:
    service = TranslationService(tier_configs=[])
    from sever.services.translation_service import TranslationSegment
    original = [TranslationSegment(index=0, text="test")]
    result = service._parse_tier_response(
        '[{"index":0,"translated":"Bùng Nổ Đô Th',
        original,
        "test",
    )
    assert result is None


def test_translation_validator_rejects_chinese_and_enforces_script() -> None:
    from sever.services.translation_service import TranslationValidator

    val = TranslationValidator()

    # Reject Chinese in Vietnamese, Thai, Khmer
    assert val.is_valid("你好", "这是治疗需要", target_language="vi") is False
    assert val.is_valid("你好", "这是治疗需要", target_language="th") is False
    assert val.is_valid("你好", "这是治疗需要", target_language="km") is False
    assert val.is_valid("你好", "Chào bạn 不虚传", target_language="vi") is False
    assert val.is_valid("你好", "สวัสดีครับ 恩公", target_language="th") is False

    # Valid translations
    assert val.is_valid("你好", "Xin chào bạn", target_language="vi") is True
    assert val.is_valid("你好", "สวัสดีครับ", target_language="th") is True
    assert val.is_valid("你好", "ជំរាបសួរ", target_language="km") is True

    # Script mismatch: Thai text passed as Khmer, or English passed as Thai
    assert val.is_valid("你好", "Hello world", target_language="th") is False
    assert val.is_valid("你好", "สวัสดีครับ", target_language="km") is False
    assert val.is_valid("你好", "ជំរាបសួរ", target_language="th") is False


def test_translation_service_parse_rejects_chinese_leaks() -> None:
    from sever.services.translation_service import TranslationSegment, TranslationService

    service = TranslationService(tier_configs=[])
    original = [
        TranslationSegment(index=0, text="这是治疗需要"),
        TranslationSegment(index=1, text="你好"),
    ]
    # Tier returns segment 0 in Chinese, segment 1 in Thai
    content = '[{"index":0,"translated":"这是治疗需要"},{"index":1,"translated":"สวัสดีครับ"}]'
    parsed = service._parse_tier_response(content, original, "test", target_language="th")
    assert parsed is not None
    assert len(parsed) == 1
    assert parsed[0].index == 1
    assert parsed[0].translated == "สวัสดีครับ"



def test_translation_service_recovers_fully_quoted_single_translation_value() -> None:
    service = TranslationService(tier_configs=[])
    from sever.services.translation_service import TranslationSegment
    original = [TranslationSegment(index=0, text="test")]
    result = service._parse_tier_response(
        '[{"index":0,"translated":"Đại Kết Cục Bùng Nổ"}]',
        original,
        "test",
    )
    assert result is not None
    assert result[0].translated == "Đại Kết Cục Bùng Nổ"


@pytest.mark.asyncio
async def test_translation_service_ollama_payload_sets_num_predict(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class FakeResponse:
        status = 200

        async def text(self) -> str:
            return '[{"index": 0, "translated": "xin chào"}]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            pass

        def post(self, url: str, json: dict, headers: dict):
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession()))
    service = TranslationService(
        tier_configs=[{"provider": "ollama", "base_url": "http://localhost:11434", "api_key": "sk-test", "model": "qwen2.5"}]
    )

    result = await service.translate_batch(
        TranslationBatch(segments=[TranslationSegment(index=0, text="你好", start=0.0, end=1.0)])
    )

    assert result.success is True
    assert captured["json"]["model"] == "qwen2.5"
    assert "messages" in captured["json"]


def test_translation_parser_extracts_json_from_copilot_prefix() -> None:
    service = TranslationService(tier_configs=[])
    original = [TranslationSegment(index=0, text="你好"), TranslationSegment(index=1, text="吃饭")]

    parsed = service._parse_tier_response(
        'Generating response [{"index":0,"translated":"Xin chào"},{"index":1,"translated":"Ăn cơm"}] done',
        original,
        "copilot",
    )

    assert parsed is not None
    assert [item.translated for item in parsed] == ["Xin chào", "Ăn cơm"]


@pytest.mark.asyncio
async def test_translate_worker_handle_controlled_error_does_not_silently_keep_chinese() -> None:
    """When all translation tiers fail, the job must fail loudly."""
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

        async def set_job_fields(self, job_id, fields):
            persisted.setdefault("job_fields", []).append(fields)

        async def clear_job_fields(self, job_id, fields):
            pass

        async def get_stage_state(self, job_id, stage, *, chunk_index=None, segment_index=None):
            return StageState.RUNNING

        async def increment_retry_count(self, job_id, *, chunk_index=None, segment_index=None, gap_index=None):
            return 6

        async def set_stage_state(self, job_id, stage, current, next_state, *, chunk_index=None, segment_index=None):
            pass

        async def reset_stage_state_for_recovery(self, job_id, stage, *, chunk_index=None, segment_index=None):
            pass

        async def set_job_stage_state(self, job_id, stage, current, next_state):
            pass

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
    worker.stage = "translate"
    worker._metrics = type("Metrics", (), {"record_stage_error": AsyncMock()})()
    worker._event_emitter = None

    item = {
        "job_id": "job-1",
        "item_id": "job:job-1:translate",
    }

    await worker.handle_controlled_error(item, RuntimeError("translation_failed"))

    # No fallback persistence: per-segment / chunk-level state must NOT have been
    # filled with Chinese source text masquerading as a translation.
    assert "segment_fields" not in persisted
    chunk_writes = persisted.get("chunk_fields", [])
    for fields in chunk_writes:
        translated_blob = fields.get("translated_segments", "")
        assert "你好" not in translated_blob, "must not silently store Chinese as translation"


@pytest.mark.asyncio
async def test_translate_worker_marks_empty_chunk_translate_done() -> None:
    """An empty chunk (no STT segments) must still be marked translate_state=done.

    Otherwise overlay_chunk readiness for that chunk never passes and the job
    deadlocks at final_concat (see production incident 124ad803).
    """
    from sever.core.enums import StageState

    class _Adapter:
        async def get_translator(self):
            raise AssertionError("should not translate empty chunk")

        def to_translation_batch(self, segments, history, context):
            raise AssertionError("should not build batch for empty chunk")

    set_calls: list[tuple] = []

    @staticmethod
    async def fake_set_chunk_fields(job_id, chunk_index, fields):
        set_calls.append((job_id, chunk_index, fields))

    worker = TranslateWorker.__new__(TranslateWorker)
    worker._adapter = _Adapter()
    worker._blackboard = type(
        "Blackboard",
        (),
        {
            "get_job_fields": AsyncMock(return_value={}),
            "get_chunk_fields": AsyncMock(return_value={"translate_state": "pending", "segments": "[]"}),
            "set_chunk_fields": fake_set_chunk_fields,
            "redis_client": type("Redis", (), {"get": AsyncMock(return_value=None)})(),
        },
    )()

    output = await worker.execute_stage(
        type(
            "Input",
            (),
            {"job_id": "job-1", "chunks": [{"chunk_index": 3, "segments": []}], "context": None, "target_languages": ["vi"], "source_language": "zh"},
        )()
    )

    assert output.chunks == [{"chunk_index": 3, "segments": [], "language": "vi"}]
    assert ("job-1", 3, {"translate_state": StageState.DONE.value}) in set_calls


@pytest.mark.asyncio
async def test_translation_service_quota_sets_6h_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a tier hits quota limits, cooldown must be 6 hours (21600s)."""
    from sever.services.translation_service import QUOTA_COOLDOWN_SECONDS, TranslationProviderError, TranslationService, TranslationSegment

    cooldown_calls: list[tuple[str, int]] = []

    async def _capture_cooldown(self, tier_name: str, duration: int = 60):
        cooldown_calls.append((tier_name, duration))

    monkeypatch.setattr(
        "sever.services.translation_service.TranslationService._start_tier_cooldown",
        _capture_cooldown,
    )

    class Fake429Response:
        status = 429
        async def text(self):
            return '{"error": {"message": "Rate limit exceeded", "code": 429}}'
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass

    class FakeSession429:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def post(self, *args, **kwargs):
            return Fake429Response()

    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=FakeSession429()))

    service = TranslationService(
        tier_configs=[{"provider": "gemini", "base_url": "http://localhost:20128/v1", "api_key": "sk-test", "model": "gemini-3.8-flash"}]
    )

    with pytest.raises(TranslationProviderError) as failure:
        await service._call_tier(
            service.tiers[0],
            [TranslationSegment(index=0, text="你好", start=0.0, end=1.0)],
            history=None,
            context=None,
            title_mode=False,
        )

    assert failure.value.kind == "quota"
    assert failure.value.status == 429
    assert len(cooldown_calls) == 1
    assert cooldown_calls[0][1] == QUOTA_COOLDOWN_SECONDS
    assert cooldown_calls[0][1] == 21600


@pytest.mark.asyncio
async def test_translation_service_redis_cooldown_clears_local_cache() -> None:
    """When Redis cooldown key is deleted or expires, _is_tier_cooling returns False."""
    from sever.services.translation_service import GLOBAL_COOLDOWN_PREFIX, TranslationService

    class FakeRedis:
        def __init__(self):
            self.store = {}
        async def get(self, key):
            return self.store.get(key)
        async def set(self, key, value, ex=None):
            self.store[key] = value

    fake_redis = FakeRedis()
    service = TranslationService(tier_configs=[], redis=fake_redis)

    await fake_redis.set(GLOBAL_COOLDOWN_PREFIX.format("tier-1"), "1", ex=21600)
    assert await service._is_tier_cooling("tier-1") is True

    # When Redis key expires / is cleared
    fake_redis.store.pop(GLOBAL_COOLDOWN_PREFIX.format("tier-1"), None)
    assert await service._is_tier_cooling("tier-1") is False


def test_parse_tier_response_recovers_from_invalid_control_character():
    """Verify that unescaped newlines/control characters inside JSON are parsed or salvaged cleanly."""
    service = TranslationService(tier_configs=[])
    original = [
        TranslationSegment(index=0, text="你好", start=0.0, end=1.0),
        TranslationSegment(index=1, text="世界", start=1.0, end=2.0),
    ]
    # Simulated malformed LLM response with unclosed prefix and raw newlines
    raw_content = """[
  {"index": 0, "translated": "Đây mới đích thực là đỉnh ch[
  {"index": 0, "translated": "Xin chào"},
  {"index": 1, "translated": "Thế giới"}
]"""
    result = service._parse_tier_response(raw_content, original, "test_tier")
    # A broken string before later objects is ambiguous and must be retried.
    assert result is None


def test_parse_tier_response_salvages_truncated_json():
    """Verify that truncated JSON stream still extracts all completed segment translations."""
    service = TranslationService(tier_configs=[])
    original = [
        TranslationSegment(index=0, text="第一句", start=0.0, end=1.0),
        TranslationSegment(index=1, text="第二句", start=1.0, end=2.0),
        TranslationSegment(index=2, text="第三句", start=2.0, end=3.0),
    ]
    # Truncated response that ends abruptly without closing ] or }
    truncated = """[
  {"index": 0, "translated": "Câu thứ nhất."},
  {"index": 1, "translated": "Câu thứ hai."},
  {"index": 2, "translated": "Câu thứ"""
    result = service._parse_tier_response(truncated, original, "test_tier")
    assert result is not None
    # 2 segments salvaged, 3rd was truncated
    assert len(result) == 2
    assert result[0].translated == "Câu thứ nhất."
    assert result[1].translated == "Câu thứ hai."


def test_extract_json_payload_extracts_from_markdown_block():
    """Verify JSON block inside conversational markdown is properly extracted."""
    service = TranslationService(tier_configs=[])
    content = """Dưới đây là bản dịch của bạn:
```json
[
  {"index": 0, "translated": "Chào bạn"}
]
```
Hy vọng bạn thích!"""
    payload = service._extract_json_payload(content)
    data = json.loads(payload)
    assert data == [{"index": 0, "translated": "Chào bạn"}]




@pytest.mark.asyncio
async def test_translation_persistence_preserves_operator_text():
    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="subtitle_only")
    await worker._blackboard.set_segment_fields("manual-job", 0, 0, {
        "manual_translation:vi": "Operator translation",
        "manual_source_text": "Operator source",
    })
    await worker._persist_segments("manual-job", 0, [TranslatedSegment(0, "old source", "Provider text")], emit_tts=False)
    current = await worker._blackboard.get_segment_fields("manual-job", 0, 0)
    assert current["translated"] == "Operator translation"
    assert current["text"] == "Operator source"


@pytest.mark.asyncio
async def test_translation_persistence_accepts_japanese_kanji():
    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="subtitle_only")
    await worker._persist_segments("ja-job", 0, [TranslatedSegment(0, "source", "日本語の文章です。")], language="ja", emit_tts=False)
    current = await worker._blackboard.get_segment_fields("ja-job", 0, 0)
    assert current["translated_ja"] == "日本語の文章です。"


@pytest.mark.asyncio
async def test_verified_translation_enqueues_invalidated_pending_tts():
    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="dub")
    await worker._blackboard.set_segment_fields("edited-job", 0, 0, {"tts_state": StageState.PENDING.value})
    worker._blackboard.enqueue_stage_item = AsyncMock()
    await worker._persist_segments("edited-job", 0, [TranslatedSegment(0, "edited source", "Verified translation")], emit_tts=True)
    worker._blackboard.enqueue_stage_item.assert_awaited_once()
    assert worker._blackboard.enqueue_stage_item.call_args.args[0] == "tts"


@pytest.mark.asyncio
@pytest.mark.parametrize("language,rows,degraded", [
    pytest.param("vi", [], False, id="empty-success"),
    pytest.param("vi", [(0, "Hello", None)], False, id="incomplete-success"),
    pytest.param("vi", [(0, "Hello", None), (0, "World", None)], False, id="duplicate-id"),
    pytest.param("vi", [(0, "Hello", None), (2, "World", None)], False, id="unexpected-id"),
    pytest.param("vi", [(False, "Hello", None), (1, "World", None)], False, id="boolean-id"),
    pytest.param("vi", [("0", "Hello", None), (1, "World", None)], False, id="string-id"),
    pytest.param("vi", [(0, None, None), (1, "World", None)], False, id="null-text"),
    pytest.param("vi", [(0, 12, None), (1, "World", None)], False, id="numeric-text"),
    pytest.param("vi", [(0, "  ", None), (1, "World", None)], False, id="blank-text"),
    pytest.param("vi", [(0, "Hello 你好", None), (1, "World", None)], False, id="chinese-leakage"),
    pytest.param("km", [(0, "Hello", None), (1, "World", None)], False, id="wrong-target-script"),
    pytest.param("vi", [(0, "Hello", "passthrough"), (1, "World", None)], False, id="passthrough"),
    pytest.param("vi", [(0, "Hello", None), (1, "World", None)], True, id="degraded-success"),
])
async def test_reported_success_must_be_complete_and_valid_before_tts(language, rows, degraded):
    from sever.adapters_translate import TranslateAdapter
    from sever.services.translation_service import TranslationResult

    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="tts_dubbed")
    service = TranslationService([])
    service.translate_batch = AsyncMock(return_value=TranslationResult(
        segments=[TranslatedSegment(index, "source", translated, tier_used=tier) for index, translated, tier in rows],
        is_degraded=degraded,
    ))
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)

    with pytest.raises(RuntimeError, match="invalid_content"):
        await worker.execute_stage(TranslateInput(
            "malformed", [{"chunk_index": 0, "segments": [{"text": "你好"}, {"text": "世界"}]}],
            None, target_languages=[language],
        ))

    assert await redis.llen("queue:tts") == 0
    assert await worker._blackboard.get_segment_fields("malformed", 0, 0) == {}
    fields = await worker._blackboard.get_chunk_fields("malformed", 0)
    assert fields[f"translation_failure_kind:{language}"] == "invalid_content"
    assert fields[f"translation_needs_review:{language}"] == "false"
    snapshot = "translated_segments" if language == "vi" else f"translated_segments:{language}"
    assert snapshot not in fields


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind,flags,needs_review", [
    ("provider_transient", ["needs_review:missing_explicit_negation"], False),
    ("provider_unavailable", ["needs_review:numeric_contradiction"], False),
    ("provider_cooldown", ["needs_review:numeric_contradiction"], False),
    ("invalid_content", [], False),
    ("invalid_content", ["needs_review:missing_explicit_negation"], True),
])
async def test_worker_reserves_permanent_quality_review_for_content_failures(failure_kind, flags, needs_review):
    from sever.adapters_translate import TranslateAdapter
    from sever.core.quality import QualityReviewError
    from sever.services.translation_service import TranslationResult

    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="tts_dubbed")
    service = TranslationService([])
    service.translate_batch = AsyncMock(return_value=TranslationResult(
        segments=[], success=False, error="exhausted", failure_kind=failure_kind, quality_flags=flags,
    ))
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)

    with pytest.raises(QualityReviewError if needs_review else RuntimeError):
        await worker.execute_stage(TranslateInput(
            "classified", [{"chunk_index": 0, "segments": [{"text": "我没有去"}]}], None,
        ))

    assert await redis.llen("queue:tts") == 0
    fields = await worker._blackboard.get_chunk_fields("classified", 0)
    assert fields["translation_failure_kind:vi"] == failure_kind
    assert json.loads(fields["translation_quality_flags:vi"]) == flags
    assert fields["translation_needs_review:vi"] == str(needs_review).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["vi", "en"])
@pytest.mark.parametrize("path,tts_state", [
    pytest.param("fresh", None, id="fresh"),
    pytest.param("cache", None, id="cache-missing-tts"),
    pytest.param("cache", StageState.PENDING.value, id="cache-pending-tts"),
    pytest.param("cache", StageState.RUNNING.value, id="cache-running-tts"),
    pytest.param("cache", StageState.DONE.value, id="cache-done-tts"),
])
async def test_manual_cjk_translation_reaches_storage_snapshot_history_and_tts(language, path, tts_state):
    from sever.adapters_translate import TranslateAdapter

    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="subtitle_only" if path == "cache" else "tts_dubbed")
    service = TranslationService([{"provider": "primary", "model": "primary"}])
    service._call_tier = AsyncMock(return_value=[
        TranslatedSegment(0, "你好", "Xin chào", start=0.0, end=1.2, tier_used="primary"),
    ])
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)
    stage_input = TranslateInput(
        "manual-cjk", [{"chunk_index": 0, "segments": [{"text": "你好", "start": 0.0, "end": 1.2}]}],
        None, target_languages=[language],
    )
    await worker._blackboard.set_segment_fields("manual-cjk", 0, 0, {
        f"manual_translation:{language}": "王琳", "manual_source_text": "Operator source",
    })
    manual_text, manual_source = "王琳", "Operator source"
    translated_field = "translated" if language == "vi" else f"translated_{language}"
    tts_field = "tts_state" if language == "vi" else f"tts_state:{language}"
    snapshot_field = "translated_segments" if language == "vi" else f"translated_segments:{language}"
    done_field = "translate_state" if language == "vi" else f"translate_state:{language}"

    if path == "cache":
        seed = await worker.execute_stage(stage_input)
        await worker.persist_done(seed)
        assert await redis.llen("queue:tts") == 0
        fields = {}
        if tts_state not in {StageState.RUNNING.value, StageState.DONE.value}:
            manual_text, manual_source = "李华", "Updated operator source"
            fields.update({
                translated_field: "", "text": "", f"manual_translation:{language}": manual_text,
                "manual_source_text": manual_source,
            })
        if tts_state is not None:
            fields[tts_field] = tts_state
        await worker._blackboard.set_segment_fields("manual-cjk", 0, 0, fields)
        worker._workflow_mode.return_value = "tts_dubbed"

    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)
    await worker.emit_next(output)

    service._call_tier.assert_awaited_once()
    current = await worker._blackboard.get_segment_fields("manual-cjk", 0, 0)
    assert current[translated_field] == manual_text
    assert current["text"] == manual_source
    already_emitted = tts_state in {StageState.RUNNING.value, StageState.DONE.value}
    assert current[tts_field] == (tts_state if already_emitted else StageState.PENDING.value)
    expected = [{
        "index": 0, "text": manual_source, "translated": manual_text, "start": 0.0,
        "end": 1.2, "tier": "primary", "language": language,
    }]
    assert output.chunks[0]["segments"] == expected
    chunk = await worker._blackboard.get_chunk_fields("manual-cjk", 0)
    assert json.loads(chunk[snapshot_field]) == expected
    assert chunk[done_field] == StageState.DONE.value
    assert chunk[f"translation_identity:{language}"]
    assert (await worker._blackboard.get_job_fields("manual-cjk"))[done_field] == StageState.DONE.value
    assert json.loads(await redis.get(f"ctx:manual-cjk:last_segments:{language}")) == expected
    queued = [json.loads(row) for row in await redis.lrange("queue:tts", 0, -1)]
    assert queued == ([] if already_emitted else [{
        "job_id": "manual-cjk", "chunk_index": 0, "segment_index": 0,
        "item_id": f"manual-cjk:chunk:0:segment:0:{language}", "language": language,
    }])


@pytest.mark.asyncio
async def test_manual_override_does_not_hide_invalid_provider_success():
    from sever.adapters_translate import TranslateAdapter
    from sever.services.translation_service import TranslationResult

    redis = _FakeRedis()
    worker = _worker(redis)
    worker._workflow_mode = AsyncMock(return_value="tts_dubbed")
    service = TranslationService([])
    service.translate_batch = AsyncMock(return_value=TranslationResult([
        TranslatedSegment(0, "你好", "未翻译的文本", tier_used="primary"),
    ]))
    worker._adapter = TranslateAdapter()
    worker._adapter.get_translator = AsyncMock(return_value=service)
    manual = {"manual_translation:vi": "王琳"}
    await worker._blackboard.set_segment_fields("invalid-provider", 0, 0, manual)

    with pytest.raises(RuntimeError, match="invalid_content"):
        await worker.execute_stage(TranslateInput(
            "invalid-provider", [{"chunk_index": 0, "segments": [{"text": "你好"}]}], None,
        ))

    assert await worker._blackboard.get_segment_fields("invalid-provider", 0, 0) == manual
    assert await redis.llen("queue:tts") == 0
    chunk = await worker._blackboard.get_chunk_fields("invalid-provider", 0)
    assert "translated_segments" not in chunk
    assert chunk.get("translate_state") != StageState.DONE.value
