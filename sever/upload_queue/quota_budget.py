"""Daily YouTube Data API budget, shared fairly across channels.

Quota is charged per Google Cloud project, not per channel: 10,000 units/day by
default and ``videos.insert`` costs 1,600, so the whole project can upload only
~6 videos a day. Without a cap one busy channel would eat the whole budget and
starve the others, so every channel gets an equal slice and the project total is
still a hard ceiling.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone

UNITS_INSERT = 1600
# videos.list + channels.list for one upload.
UNITS_READ = 2
_KEY_PREFIX = "sv2:yt:quota"
_KEY_TTL_SECONDS = 48 * 3600


def daily_budget() -> int:
    raw = os.environ.get("SEVER_YT_QUOTA_UNITS", "10000").strip()
    try:
        return max(UNITS_INSERT, int(raw))
    except (TypeError, ValueError):
        return 10000


def uploads_per_day(budget: int | None = None) -> int:
    # Escape hatch: the Cloud console shows 10,000 units/day but its usage
    # counter does not visibly charge inserts at 1,600 in this project, so the
    # real ceiling is set by the operator with SEVER_YT_UPLOADS_PER_DAY.
    override = os.environ.get("SEVER_YT_UPLOADS_PER_DAY", "").strip()
    if override:
        try:
            return max(1, int(override))
        except (TypeError, ValueError):
            pass
    return max(1, (budget or daily_budget()) // UNITS_INSERT)


def channel_cap_uploads(channels: int, budget: int | None = None) -> int:
    """Equal slice of the daily uploads, rounded up so nobody gets zero."""
    return max(1, math.ceil(uploads_per_day(budget) / max(1, channels)))


def _day(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


def _key(now: datetime | None = None) -> str:
    return "%s:%s" % (_KEY_PREFIX, _day(now))


def seconds_to_reset(now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    tomorrow = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60, int((tomorrow - current).total_seconds()))


async def used_units(redis, now: datetime | None = None) -> int:
    try:
        value = await redis.hget(_key(now), "total")
    except Exception:
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def channel_uploads(redis, profile_id: str, now: datetime | None = None) -> int:
    try:
        value = await redis.hget(_key(now), "ch:" + profile_id)
    except Exception:
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def exhausted(redis, now: datetime | None = None) -> bool:
    try:
        return bool(await redis.hget(_key(now), "exhausted"))
    except Exception:
        return False


async def can_upload(redis, profile_id: str, channels: int, now: datetime | None = None) -> tuple[bool, str]:
    """Return (allowed, reason) for one more insert by this channel."""
    if await exhausted(redis, now):
        return False, "quota exhausted for today"
    budget = daily_budget()
    total = await used_units(redis, now)
    if total + UNITS_INSERT > budget:
        return False, "project quota used %d/%d units" % (total, budget)
    cap = channel_cap_uploads(channels, budget)
    per_channel = await channel_uploads(redis, profile_id, now)
    if per_channel >= cap:
        return False, "channel already used %d/%d uploads today" % (per_channel, cap)
    return True, ""


async def reserve(redis, profile_id: str, channels: int, now: datetime | None = None) -> bool:
    """Charge one insert before the network call; caller releases on failure."""
    allowed, _ = await can_upload(redis, profile_id, channels=channels, now=now)
    if not allowed:
        return False
    key = _key(now)
    try:
        await redis.hincrby(key, "total", UNITS_INSERT + UNITS_READ)
        await redis.hincrby(key, "ch:" + profile_id, 1)
        await redis.expire(key, _KEY_TTL_SECONDS)
    except Exception:
        # Redis trouble must not stop uploads: the quota window is a policy,
        # and Google still enforces the real limit server-side.
        return True
    return True


async def release(redis, profile_id: str, now: datetime | None = None) -> None:
    """Give back a reservation whose insert never happened."""
    key = _key(now)
    try:
        total = int(await redis.hget(key, "total") or 0)
        await redis.hset(key, "total", max(0, total - (UNITS_INSERT + UNITS_READ)))
        per_channel = int(await redis.hget(key, "ch:" + profile_id) or 0)
        await redis.hset(key, "ch:" + profile_id, max(0, per_channel - 1))
    except Exception:
        return


async def mark_exhausted(redis, now: datetime | None = None) -> None:
    key = _key(now)
    try:
        await redis.hset(key, mapping={"exhausted": "1", "total": daily_budget()})
        await redis.expire(key, _KEY_TTL_SECONDS)
    except Exception:
        return
