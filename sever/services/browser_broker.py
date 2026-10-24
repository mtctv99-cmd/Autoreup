"""Single owner for browser profile lifecycle.

Phase 1 of the stabilisation plan. This module is the only place allowed to
decide whether a profile is in use, to take the profile lease, and to restore a
cookie DB. Workers and uploaders will call it instead of probing ports,
`SingletonLock` files or Redis mirrors on their own.

The rules here are deliberately pure so they can be unit-tested without a
browser:

* liveness is tri-state — an unreadable process table is ``UNKNOWN`` and must
  never authorise a kill or a cookie overwrite;
* ownership is proven by the real ``--user-data-dir`` in the process command
  line and a start time no older than the lease, so a recycled PID cannot
  adopt a profile;
* the lease carries a fencing token, so a stale owner cannot release or renew
  somebody else's session;
* a cookie DB is restored only when it is provably dead (missing or torn) and
  nobody owns the profile.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any


class Liveness(str, Enum):
    LIVE = "live"
    DEAD = "dead"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProcessInfo:
    """The parts of a process this module needs, from psutil or /proc."""

    pid: int
    cmdline: str
    create_time: float


@dataclass(frozen=True)
class Lease:
    profile_id: str
    token: str
    owner: str
    acquired_at: float
    ttl: int
    interactive: bool = False

    @property
    def key(self) -> str:
        return lease_key(self.profile_id)


def lease_key(profile_id: str) -> str:
    return f"sv2:profiles:browser:{profile_id}:owner_lease"


def profile_liveness(
    profile_path: Path,
    process: ProcessInfo | None,
    *,
    acquired_at: float = 0.0,
    lookup_failed: bool = False,
) -> Liveness:
    """Decide whether *process* owns *profile_path*.

    ``lookup_failed`` means the process table could not be read at all; that is
    UNKNOWN, not DEAD, because acting on it would kill a live browser.
    """
    if lookup_failed:
        return Liveness.UNKNOWN
    if process is None:
        return Liveness.DEAD
    try:
        real_profile = os.path.realpath(profile_path)
    except OSError:
        return Liveness.UNKNOWN
    command = process.cmdline or ""
    if not any(
        f"--user-data-dir={candidate}" in command
        for candidate in {real_profile, os.path.normpath(str(profile_path))}
    ):
        return Liveness.DEAD
    if acquired_at and process.create_time + 1.0 < acquired_at:
        # PID was recycled: the running process cannot be the one we leased.
        return Liveness.DEAD
    return Liveness.LIVE


def restore_allowed(
    profile_path: Path,
    owner: Liveness,
    *,
    wal_active: bool,
    min_live_bytes: int = 1024,
) -> bool:
    """True only when replacing ``Cookies`` cannot destroy a live session."""
    if owner is not Liveness.DEAD:
        return False
    if wal_active:
        return False
    cookie_db = profile_path / "Default" / "Cookies"
    try:
        if not cookie_db.exists():
            return True
        return cookie_db.stat().st_size < min_live_bytes
    except OSError:
        return False


async def acquire(
    redis: Any,
    profile_id: str,
    owner: str,
    *,
    ttl: int = 1800,
    interactive: bool = False,
) -> Lease | None:
    """Take the profile lease, or None when somebody else holds it."""
    token = uuid.uuid4().hex
    acquired = await redis.set(
        lease_key(profile_id),
        token,
        nx=True,
        ex=ttl,
    )
    if not acquired:
        return None
    return Lease(
        profile_id=profile_id,
        token=token,
        owner=owner,
        acquired_at=time.time(),
        ttl=ttl,
        interactive=interactive,
    )


_RENEW_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def renew(redis: Any, lease: Lease, *, ttl: int | None = None) -> bool:
    """Extend the lease only if this token still owns it."""
    return bool(await redis.eval(_RENEW_SCRIPT, 1, lease.key, lease.token, int(ttl or lease.ttl)))


async def release(redis: Any, lease: Lease) -> bool:
    """Drop the lease only if this token still owns it."""
    return bool(await redis.eval(_RELEASE_SCRIPT, 1, lease.key, lease.token))
