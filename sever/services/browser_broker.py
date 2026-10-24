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
import re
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
    # Chrome is launched with whatever path the caller had (prod uses a
    # relative "data/browser_profiles/<id>" while the broker gets an absolute
    # one), so resolve every --user-data-dir against the shared cwd.
    raw_paths = re.findall(r"--user-data-dir=(\S+)", command)
    if not raw_paths:
        return Liveness.DEAD

    def _owns(raw: str) -> bool:
        for candidate in (raw, os.path.join(os.getcwd(), raw)):
            try:
                if os.path.realpath(candidate) == real_profile:
                    return True
            except OSError:
                continue
        return False

    if not any(_owns(raw) for raw in raw_paths):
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


def scan_owned_processes(
    profiles_root: Path,
    *,
    name_filter: tuple[str, ...] = ("chrome", "chromium"),
) -> dict[str, ProcessInfo]:
    """Map ``profile_id -> main browser process`` for browsers under *profiles_root*.

    Chromium child processes repeat the same ``--user-data-dir`` flag, so the
    oldest start time wins: that is the process that owns the profile lock.
    """
    import psutil

    try:
        root = os.path.realpath(profiles_root)
    except OSError:
        return {}
    pattern = re.compile(r"--user-data-dir=(\S+)")
    owners: dict[str, ProcessInfo] = {}
    try:
        iterator = psutil.process_iter(["pid", "name", "cmdline", "create_time"])
    except Exception:
        return {}
    for proc in iterator:
        try:
            info = proc.info
            name = str(info.get("name") or "").lower()
            if not any(hint in name for hint in name_filter):
                continue
            cmd = " ".join(info.get("cmdline") or [])
            match = pattern.search(cmd)
            if not match:
                continue
            profile_dir = os.path.realpath(match.group(1))
            if not profile_dir.startswith(root + os.sep):
                continue
            profile_id = os.path.basename(profile_dir)
            started = float(info.get("create_time") or 0.0)
            current = owners.get(profile_id)
            if current is None or started < current.create_time:
                owners[profile_id] = ProcessInfo(pid=int(info["pid"]), cmdline=cmd, create_time=started)
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
            continue
    return owners


def cleanup_stale_locks(profile_path: Path) -> list[str]:
    """Remove Chromium ``Singleton*`` leftovers; call only when nobody is LIVE."""
    removed: list[str] = []
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        target = profile_path / name
        try:
            if target.exists() or target.is_symlink():
                os.remove(target)
                removed.append(name)
        except OSError:
            continue
    return removed


def stop_process(pid: int, *, timeout: float = 10.0) -> Liveness:
    """Stop *pid* and wait for it to die. Returns DEAD only when proven."""
    import psutil

    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return Liveness.DEAD
    except Exception:
        return Liveness.UNKNOWN
    try:
        for child in proc.children(recursive=True):
            try:
                child.terminate()
            except Exception:
                continue
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
            return Liveness.DEAD
        except psutil.TimeoutExpired:
            pass
        for child in proc.children(recursive=True):
            try:
                child.kill()
            except Exception:
                continue
        proc.kill()
        proc.wait(timeout=5)
        return Liveness.DEAD
    except psutil.NoSuchProcess:
        return Liveness.DEAD
    except Exception:
        return Liveness.UNKNOWN


async def reconcile(
    redis: Any,
    profiles_root: Path,
    *,
    mode: str = "shadow",
    ttl: int = 1800,
    name_filter: tuple[str, ...] = ("chrome", "chromium"),
) -> dict[str, int]:
    """Heal the profile table: report/kill orphans, drop stale leases.

    ``mode="shadow"`` only logs (the caller records the actions);
    ``mode="on"`` kills a browser that holds a profile without a lease.
    UNKNOWN liveness is never acted on.
    """
    actions = {"orphans": 0, "killed": 0, "stale_leases": 0, "unknown": 0}
    try:
        dirs = [p for p in Path(profiles_root).iterdir() if p.is_dir()]
    except OSError:
        return actions
    owners = scan_owned_processes(profiles_root, name_filter=name_filter)
    root = Path(profiles_root)
    for profile_dir in dirs:
        profile_id = profile_dir.name
        proc = owners.get(profile_id)
        try:
            raw_lease = await redis.get(lease_key(profile_id))
        except Exception:
            raw_lease = None
        liveness = profile_liveness(root / profile_id, proc)
        if liveness is Liveness.UNKNOWN:
            actions["unknown"] += 1
            continue
        if liveness is Liveness.LIVE and not raw_lease:
            actions["orphans"] += 1
            if mode == "on" and proc is not None:
                if stop_process(proc.pid) is Liveness.DEAD:
                    actions["killed"] += 1
                    cleanup_stale_locks(profile_dir)
        elif liveness is Liveness.DEAD and raw_lease:
            try:
                await redis.delete(lease_key(profile_id))
                actions["stale_leases"] += 1
            except Exception:
                pass
    return actions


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
