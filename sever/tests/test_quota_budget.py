from __future__ import annotations

from datetime import datetime, timezone

import pytest

from sever.upload_queue import quota_budget as qb


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, int | str]] = {}

    async def hget(self, key, field):
        return self.data.get(key, {}).get(field)

    async def hset(self, key, field=None, value=None, mapping=None):
        bucket = self.data.setdefault(key, {})
        if mapping:
            bucket.update(mapping)
        else:
            bucket[field] = value

    async def hincrby(self, key, field, amount):
        bucket = self.data.setdefault(key, {})
        bucket[field] = int(bucket.get(field, 0)) + amount
        return bucket[field]

    async def expire(self, key, seconds):
        return True


def test_upload_budget_math() -> None:
    assert qb.uploads_per_day(10000) == 6
    assert qb.channel_cap_uploads(4, 10000) == 2
    assert qb.channel_cap_uploads(7, 10000) == 1
    assert qb.channel_cap_uploads(2, 10000) == 3
    assert qb.channel_cap_uploads(40, 10000) == 1


@pytest.mark.asyncio
async def test_project_budget_is_a_hard_ceiling() -> None:
    redis = FakeRedis()
    day = datetime(2026, 11, 13, 5, tzinfo=timezone.utc)
    for _ in range(6):
        assert await qb.reserve(redis, "chan-a", channels=1, now=day) is True
    allowed, reason = await qb.can_upload(redis, "chan-a", channels=1, now=day)
    assert allowed is False
    assert "project quota" in reason


@pytest.mark.asyncio
async def test_one_channel_cannot_take_the_whole_budget() -> None:
    redis = FakeRedis()
    day = datetime(2026, 11, 13, 5, tzinfo=timezone.utc)
    # 4 channels -> cap of 2 uploads each, even though the project allows 6.
    assert await qb.reserve(redis, "chan-a", channels=4, now=day) is True
    assert await qb.reserve(redis, "chan-a", channels=4, now=day) is True
    allowed, reason = await qb.can_upload(redis, "chan-a", channels=4, now=day)
    assert allowed is False
    assert "channel already used" in reason
    # Another channel still has its own slice.
    allowed_b, _ = await qb.can_upload(redis, "chan-b", channels=4, now=day)
    assert allowed_b is True


@pytest.mark.asyncio
async def test_release_returns_the_slice() -> None:
    redis = FakeRedis()
    day = datetime(2026, 11, 13, 5, tzinfo=timezone.utc)
    assert await qb.reserve(redis, "chan-a", channels=4, now=day) is True
    await qb.release(redis, "chan-a", now=day)
    assert await qb.used_units(redis, now=day) == 0
    assert await qb.channel_uploads(redis, "chan-a", now=day) == 0


@pytest.mark.asyncio
async def test_exhausted_flag_blocks_every_channel() -> None:
    redis = FakeRedis()
    day = datetime(2026, 11, 13, 5, tzinfo=timezone.utc)
    await qb.mark_exhausted(redis, now=day)
    allowed, reason = await qb.can_upload(redis, "chan-b", channels=4, now=day)
    assert allowed is False
    assert "exhausted" in reason


@pytest.mark.asyncio
async def test_redis_failure_does_not_block_uploads() -> None:
    class Broken:
        async def hget(self, *a, **k):
            raise RuntimeError("redis down")

        async def hincrby(self, *a, **k):
            raise RuntimeError("redis down")

        async def expire(self, *a, **k):
            raise RuntimeError("redis down")

    allowed, _ = await qb.can_upload(Broken(), "chan-a", channels=4)
    assert allowed is True
    assert await qb.reserve(Broken(), "chan-a", channels=4) is True
