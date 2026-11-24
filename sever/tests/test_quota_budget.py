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

    async def eval(self, script, numkeys, *args):
        key, profile_id = args[0], args[1]
        bucket = self.data.setdefault(key, {})
        if "quota:reserve v1" in script:
            per_day, cap, units = int(args[2]), int(args[3]), int(args[4])
            if bucket.get("exhausted") not in (None, "", "0"):
                return 0
            if int(bucket.get("uploads", 0)) >= per_day:
                return 0
            field = "ch:" + profile_id
            if int(bucket.get(field, 0)) >= cap:
                return 0
            bucket["uploads"] = int(bucket.get("uploads", 0)) + 1
            bucket[field] = int(bucket.get(field, 0)) + 1
            bucket["units"] = int(bucket.get("units", 0)) + units
            return 1
        if "quota:release v1" in script:
            units = int(args[2])
            for field, amount in (("uploads", 1), ("ch:" + profile_id, 1), ("units", units)):
                bucket[field] = max(0, int(bucket.get(field, 0)) - amount)
            return 1
        raise AssertionError("unexpected Lua script")


DAY = datetime(2026, 11, 13, 5, tzinfo=timezone.utc)


def test_upload_allowance_math(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_YT_UPLOADS_PER_DAY", "100")
    assert qb.uploads_per_day() == 100
    assert qb.channel_cap_uploads(4) == 25
    assert qb.channel_cap_uploads(7) == 15
    assert qb.channel_cap_uploads(1) == 100
    assert qb.channel_cap_uploads(200) == 1


@pytest.mark.asyncio
async def test_project_ceiling_stops_every_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_YT_UPLOADS_PER_DAY", "6")
    redis = FakeRedis()
    for _ in range(6):
        assert await qb.reserve(redis, "chan-a", channels=1, now=DAY) is True
    allowed, reason = await qb.can_upload(redis, "chan-a", channels=1, now=DAY)
    assert allowed is False
    assert "project already used 6/6" in reason
    # Another channel is blocked too: the project allowance is spent.
    allowed_b, _ = await qb.can_upload(redis, "chan-b", channels=1, now=DAY)
    assert allowed_b is False


@pytest.mark.asyncio
async def test_one_channel_cannot_take_the_whole_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_YT_UPLOADS_PER_DAY", "8")
    redis = FakeRedis()
    # 4 channels -> 2 uploads each even though the project allows 8.
    assert await qb.reserve(redis, "chan-a", channels=4, now=DAY) is True
    assert await qb.reserve(redis, "chan-a", channels=4, now=DAY) is True
    allowed, reason = await qb.can_upload(redis, "chan-a", channels=4, now=DAY)
    assert allowed is False
    assert "channel already used 2/2" in reason
    allowed_b, _ = await qb.can_upload(redis, "chan-b", channels=4, now=DAY)
    assert allowed_b is True


@pytest.mark.asyncio
async def test_release_returns_the_slice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_YT_UPLOADS_PER_DAY", "8")
    redis = FakeRedis()
    assert await qb.reserve(redis, "chan-a", channels=4, now=DAY) is True
    await qb.release(redis, "chan-a", now=DAY)
    assert await qb.used_uploads(redis, now=DAY) == 0
    assert await qb.channel_uploads(redis, "chan-a", now=DAY) == 0


@pytest.mark.asyncio
async def test_exhausted_flag_blocks_every_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_YT_UPLOADS_PER_DAY", "8")
    redis = FakeRedis()
    await qb.mark_exhausted(redis, now=DAY)
    allowed, reason = await qb.can_upload(redis, "chan-b", channels=4, now=DAY)
    assert allowed is False
    assert "exhausted" in reason


@pytest.mark.asyncio
async def test_seed_mirrors_the_console(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_YT_UPLOADS_PER_DAY", "100")
    redis = FakeRedis()
    await qb.seed(redis, uploads=20, units=98, now=DAY)
    assert await qb.used_uploads(redis, now=DAY) == 20
    assert await qb.used_units(redis, now=DAY) == 98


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
