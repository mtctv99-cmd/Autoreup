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


@pytest.mark.asyncio
async def test_queue_contains_item_matches_language_suffix() -> None:
    redis = _redis()
    assert await queue_contains_item(redis, "overlay_chunk", f"job:{JOB}:chunk:41") is True
    assert await queue_contains_item(redis, "overlay_chunk", f"job:{JOB}:chunk:4") is False
    assert await queue_contains_item(redis, "overlay_chunk", f"job:{JOB}:chunk:42") is False


@pytest.mark.asyncio
async def test_recovery_worker_cache_normalizes_language_suffix() -> None:
    worker = RecoveryWorker(redis=_redis(), blackboard=MagicMock(), event_emitter=MagicMock())
    await worker._refresh_queue_cache()
    assert await worker._cached_queue_contains("overlay_chunk", f"job:{JOB}:chunk:41") is True
    assert await worker._cached_queue_contains("overlay_chunk", f"job:{JOB}:chunk:4") is False


@pytest.mark.asyncio
async def test_snapshot_queue_lookup_matches_language_suffix() -> None:
    builder = RecoverySnapshotBuilder(_redis(), MagicMock())
    assert await builder.queue_contains_item("overlay_chunk", f"job:{JOB}:chunk:41") is True
    assert await builder.queue_contains_item("overlay_chunk", f"job:{JOB}:chunk:4") is False
