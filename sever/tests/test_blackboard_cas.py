"""Lua-backed compare-and-swap (CAS) on the Blackboard.

These tests pin the atomic semantics of :meth:`BlackboardClient.set_job_stage_state_cas`
and :meth:`BlackboardClient.set_job_status_cas` so future refactors can't
silently regress to a read-then-write race.

The key correctness property: when two callers race the same transition,
exactly one CAS returns ``True`` and the other returns ``False`` — never
both.
"""

from __future__ import annotations

import asyncio

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.transitions import InvalidTransitionError
from sever.tests.test_blackboard import _FakeRedis


# ---------------------------------------------------------------------------
# Stage-state CAS — basic semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cas_succeeds_when_current_matches_expected() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("job-1"), mapping={"metadata_state": "pending"})

    applied = await bb.set_job_stage_state_cas(
        "job-1", "metadata", StageState.PENDING, StageState.RUNNING
    )

    assert applied is True
    raw = await redis.hget(job_key("job-1"), "metadata_state")
    assert raw == b"running"


@pytest.mark.asyncio
async def test_cas_fails_when_current_differs() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    # Simulate another worker has already moved past pending.
    await redis.hset(job_key("job-1"), mapping={"metadata_state": "running"})

    applied = await bb.set_job_stage_state_cas(
        "job-1", "metadata", StageState.PENDING, StageState.RUNNING
    )

    assert applied is False
    raw = await redis.hget(job_key("job-1"), "metadata_state")
    assert raw == b"running"  # untouched


@pytest.mark.asyncio
async def test_cas_rejects_invalid_transition() -> None:
    """Even before CAS hits Redis, an illegal transition must raise."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    with pytest.raises(InvalidTransitionError):
        await bb.set_job_stage_state_cas(
            "job-1", "metadata", StageState.DONE, StageState.RUNNING
        )


@pytest.mark.asyncio
async def test_cas_works_for_chunk_scoped_stage() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    # stt is chunk-scoped — use it to verify chunk-key CAS routing
    await redis.hset(chunk_key("job-1", 2), mapping={"stt_state": "pending"})

    applied = await bb.set_job_stage_state_cas(
        "job-1", "stt", StageState.PENDING, StageState.RUNNING, chunk_index=2
    )

    assert applied is True
    raw = await redis.hget(chunk_key("job-1", 2), "stt_state")
    assert raw == b"running"


@pytest.mark.asyncio
async def test_cas_works_for_segment_scoped_stage() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(segment_key("job-1", 2, 5), mapping={"tts_state": "pending"})

    applied = await bb.set_job_stage_state_cas(
        "job-1", "tts", StageState.PENDING, StageState.RUNNING,
        chunk_index=2, segment_index=5,
    )

    assert applied is True
    raw = await redis.hget(segment_key("job-1", 2, 5), "tts_state")
    assert raw == b"running"


@pytest.mark.asyncio
async def test_cas_requires_chunk_index_for_chunk_scope() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    # stt is chunk-scoped — omitting chunk_index should raise
    with pytest.raises(ValueError, match="chunk_index"):
        await bb.set_job_stage_state_cas(
            "job-1", "stt", StageState.PENDING, StageState.RUNNING
        )


# ---------------------------------------------------------------------------
# CAS race property — only one of two concurrent callers wins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cas_race_only_one_winner() -> None:
    """Property: under concurrent CAS attempts on the same field, exactly one wins."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("job-1"), mapping={"metadata_state": "pending"})

    async def attempt() -> bool:
        return await bb.set_job_stage_state_cas(
            "job-1", "metadata", StageState.PENDING, StageState.RUNNING
        )

    results = await asyncio.gather(attempt(), attempt(), attempt())
    assert results.count(True) == 1
    assert results.count(False) == 2


@pytest.mark.asyncio
async def test_cas_for_item_routes_to_segment_scope() -> None:
    """cas_stage_state_for_item must dispatch by item shape, not stage name."""
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(segment_key("job-1", 2, 5), mapping={"tts_state": "pending"})

    item = {"job_id": "job-1", "chunk_index": 2, "segment_index": 5}
    applied = await bb.cas_stage_state_for_item(
        item, "tts", StageState.PENDING, StageState.RUNNING
    )
    assert applied is True


@pytest.mark.asyncio
async def test_cas_for_item_routes_to_no_transcript_scope() -> None:
    """Items carrying no_transcript_index must hit the no_transcript hash."""
    from sever.core.keys import no_transcript_key

    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(
        no_transcript_key("job-1", 2, 0),
        mapping={"no_transcript_render_state": "pending"},
    )

    item = {"job_id": "job-1", "chunk_index": 2, "no_transcript_index": 0}
    applied = await bb.cas_stage_state_for_item(
        item, "no_transcript_render", StageState.PENDING, StageState.RUNNING
    )
    assert applied is True


@pytest.mark.asyncio
async def test_cas_for_item_misses_when_state_advanced() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(chunk_key("job-1", 0), mapping={"translate_state": "done"})

    item = {"job_id": "job-1", "chunk_index": 0}
    applied = await bb.cas_stage_state_for_item(
        item, "translate", StageState.PENDING, StageState.RUNNING
    )
    assert applied is False


# ---------------------------------------------------------------------------
# job.status CAS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_job_status_cas_succeeds_and_clears_active_set_for_terminal() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("job-1"), mapping={"status": "running"})
    await redis.sadd("jobs:active", "job-1")

    applied = await bb.set_job_status_cas(
        "job-1", JobStatus.RUNNING, JobStatus.COMPLETED
    )

    assert applied is True
    raw = await redis.hget(job_key("job-1"), "status")
    assert raw == b"completed"
    assert await redis.sismember("jobs:active", "job-1") is False


@pytest.mark.asyncio
async def test_job_status_cas_keeps_active_set_for_non_terminal() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.hset(job_key("job-1"), mapping={"status": "pending"})
    await redis.sadd("jobs:active", "job-1")

    applied = await bb.set_job_status_cas(
        "job-1", JobStatus.PENDING, JobStatus.RUNNING
    )

    assert applied is True
    assert await redis.sismember("jobs:active", "job-1") is True


@pytest.mark.asyncio
async def test_job_status_cas_fails_when_status_diverged() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    # Another caller already cancelled the job.
    await redis.hset(job_key("job-1"), mapping={"status": "cancelled"})

    applied = await bb.set_job_status_cas(
        "job-1", JobStatus.RUNNING, JobStatus.COMPLETED
    )
    assert applied is False
    raw = await redis.hget(job_key("job-1"), "status")
    assert raw == b"cancelled"  # untouched


@pytest.mark.asyncio
async def test_job_status_cas_rejects_invalid_transition() -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    with pytest.raises(InvalidTransitionError):
        await bb.set_job_status_cas(
            "job-1", JobStatus.COMPLETED, JobStatus.RUNNING
        )
