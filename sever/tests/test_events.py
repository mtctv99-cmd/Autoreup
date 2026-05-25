"""Unit tests for PipelineEvent and AuditTrailRecord (Task 5.1)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import redis.asyncio as aioredis

from sever.core.event_emitter import EventEmitter
from sever.core.events import AuditTrailRecord, PipelineEvent


class TestPipelineEvent:
    def test_now_ts_is_utc_iso(self) -> None:
        ts = PipelineEvent.now_ts()
        # Must parse without error and be UTC-aware
        dt = datetime.fromisoformat(ts)
        assert dt.tzinfo is not None

    def test_to_dict_all_strings(self) -> None:
        event = PipelineEvent(
            job_id="job-1",
            stage="translate",
            status="done",
            actor="translate_worker",
            ts="2024-01-01T00:00:00+00:00",
            chunk_index=2,
            segment_index=5,
            retry_count=1,
            error_code="ERR_TIMEOUT",
            error_message="timed out",
        )
        d = event.to_dict()
        assert all(isinstance(v, str) for v in d.values())
        assert d["chunk_index"] == "2"
        assert d["segment_index"] == "5"
        assert d["retry_count"] == "1"
        assert d["error_code"] == "ERR_TIMEOUT"

    def test_to_dict_none_becomes_empty_string(self) -> None:
        event = PipelineEvent(
            job_id="job-2",
            stage="stt",
            status="started",
            actor="stt_worker",
            ts="2024-01-01T00:00:00+00:00",
        )
        d = event.to_dict()
        assert d["chunk_index"] == ""
        assert d["segment_index"] == ""
        assert d["error_code"] == ""
        assert d["error_message"] == ""

    def test_round_trip(self) -> None:
        original = PipelineEvent(
            job_id="job-3",
            stage="tts",
            status="failed",
            actor="tts_worker",
            ts="2024-06-15T12:30:00+00:00",
            chunk_index=0,
            segment_index=3,
            retry_count=2,
            error_code="ERR_API",
            error_message="API returned 500",
        )
        restored = PipelineEvent.from_dict(original.to_dict())
        assert restored == original

    def test_round_trip_none_fields(self) -> None:
        original = PipelineEvent(
            job_id="job-4",
            stage="overlay_chunk",
            status="done",
            actor="overlay_chunk_worker",
            ts="2024-06-15T12:30:00+00:00",
        )
        restored = PipelineEvent.from_dict(original.to_dict())
        assert restored.chunk_index is None
        assert restored.segment_index is None
        assert restored.error_code is None
        assert restored.error_message is None
        assert restored.retry_count == 0


class FakeStreamRedis:
    def __init__(self) -> None:
        self.created_groups: list[tuple[str, str, str, bool]] = []
        self.reads = 0

    async def xreadgroup(self, group: str, consumer: str, streams: dict[str, str], count: int = 10):
        self.reads += 1
        if self.reads == 1:
            raise aioredis.ResponseError(
                "NOGROUP No such key 'events:pipeline' or consumer group 'observer-group' in XREADGROUP with GROUP option"
            )
        return []

    async def xgroup_create(self, stream: str, group: str, id: str = "0", mkstream: bool = False) -> None:
        self.created_groups.append((stream, group, id, mkstream))


@pytest.mark.asyncio
async def test_event_consume_recreates_missing_consumer_group() -> None:
    redis = FakeStreamRedis()
    emitter = EventEmitter(redis)  # type: ignore[arg-type]

    events = await emitter.consume("observer-group", "observer-1")

    assert events == []
    assert redis.created_groups == [("events:pipeline", "observer-group", "0", True)]
    assert redis.reads == 2


class TestAuditTrailRecord:
    def test_to_json_is_valid_json(self) -> None:
        record = AuditTrailRecord(
            job_id="job-10",
            stage="translate",
            attempt=1,
            decision="retry_same_stage",
            reason="transient failure",
            actor="workflow_recovery_worker",
            ts="2024-01-01T00:00:00+00:00",
        )
        raw = record.to_json()
        obj = json.loads(raw)
        assert obj["job_id"] == "job-10"
        assert obj["decision"] == "retry_same_stage"

    def test_round_trip(self) -> None:
        original = AuditTrailRecord(
            job_id="job-11",
            stage="tts",
            attempt=3,
            decision="rollback",
            reason="budget exhausted at tts",
            actor="workflow_recovery_worker",
            ts="2024-06-15T12:00:00+00:00",
            chunk_index=1,
            segment_index=7,
        )
        restored = AuditTrailRecord.from_json(original.to_json())
        assert restored == original

    def test_round_trip_none_indices(self) -> None:
        original = AuditTrailRecord(
            job_id="job-12",
            stage="download",
            attempt=1,
            decision="terminal_failure",
            reason="unrecoverable",
            actor="api_manual_retry",
            ts="2024-06-15T12:00:00+00:00",
        )
        restored = AuditTrailRecord.from_json(original.to_json())
        assert restored.chunk_index is None
        assert restored.segment_index is None
