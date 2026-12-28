"""Queue membership must see language-suffixed chunk/segment items.

Recovery candidates use unsuffixed ids (``job:x:chunk:41``) while queued
overlay/translate items append the language lane (``job:x:chunk:41:vi``).
Treating those as missing made every scan cycle roll queued chunks back.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from sever.core.keys import queue_key
from sever.recovery.candidate_builder import queue_contains_item
from sever.recovery.recovery_worker import RecoveryWorker
from sever.recovery.snapshot import RecoverySnapshotBuilder

JOB = "11111111-2222-3333-4444-555555555555"


class _ListRedis:
    def __init__(self, items: dict[str, list[str]]) -> None:
        self._items = items

    async def lrange(self, key, start, end):
        return list(self._items.get(key, []))


def _item(item_id: str) -> str:
    return json.dumps({"job_id": JOB, "chunk_index": 41, "item_id": item_id})


def _redis():
    return _ListRedis({queue_key("overlay_chunk"): [_item(f"{JOB}:chunk:41:vi")]})


def _cache_worker(redis: _ListRedis) -> RecoveryWorker:
    # Queue identity reads need no worker lifecycle or FFmpeg hardware probing.
    worker = RecoveryWorker.__new__(RecoveryWorker)
    worker._redis = redis
    worker._queue_cache = {}
    return worker


@pytest.mark.asyncio
async def test_queue_contains_item_matches_language_suffix() -> None:
    redis = _redis()
    assert await queue_contains_item(redis, "overlay_chunk", f"job:{JOB}:chunk:41") is True
    assert await queue_contains_item(redis, "overlay_chunk", f"job:{JOB}:chunk:4") is False
    assert await queue_contains_item(redis, "overlay_chunk", f"job:{JOB}:chunk:42") is False


@pytest.mark.asyncio
async def test_recovery_worker_cache_normalizes_language_suffix() -> None:
    worker = _cache_worker(_redis())
    await worker._refresh_queue_cache()
    assert await worker._cached_queue_contains("overlay_chunk", f"job:{JOB}:chunk:41") is True
    assert await worker._cached_queue_contains("overlay_chunk", f"job:{JOB}:chunk:4") is False


@pytest.mark.asyncio
async def test_snapshot_queue_lookup_matches_language_suffix() -> None:
    builder = RecoverySnapshotBuilder(_redis(), MagicMock())
    assert await builder.queue_contains_item("overlay_chunk", f"job:{JOB}:chunk:41") is True
    assert await builder.queue_contains_item("overlay_chunk", f"job:{JOB}:chunk:4") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["translate", "translate:th"])
@pytest.mark.parametrize("queued_id", [
    JOB, f"job:{JOB}", f"{JOB}:translate", f"job:{JOB}:translate",
    f"{JOB}:vi", f"job:{JOB}:km", f"{JOB}:translate:th", f"job:{JOB}:translate:en",
    f"{JOB}:fr", f"job:{JOB}:translate:zh-CN",
])
async def test_translate_cached_and_uncached_queue_identity_agree(stage: str, queued_id: str) -> None:
    redis = _ListRedis({queue_key("translate"): [_item(queued_id)]})
    worker = _cache_worker(redis)
    await worker._refresh_queue_cache()
    uncached = RecoverySnapshotBuilder(redis, MagicMock())
    cached = RecoverySnapshotBuilder(redis, MagicMock(), queue_cache=worker._queue_cache)

    for candidate_id in (JOB, f"job:{JOB}", f"{JOB}:translate", f"job:{JOB}:translate:km"):
        assert await worker._cached_queue_contains(stage, candidate_id)
        assert await cached.queue_contains_item(stage, candidate_id)
        assert await uncached.queue_contains_item(stage, candidate_id)
        assert await queue_contains_item(redis, stage, candidate_id)
    for other_job in (f"{JOB}-other", f"job:{JOB}-other:translate"):
        assert not await worker._cached_queue_contains(stage, other_job)
        assert not await cached.queue_contains_item(stage, other_job)
        assert not await uncached.queue_contains_item(stage, other_job)
        assert not await queue_contains_item(redis, stage, other_job)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["final_concat", "publish"])
@pytest.mark.parametrize("queued_language", ["vi", "en", "th"])
async def test_final_queue_identity_preserves_own_language_lane(stage: str, queued_language: str) -> None:
    payload = json.dumps({"job_id": JOB, "item_id": JOB, "language": queued_language})
    redis = _ListRedis({queue_key(stage): [payload]})
    worker = _cache_worker(redis)
    await worker._refresh_queue_cache()
    uncached = RecoverySnapshotBuilder(redis, MagicMock())
    cached = RecoverySnapshotBuilder(redis, MagicMock(), queue_cache=worker._queue_cache)

    for language in ("vi", "en", "th"):
        lane = stage if language == "vi" else f"{stage}:{language}"
        expected = language == queued_language
        assert await worker._cached_queue_contains(lane, f"job:{JOB}") is expected
        assert await cached.queue_contains_item(lane, f"job:{JOB}") is expected
        assert await uncached.queue_contains_item(lane, f"job:{JOB}") is expected
        assert not await worker._cached_queue_contains(lane, f"{JOB}-other")


@pytest.mark.asyncio
async def test_translate_queue_identity_does_not_collapse_chunk_owned_ids() -> None:
    redis = _ListRedis({queue_key("translate"): [_item(f"{JOB}:chunk:41:translate")]})
    worker = _cache_worker(redis)
    await worker._refresh_queue_cache()
    assert not await worker._cached_queue_contains("translate", JOB)
    assert not await RecoverySnapshotBuilder(redis, MagicMock()).queue_contains_item("translate", JOB)
