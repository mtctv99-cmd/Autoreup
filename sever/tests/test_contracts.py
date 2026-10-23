import json

import pytest

from sever.core.contracts import (
    CHUNK_STAGE_FIELDS,
    JOB_STAGE_FIELDS,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGE_FIELDS,
    QueueItemScope,
)
from sever.core.queue_consumer import QueueConsumerBase
from sever.tests.test_blackboard import _FakeRedis


def test_stage_fields_are_owned_by_exactly_one_scope() -> None:
    owned = set(JOB_STAGE_FIELDS) | set(CHUNK_STAGE_FIELDS) | set(SEGMENT_STAGE_FIELDS)

    assert "metadata_state" in JOB_STAGE_FIELDS
    assert "stt_state" in CHUNK_STAGE_FIELDS
    assert "final_concat_state" in JOB_STAGE_FIELDS
    assert "overlay_chunk_state" in CHUNK_STAGE_FIELDS
    assert "tts_state" in SEGMENT_STAGE_FIELDS
    assert "segment_render_state" not in SEGMENT_STAGE_FIELDS
    assert "no_transcript_render_state" not in SEGMENT_STAGE_FIELDS
    assert len(owned) == len(JOB_STAGE_FIELDS) + len(CHUNK_STAGE_FIELDS) + len(SEGMENT_STAGE_FIELDS)


def test_queue_item_schemas_are_declared_for_priority_stages() -> None:
    assert QUEUE_ITEM_SCHEMAS["audio_chunk"].scope is QueueItemScope.JOB
    assert QUEUE_ITEM_SCHEMAS["stt"].scope is QueueItemScope.CHUNK
    assert QUEUE_ITEM_SCHEMAS["translate"].scope is QueueItemScope.JOB
    assert QUEUE_ITEM_SCHEMAS["tts"].scope is QueueItemScope.SEGMENT
    assert QUEUE_ITEM_SCHEMAS["overlay_chunk"].scope is QueueItemScope.CHUNK
    assert QUEUE_ITEM_SCHEMAS["final_concat"].scope is QueueItemScope.JOB


def test_validate_queue_item_rejects_missing_required_fields() -> None:
    from sever.core.contracts import validate_queue_item

    try:
        validate_queue_item("stt", {"job_id": "job-1", "item_id": "job-1:chunk:0"})
    except ValueError as exc:
        assert "chunk_index" in str(exc)
    else:
        raise AssertionError("validate_queue_item should reject missing chunk_index")


@pytest.mark.asyncio
async def test_queue_consumer_enqueue_validates_stage_queue_payload() -> None:
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    with pytest.raises(ValueError):
        await consumer.enqueue("queue:stt", {"job_id": "job-1", "item_id": "job-1:chunk:0"})


@pytest.mark.asyncio
async def test_queue_consumer_nack_validates_stage_queue_payload() -> None:
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    with pytest.raises(ValueError):
        await consumer.nack({"job_id": "job-1", "item_id": "job-1:chunk:0"}, "queue:stt")


@pytest.mark.asyncio
async def test_queue_consumer_preserves_non_stage_queue_behavior() -> None:
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    await consumer.enqueue("custom:dead_letter", {"anything": "goes"})

    queued = await redis.lrange("custom:dead_letter", 0, -1)
    assert queued == [b'{"anything": "goes"}']


@pytest.mark.asyncio
async def test_queue_consumer_dead_letters_corrupt_json_with_payload_queue_and_error() -> None:
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)
    await redis.rpush("queue:stt", "{bad json")

    assert await consumer.dequeue("queue:stt") is None

    [raw] = await redis.lrange("queue:stt:dead_letter", 0, -1)
    record = json.loads(raw)
    assert record["queue"] == "queue:stt"
    assert record["raw_payload"] == "{bad json"
    assert "property name" in record["error"]
    assert await redis.lrange("queue:stt", 0, -1) == []


@pytest.mark.asyncio
async def test_queue_consumer_restores_corrupt_item_when_dead_letter_write_fails() -> None:
    class _FailingDLQRedis(_FakeRedis):
        async def rpush(self, key: str, *values: str):
            if key.endswith(":dead_letter"):
                raise RuntimeError("DLQ unavailable")
            return await super().rpush(key, *values)

    redis = _FailingDLQRedis()
    consumer = QueueConsumerBase(redis)
    raw = "{bad json"
    await redis.rpush("queue:stt", raw)

    with pytest.raises(RuntimeError, match="DLQ unavailable"):
        await consumer.dequeue("queue:stt")

    assert redis._lists["queue:stt"] == [raw]


@pytest.mark.asyncio
async def test_queue_consumer_deduplicates_chunk_stage_items_by_canonical_identity() -> None:
    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)

    await consumer.enqueue(
        "queue:stt",
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0"},
    )
    await consumer.enqueue(
        "queue:stt",
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job:job-1:chunk:0"},
    )

    queued = await redis.lrange("queue:stt", 0, -1)
    assert len(queued) == 1
    assert [json.loads(item.decode()) for item in queued] == [
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job:job-1:chunk:0"}
    ]
