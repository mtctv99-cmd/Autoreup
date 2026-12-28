import json

import pytest

from sever.core.contracts import (
    CHUNK_STAGE_FIELDS,
    JOB_STAGE_FIELDS,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGE_FIELDS,
    QueueItemScope,
    queue_item_identity,
    recovery_item_aliases,
    recovery_item_identity,
    stage_item_aliases,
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


@pytest.mark.parametrize("stage", ["translate", "translate:th"])
@pytest.mark.parametrize("item_id", [
    "job-1", "job:job-1", "job-1:translate", "job:job-1:translate",
    "job-1:vi", "job:job-1:km", "job-1:translate:th", "job:job-1:translate:en",
    "job-1:fr", "job:job-1:translate:zh-CN",
])
def test_translate_identities_converge_on_one_job(stage: str, item_id: str) -> None:
    assert recovery_item_identity(stage, item_id) == "job-1:translate"
    assert queue_item_identity(stage, {"item_id": item_id, "language": "km"}) == "job-1:translate"
    aliases = recovery_item_aliases(stage, item_id, languages=["fr", "zh-CN"])
    assert aliases[0] == "job-1:translate"
    assert len(aliases) == len(set(aliases))
    assert item_id in aliases
    assert item_id in stage_item_aliases(stage, item_id)
    assert not set(aliases) & stage_item_aliases(stage, "job-10")


def test_translate_aliases_bridge_legacy_leases_symmetrically() -> None:
    aliases = stage_item_aliases("translate", "job-1:translate")
    for identity in (
        "job-1", "job:job-1", "job:job-1:translate", "job-1:vi",
        "job:job-1:translate:th", "job-1:km", "job-1:translate:en",
    ):
        assert stage_item_aliases("translate", identity) == aliases
    assert "job:job-1:translate:fr" in stage_item_aliases("translate:fr", "job-1")
    assert "job-1:fr" in recovery_item_aliases("translate", "job-1", languages=["fr"])


@pytest.mark.parametrize("item_id", [
    "", "job-1:", "job-1:chunk:0", "job:job-1:chunk:0:translate",
    "job-1:chunk:0:segment:1:vi", "job-1:publish:en", "job-1:tts",
])
def test_translate_identity_does_not_collapse_other_scopes(item_id: str) -> None:
    assert recovery_item_identity("translate", item_id) == item_id
    assert recovery_item_aliases("translate", item_id) == (item_id,)
    assert not stage_item_aliases("translate", item_id) & stage_item_aliases("translate", "job-1")


@pytest.mark.parametrize(("stage", "item_id"), [
    ("download", "job-1"),
    ("overlay_chunk", "job:job-1:chunk:0"),
    ("tts:th", "job:job-1:chunk:0:segment:1"),
    ("final_concat:th", "job-1:th"),
    ("publish", "job:job-1:vi"),
])
def test_non_translate_accounting_keeps_its_existing_identity(stage: str, item_id: str) -> None:
    assert recovery_item_identity(stage, item_id) == item_id
    assert recovery_item_aliases(stage, item_id, languages=["vi", "th"]) == (item_id,)


@pytest.mark.parametrize("stage", ["final_concat", "publish"])
def test_final_aliases_preserve_language_and_job_boundaries(stage: str) -> None:
    vi = stage_item_aliases(stage, "job-1")
    th = stage_item_aliases(f"{stage}:th", "job-1")
    assert {"job-1", "job:job-1", "job-1:vi", "job:job-1:vi"} == vi
    assert {"job-1:th", "job:job-1:th"} == th
    assert not vi & th
    assert not th & stage_item_aliases(f"{stage}:en", "job-1")
    assert not th & stage_item_aliases(f"{stage}:th", "job-10")
    assert queue_item_identity(stage, {"item_id": "job-1", "language": "th"}) == "job-1:th"
