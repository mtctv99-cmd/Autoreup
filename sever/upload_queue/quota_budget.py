"""Daily YouTube API budget, shared fairly across channels.

The Cloud console meters uploads separately from unit cost:
  - "Video Uploads per day" = 100 (project-wide)   <- the real upload ceiling
  - "Queries per day"       = 10,000 units         <- read calls only
So a channel that uploads nonstop would eat the whole upload allowance, and
every channel gets an equal slice of it. Read units are tracked only as
information; a 403 quotaExceeded from Google is still the hard stop.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone

from sever.core.lua_scripts import LUA_QUOTA_RELEASE, LUA_QUOTA_RESERVE

# Google's console does NOT meter uploads in the "Queries per day" counter
# (10 uploads used 98 units), so only the read calls are counted here.
UNITS_READ = 2  # videos.list + channels.list per upload
_KEY_PREFIX = "sv2:yt:quota"
_KEY_TTL_SECONDS = 48 * 3600


def uploads_per_day() -> int:
    raw = os.environ.get("SEVER_YT_UPLOADS_PER_DAY", "100").strip()
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 100


def channel_cap_uploads(channels: int, per_day: int | None = None) -> int:
    """Equal slice of the daily upload allowance, rounded up so nobody gets zero."""
    return max(1, math.ceil((per_day or uploads_per_day()) / max(1, channels)))


def units_per_day() -> int:
    raw = os.environ.get("SEVER_YT_QUOTA_UNITS", "10000").strip()
    try:
        return max(UNITS_READ, int(raw))
    except (TypeError, ValueError):
        return 10000


def _day(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


def _key(now: datetime | None = None) -> str:
    return "%s:%s" % (_KEY_PREFIX, _day(now))


def seconds_to_reset(now: datetime | None = None) -> int:
    """Quota windows roll over at midnight US-Pacific; approximate with UTC+8."""
    current = now or datetime.now(timezone.utc)
    pacific = current - timedelta(hours=8)
    tomorrow = (pacific + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60, int((tomorrow + timedelta(hours=8) - current).total_seconds()))


async def _hget_int(redis, field: str, now: datetime | None = None) -> int:
    try:
        value = await redis.hget(_key(now), field)
    except Exception:
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def used_uploads(redis, now: datetime | None = None) -> int:
    return await _hget_int(redis, "uploads", now)


async def used_units(redis, now: datetime | None = None) -> int:
    return await _hget_int(redis, "units", now)


async def channel_uploads(redis, profile_id: str, now: datetime | None = None) -> int:
    return await _hget_int(redis, "ch:" + profile_id, now)


async def exhausted(redis, now: datetime | None = None) -> bool:
    try:
        return bool(await redis.hget(_key(now), "exhausted"))
    except Exception:
        return False


async def can_upload(redis, profile_id: str, channels: int, now: datetime | None = None) -> tuple[bool, str]:
    """Return (allowed, reason) for one more upload by this channel."""
    if await exhausted(redis, now):
        return False, "quota exhausted for today"
    per_day = uploads_per_day()
    total = await used_uploads(redis, now)
    if total >= per_day:
        return False, "project already used %d/%d uploads today" % (total, per_day)
    cap = channel_cap_uploads(channels, per_day)
    per_channel = await channel_uploads(redis, profile_id, now)
    if per_channel >= cap:
        return False, "channel already used %d/%d uploads today" % (per_channel, cap)
    return True, ""


async def reserve(redis, profile_id: str, channels: int, now: datetime | None = None) -> bool:
    """Charge one upload before the network call; caller releases on failure.

    The ceiling check and the increments run inside one Lua script: two
    channels racing for the last allowance cannot both succeed.
    """
    per_day = uploads_per_day()
    cap = channel_cap_uploads(channels, per_day)
    try:
        charged = await redis.eval(
            LUA_QUOTA_RESERVE,
            1,
            _key(now),
            profile_id,
            str(per_day),
            str(cap),
            str(UNITS_READ),
            str(_KEY_TTL_SECONDS),
        )
    except Exception:
        # Redis trouble must not stop uploads: Google still enforces the limit.
        return True
    return bool(charged)


async def release(redis, profile_id: str, now: datetime | None = None) -> None:
    """Give back a reservation whose upload never happened (atomic, floor 0)."""
    try:
        await redis.eval(LUA_QUOTA_RELEASE, 1, _key(now), profile_id, str(UNITS_READ))
    except Exception:
        return


async def mark_exhausted(redis, now: datetime | None = None) -> None:
    key = _key(now)
    try:
        await redis.hset(key, mapping={"exhausted": "1", "uploads": uploads_per_day()})
        await redis.expire(key, _KEY_TTL_SECONDS)
    except Exception:
        return


async def seed(redis, uploads: int, units: int = 0, now: datetime | None = None) -> None:
    """Mirror the console counters (the console is Google's own meter)."""
    key = _key(now)
    try:
        await redis.hset(key, mapping={"uploads": max(0, uploads), "units": max(0, units)})
        await redis.expire(key, _KEY_TTL_SECONDS)
    except Exception:
        return
