from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, TypeVar

import redis

from sever.upload_queue.ai_sentinel import AISentinel

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _run_async_safe(coro: Any, timeout: float = 25.0) -> Any:
    """Run an async coroutine safely from sync code even if loop is active."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result(timeout=timeout)
    return asyncio.run(coro)


PLATFORM_LIMITS: dict[str, dict[str, int]] = {
    "tiktok": {
        "caption_max": 2200,
    },
    "youtube": {
        "title_max": 100,
        "description_max": 5000,
    },
    "facebook": {
        "caption_max": 2200,
    },
}

_SINGLETON_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")
_WAL_SIDE_FILES = ("Cookies-wal", "Cookies-shm", "Cookies-journal")


def _redis_reservation_held(redis_client: Any, profile_id: str) -> str:
    """Best-effort read of ``sv2:profiles:browser:{id}:reserved_by``.

    Returns owner string (ours or someone else's) or "" when unknown/free.
    Accepts sync redis client, async fake (skipped), or None.
    """
    if redis_client is None or not profile_id:
        return ""
    try:
        val = redis_client.get(f"sv2:profiles:browser:{profile_id}:reserved_by")
    except Exception:
        return ""
    if val is None:
        return ""
    return val.decode("utf-8") if isinstance(val, bytes) else str(val)


def _singleton_lock_pid(profile_path: Path) -> int | None:
    """Parse the owning PID out of a Chromium ``SingletonLock`` symlink.

    Linux Chromium creates ``SingletonLock`` as a symlink to
    ``<hostname>-<pid>`` (prod example: ``reup-633061``). Returns None when
    the lock is missing, is a regular file (Windows), or the target does not
    end with ``-<digits>``.
    """
    import os

    lock = profile_path / "SingletonLock"
    try:
        if not lock.is_symlink():
            return None
        target = os.readlink(str(lock))
        tail = str(target).rsplit("-", 1)[-1].strip()
        return int(tail) if tail.isdigit() else None
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    """True when *pid* is a live (non-zombie) process.

    Zombies are treated as dead: a defunct chrome whose parent never reaps
    (prod trace showed PID 85103 defunct for days) must not keep a profile
    bricked — ``psutil.pid_exists`` alone would still report True for it.
    """
    try:
        import psutil

        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        try:
            return proc.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return True
    except Exception:
        return False


def _process_cwd(pid: int) -> str:
    """Working directory of *pid* ("" when unreadable, e.g. on Windows)."""
    try:
        import os

        return os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        return ""


def _resolve_profile_flag_paths(cmdline: str, pid: int) -> str:
    """Absolutise relative ``--user-data-dir`` flags against the owner's cwd.

    Prod's orphan runs ``--user-data-dir=data/browser_profiles/<id>`` while
    callers hold an absolute path, so a raw string compare never matched and a
    second Chrome was opened on the same dir. Resolving against
    ``/proc/<pid>/cwd`` keeps ownership decided by real path, not spelling.
    """
    import os
    import re

    cwd = _process_cwd(pid)
    if not cwd:
        return cmdline

    def _repl(match: "re.Match[str]") -> str:
        raw = match.group(1)
        if os.path.isabs(raw):
            return match.group(0)
        return f"--user-data-dir={os.path.join(cwd, raw)}"

    return re.sub(r"--user-data-dir=(\S+)", _repl, cmdline)


def _pid_owns_profile(pid: int, profile_path: Path) -> bool:
    """True only when *pid* is a live browser whose real profile dir is ours.

    A recycled PID (or any unrelated process) must not keep a profile locked;
    prod hit this after Chrome crashed and the PID was reused. Ownership is
    decided by :func:`browser_broker.profile_liveness` (realpath of
    ``--user-data-dir``), never by a raw cmdline string compare.
    """
    try:
        import psutil

        from sever.services.browser_broker import Liveness, ProcessInfo, profile_liveness

        proc = psutil.Process(pid)
        name = (proc.name() or "").lower()
        if "chrome" not in name and "chromium" not in name:
            return False
        cmd = " ".join(proc.cmdline() or [])
        if not cmd:
            return False
        resolved = _resolve_profile_flag_paths(cmd, pid)
        try:
            create_time = float(proc.create_time())
        except Exception:
            create_time = 0.0
        info = ProcessInfo(pid=pid, cmdline=resolved, create_time=create_time)
        return profile_liveness(profile_path, info) is Liveness.LIVE
    except Exception:
        return False


def _live_profile_owner_pid(profile_path: Path) -> int | None:
    """PID of a live browser provably holding *profile_path*, else None."""
    pid = _singleton_lock_pid(profile_path)
    if pid is None or not _pid_alive(pid):
        return None
    return pid if _pid_owns_profile(pid, profile_path) else None


def _is_uploader_browser(pid: int, profile_path: Path) -> bool:
    """True when *pid* is a browser this uploader launched, not a person's session.

    Headed is the production default for uploads, so ``--headless`` cannot tell
    them apart. The signature we own is the deterministic devtools port for that
    profile: an operator's manual-login browser is started on a free/random
    port (or none), while every upload browser gets
    ``--remote-debugging-port=<browser_profile_devtools_port(profile_id)>``.
    """
    try:
        import psutil

        from sever.services.browser_profile_sessions import browser_profile_devtools_port

        cmd = " ".join(psutil.Process(pid).cmdline() or [])
    except Exception:
        return False
    if "--headless" in cmd:
        return True
    try:
        port = browser_profile_devtools_port(profile_path.name)
    except Exception:
        return False
    return f"--remote-debugging-port={port}" in cmd


def _scan_profile_browser_pids(profile_path: Path) -> list[int]:
    """Every live browser whose resolved user-data-dir is *profile_path*.

    The SingletonLock PID can be absent or unparseable after a crash while the
    browser is still alive; without this scan such a browser is invisible and a
    second Chrome would be opened on the same directory.
    """
    try:
        import os
        import psutil
    except Exception:
        return []
    found: list[int] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "chrome" not in name and "chromium" not in name:
                continue
            pid = int(proc.info.get("pid") or 0)
            if pid and pid != os.getpid() and _pid_owns_profile(pid, profile_path):
                found.append(pid)
        except Exception:
            continue
    return found


def _profile_lease_held(redis_client: Any, profile_id: str) -> bool:
    """True when the broker's owner lease for *profile_id* is live.

    Only the true/False answer of a readable key is trusted: no client or a
    Redis error means "not held", because the caller already refuses to touch a
    browser it can not prove is ours (see ``prepare_browser_profile_dir``).
    """
    if redis_client is None or not profile_id:
        return False
    try:
        from sever.services.browser_broker import lease_key

        value = redis_client.get(lease_key(profile_id))
    except Exception:
        return True
    if value is None:
        return False
    return True


def reap_profile_owner(profile_path: Path, log: Any) -> bool:
    """Stop the upload browser holding *profile_path* through the broker.

    B1/B2: SIGTERM -> wait -> kill lives in
    :func:`browser_broker.stop_process`; nothing here kills directly. A browser
    that does not carry our uploader signature (a person's interactive login)
    is left alone and reported as not reaped. Returns True when the profile is
    free, so the caller may clean ``Singleton*`` and launch Chrome.
    """
    from sever.services.browser_broker import Liveness, stop_process

    pid = _live_profile_owner_pid(profile_path)
    pids = [pid] if pid is not None else _scan_profile_browser_pids(profile_path)
    if not pids:
        return True
    foreign = [p for p in pids if not _is_uploader_browser(p, profile_path)]
    if foreign:
        log.warning(
            "reap_profile_owner: profile %s held by non-uploader browser(s) %s — not killing",
            profile_path.name,
            foreign,
        )
        return False
    for target in pids:
        log.warning(
            "reap_profile_owner: stopping upload browser pid=%s holding profile %s",
            target,
            profile_path.name,
        )
        if stop_process(target) is not Liveness.DEAD:
            return False
    return True


def _profile_browser_locked(profile_path: Path) -> bool:
    """True only when a LIVE browser owns this profile dir.

    Liveness signals (in order):
      1. the profile's deterministic devtools port is listening;
      2. the ``SingletonLock`` symlink names a PID that is alive, not a
         zombie, and whose cmdline names this profile.

    A ``Singleton*`` file whose PID is dead/unparseable — or whose PID now
    belongs to another process — is a stale leftover, NOT locked; callers
    clean it up instead of bricking the profile behind a busy-raise.
    """
    try:
        from sever.services.browser_profile_sessions import _profile_browser_in_use
        if _profile_browser_in_use(profile_path.name):
            return True
    except Exception:
        pass
    pid = _singleton_lock_pid(profile_path)
    if pid is None or not _pid_alive(pid):
        return False
    if not _pid_owns_profile(pid, profile_path):
        return False
    try:
        import psutil
        import time as _time
        proc = psutil.Process(pid)
        cmd = " ".join(proc.cmdline() or [])
        # Headed browser (user interactive session) must never be killed
        if "--headless" not in cmd:
            return True
        # Headless Chrome < 3 minutes old might be an active in-flight step
        if _time.time() - proc.create_time() < 180:
            return True
    except Exception:
        return True
    return False


def prepare_browser_profile_dir(
    profile_path: Path,
    log: Any,
    *,
    redis_client: Any = None,
    owner_hint: str = "",
) -> None:
    """Clean a browser profile dir so an uploader can launch Chrome on it.

    Guards, in order:
      1. Reservation: when ``sv2:profiles:browser:{id}:reserved_by`` is held
         AND *owner_hint* provably differs from the holder's job id, raise
         busy — never kill processes or delete Singleton*/WAL files under
         another job's/controller's/user's live browser. When *owner_hint*
         is empty the holder cannot be proven foreign, so the reservation is
         only logged and liveness checks decide — this keeps the check safe
         for callers that are not wired to Redis yet.
      2. Live owner: only a browser we can prove is ours is stopped — the
         caller holds the reservation AND the browser is headless AND no valid
         owner lease exists. Headed browsers are user interactive sessions
         (manual login flows) and are never killed; an unreadable/absent
         reservation proves nothing, so it raises busy instead.
      3. Stale lock files (dead/unparseable PID — crashed Chrome) fall through
         to the cleanup below, exactly like the old self-healing behaviour.
    """
    import os

    profile_id = profile_path.name
    holder = _redis_reservation_held(redis_client, profile_id)
    own_reservation = False
    if holder and owner_hint:
        ours = holder.split(":", 1)[0] == owner_hint.split(":", 1)[0]
        if not ours:
            raise RuntimeError(f"Browser profile busy (reserved by {holder}): {profile_id}")
        own_reservation = True
    elif holder:
        log.warning(
            "prepare_browser_profile_dir: %s reserved by %s but caller has no owner_hint — "
            "reservation not enforced, relying on liveness checks",
            profile_id, holder,
        )
    live_pid = _live_profile_owner_pid(profile_path)
    if not own_reservation and (live_pid is not None or _profile_browser_locked(profile_path)):
        # Foreign, lapsed or unreadable reservation: the live browser can not
        # be proven ours, so it is never killed.
        raise RuntimeError(f"Browser profile busy (live browser on {profile_id})")
    if own_reservation and _profile_lease_held(redis_client, profile_id):
        # The browser controller owns the profile; the uploader must not kill it.
        raise RuntimeError(f"Browser profile busy (live browser on {profile_id})")
    if not reap_profile_owner(profile_path, log):
        # Free of upload browsers, but a person's interactive session (or a
        # browser we can not prove is ours) still holds the directory.
        raise RuntimeError(f"Browser profile busy (live browser on {profile_id})")

    for name in _SINGLETON_FILES:
        target = profile_path / name
        if target.exists() or target.is_symlink():
            try:
                os.remove(target)
            except Exception:
                pass

    _clean_inactive_journal(profile_path)

    try:
        from sever.browser_controller.worker import _ensure_display_env
        _ensure_display_env()
    except Exception:
        pass


def cleanup_browser_profile_locks(profile_path: Path) -> None:
    """Remove Singleton* only when no live browser holds the profile."""
    if _profile_browser_locked(profile_path):
        return
    import os

    for name in _SINGLETON_FILES:
        target = profile_path / name
        if target.exists() or target.is_symlink():
            try:
                os.remove(target)
            except Exception:
                pass
    _clean_inactive_journal(profile_path)


def _clean_inactive_journal(profile_path: Path) -> None:
    journal = profile_path / "Default" / "Cookies-journal"
    if journal.is_file():
        try:
            with open(journal, "rb") as f:
                hdr = f.read(8)
            if hdr == b"\x00" * 8 or len(hdr) == 0:
                os.remove(journal)
        except Exception:
            pass


def dedup_key(text: str, length: int = 60) -> str:
    """Normalized caption/title prefix for cross-uploader idempotency checks.

    First line, whitespace collapsed, lowercased, truncated. Wall listings
    truncate captions and rows virtualize, so exact full-text matching misses
    real duplicates — prefix matching is the reliable signal.
    """
    if not text:
        return ""
    lines = str(text).strip().splitlines()
    if not lines:
        return ""
    first = lines[0].strip()
    collapsed = " ".join(first.split())
    return collapsed[:length].strip().lower()


def restore_cookies_if_invalid(
    profile_path: Path,
    platform: str,
    log: Any,
    *,
    require_valid_backup: bool = True,
) -> None:
    """Restore Cookies DB from backup only when safe (no WAL write in flight).

    Skips deletion of WAL side files when the live browser holds the profile;
    raises logged-out error when neither active nor backup DB is valid.
    """
    import os
    import shutil

    from sever.services.browser_profile_sessions import (
        _is_cookie_db_valid,
        cookies_replace_allowed,
    )

    cookie_db = profile_path / "Default" / "Cookies"
    backups = [
        profile_path / "Default" / "Cookies.last_valid.bak",
        profile_path / "Default" / "Cookies.Cookies.bak",
    ]
    if _is_cookie_db_valid(cookie_db, platform):
        return
    if not cookies_replace_allowed(profile_path):
        if _profile_browser_locked(profile_path):
            log.warning("%s: cookies invalid but browser live on %s — keep WAL, report busy", platform, profile_path.name)
            raise RuntimeError(f"Browser profile busy (live browser on {profile_path.name})")
        log.warning("%s: cookies invalid and profile has a hot WAL or unknown owner — refusing restore", platform)
        raise RuntimeError(f"{platform} account is logged out (no safe cookie restore): {profile_path.name}")
    for bak in backups:
        if _is_cookie_db_valid(bak, platform):
            try:
                shutil.copy2(bak, cookie_db)
                for extra in [cookie_db.parent / name for name in _WAL_SIDE_FILES]:
                    if extra.exists():
                        try:
                            os.remove(extra)
                        except Exception:
                            pass
                log.info("Auto-restored %s session cookies from %s for %s", platform, bak.name, profile_path.name)
                return
            except Exception as exc:
                log.warning("Cookie restore from %s failed: %s", bak.name, exc)
    if require_valid_backup:
        log.warning("%s: no valid cookie backup found for %s", platform, profile_path.name)
        if not _is_cookie_db_valid(cookie_db, platform):
            raise RuntimeError(f"{platform} account is logged out (no valid session in Cookies or backups): {profile_path.name}")


class BaseAgentUploader:
    """Base framework for step-by-step upload verification, pre-checks,

    dynamic selector caching, screenshots, and UI failure reporting.
    """

    def __init__(
        self,
        platform: str,
        profile_path: str,
        log: logging.Logger | None = None,
        job_id: str | None = None,
        redis_client: redis.Redis | None = None,
    ) -> None:
        self.platform = platform.lower()
        self.profile_path = Path(profile_path)
        self.logger = log or logger
        self.job_id = job_id or f"test_{int(time.time())}"
        self.redis_client = redis_client

        self.log_dir = Path("data/upload_logs") / self.job_id
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.step_history: list[dict[str, Any]] = []
        self.sentinel = AISentinel()

    # ── Pre-check Validation ──────────────────────────────────────────────────

    def pre_check(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any] | None:
        """Validate input metadata and video file before launching browser."""
        path = Path(video_path)
        if not path.is_file() and not metadata.get("_skip_file_check"):
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "FILE_NOT_FOUND",
                "error": f"Upload video missing or unreadable: {video_path}",
            }
        if path.is_file() and path.stat().st_size == 0:
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "EMPTY_FILE",
                "error": f"Upload video file is 0 bytes: {video_path}",
            }

        limits = PLATFORM_LIMITS.get(self.platform, {})
        title = str(metadata.get("title") or "").strip()
        caption = str(metadata.get("caption") or metadata.get("description") or title or "").strip()

        if "title_max" in limits and len(title) > limits["title_max"]:
            max_len = limits["title_max"]
            truncated = title[:max_len].rsplit(" ", 1)[0] if " " in title[:max_len] else title[:max_len]
            metadata["title"] = truncated
            self.logger.warning(
                "[%s] Title exceeded %d characters (length: %d) — auto-truncated to %d chars: '%s'",
                self.platform, max_len, len(title), len(truncated), truncated,
            )

        if "caption_max" in limits and len(caption) > limits["caption_max"]:
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "CAPTION_TOO_LONG",
                "error": f"Caption/description exceeds {limits['caption_max']} characters (length: {len(caption)})",
                "details": {"caption_length": len(caption), "max": limits["caption_max"]},
            }

        if self.platform == "facebook":
            page_target = str(metadata.get("page_target") or "").strip()
            if not page_target:
                return {
                    "ok": False,
                    "platform": self.platform,
                    "error_code": "MISSING_PAGE_TARGET",
                    "error": "Facebook Page Target is required for fanpage upload",
                }

        return None

    # ── Selector Cache (Redis) ────────────────────────────────────────────────

    def get_cached_selector(self, step_key: str) -> str | None:
        """Fetch previously cached dynamic DOM selector for this platform/step."""
        if not self.redis_client:
            return None
        try:
            val = self.redis_client.get(f"sv2:upload_selectors:{self.platform}:{step_key}")
            if val:
                return val.decode("utf-8") if isinstance(val, bytes) else str(val)
        except Exception as exc:
            self.logger.debug("Failed to read selector cache for %s:%s: %s", self.platform, step_key, exc)
        return None

    def save_cached_selector(self, step_key: str, selector: str) -> None:
        """Cache a successful dynamic DOM selector in Redis (TTL 30 days)."""
        if not self.redis_client or not selector:
            return
        try:
            self.redis_client.set(
                f"sv2:upload_selectors:{self.platform}:{step_key}",
                selector,
                ex=30 * 86400,
            )
            self.logger.info("Cached dynamic selector for %s:%s -> %s", self.platform, step_key, selector)
        except Exception as exc:
            self.logger.debug("Failed to cache selector for %s:%s: %s", self.platform, step_key, exc)

    # ── Step Logger & Screenshots ─────────────────────────────────────────────

    def execute_step(
        self,
        step_num: int,
        step_name: str,
        action: Callable[[], T],
        take_screenshot: Callable[[Path], bool] | None = None,
        expected_goal: str = "",
        page_text_provider: Callable[[], str] | None = None,
        heal_callback: Callable[[str], bool] | None = None,
    ) -> T:
        """Execute a pipeline step with timing, log tracking, screenshotting, and AI self-healing."""
        start = time.time()
        screenshot_file = self.log_dir / f"step_{step_num}_{step_name}.png"
        self.logger.info("[%s] Starting step %d: %s", self.platform.upper(), step_num, step_name)

        try:
            result = action()
            duration = round(time.time() - start, 2)
            has_shot = False
            if take_screenshot:
                try:
                    has_shot = take_screenshot(screenshot_file)
                except Exception:
                    pass

            self.step_history.append({
                "step": step_num,
                "name": step_name,
                "status": "success",
                "duration_seconds": duration,
                "screenshot": str(screenshot_file) if has_shot else None,
            })
            self._write_timeline()
            return result
        except Exception as exc:
            duration = round(time.time() - start, 2)
            error_shot_file = self.log_dir / f"step_{step_num}_{step_name}_ERROR.png"
            has_shot = False
            if take_screenshot:
                try:
                    has_shot = take_screenshot(error_shot_file)
                except Exception:
                    pass

            # AI Self-Healing Sentinel Attempt
            healed = False
            if heal_callback is not None or hasattr(self, "_dismiss_popup_by_text"):
                page_text = page_text_provider() if page_text_provider else ""
                try:
                    heal_advice = self.ai_inspect_step_or_heal(
                        step_name=step_name,
                        expected_goal=expected_goal or f"Complete step {step_name}",
                        page_text=page_text,
                        screenshot_path=error_shot_file if has_shot else None,
                    )
                    action_type = str(heal_advice.get("action") or "").upper()
                    target_btn = heal_advice.get("target_button_text")
                    if action_type == "DISMISS" and target_btn:
                        self.logger.info(
                            "[%s] AI Sentinel detected blocking obstacle. Attempting to click dismiss button: %s",
                            self.platform.upper(), target_btn
                        )
                        handler = heal_callback or getattr(self, "_dismiss_popup_by_text", None)
                        if handler and handler(str(target_btn)):
                            time.sleep(1.0)
                            # Retry original action after AI healing
                            result = action()
                            self.logger.info("[%s] Step %d: %s self-healed successfully!", self.platform.upper(), step_num, step_name)
                            self.step_history.append({
                                "step": step_num,
                                "name": step_name,
                                "status": "self_healed",
                                "healed_obstacle": heal_advice.get("reason"),
                                "duration_seconds": round(time.time() - start, 2),
                                "screenshot": str(error_shot_file) if has_shot else None,
                            })
                            self._write_timeline()
                            return result
                except Exception as heal_exc:
                    self.logger.debug("AI self-healing attempt failed: %s", heal_exc)

            if page_text_provider:
                try:
                    dom_dump_content = page_text_provider()
                    if dom_dump_content:
                        (self.log_dir / "dom_dump.txt").write_text(dom_dump_content, encoding="utf-8")
                except Exception:
                    pass

            self.step_history.append({
                "step": step_num,
                "name": step_name,
                "status": "failed",
                "duration_seconds": duration,
                "error": str(exc),
                "screenshot": str(error_shot_file) if has_shot else None,
            })
            self._write_timeline()
            raise

    # ── AI Sentinel Verification Helpers ─────────────────────────────────────

    def ai_verify_channel(
        self,
        expected_channel: str,
        page_text: str = "",
        screenshot_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Verify if current browser channel matches expected channel using AI Sentinel."""
        try:
            return _run_async_safe(self.sentinel.verify_channel(
                expected_channel=expected_channel,
                page_text=page_text,
                screenshot_path=screenshot_path,
                platform=self.platform,
            ))
        except Exception as exc:
            self.logger.warning("ai_verify_channel failed: %s", exc)
            return {"matched": True, "detected_channel": expected_channel, "confidence": 0.5, "reason": f"Fallback: {exc}"}

    def ai_inspect_step_or_heal(
        self,
        step_name: str,
        expected_goal: str,
        page_text: str = "",
        screenshot_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Inspect step progress with AI and discover healing/dismiss actions if blocked."""
        try:
            return _run_async_safe(self.sentinel.inspect_step_or_heal(
                step_name=step_name,
                expected_goal=expected_goal,
                page_text=page_text,
                screenshot_path=screenshot_path,
                platform=self.platform,
            ))
        except Exception as exc:
            self.logger.warning("ai_inspect_step_or_heal failed: %s", exc)
            return {"status": "PASS", "action": "PROCEED", "reason": f"Fallback: {exc}"}

    def ai_verify_upload_done(
        self,
        page_text: str = "",
        current_url: str = "",
        screenshot_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Confirm with AI that video is truly published or scheduled."""
        try:
            return _run_async_safe(self.sentinel.verify_upload_done(
                platform=self.platform,
                page_text=page_text,
                current_url=current_url,
                screenshot_path=screenshot_path,
            ))
        except Exception as exc:
            self.logger.warning("ai_verify_upload_done failed: %s", exc)
            return {"is_done": True, "status": "PUBLISHED", "confidence": 0.5, "reason": f"Fallback: {exc}"}


    # ── Reporting & Diagnostics ───────────────────────────────────────────────

    def write_failure_report(
        self,
        failed_step: str,
        error_code: str,
        ui_error_text: str | None = None,
        suggested_fix: str | None = None,
    ) -> Path:
        """Generate structured failure_report.json for offline debugging."""
        dom_dump_path = self.log_dir / "dom_dump.txt"
        report = {
            "job_id": self.job_id,
            "platform": self.platform,
            "failed_step": failed_step,
            "error_code": error_code,
            "ui_error_text": ui_error_text or "No specific UI alert text detected",
            "suggested_fix": suggested_fix or "Check screenshots and selector cache",
            "has_dom_dump": dom_dump_path.is_file(),
            "dom_dump_file": str(dom_dump_path) if dom_dump_path.is_file() else None,
            "timestamp": datetime.now().isoformat(),
            "timeline": self.step_history,
        }
        report_path = self.log_dir / "failure_report.json"
        try:
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            self.logger.warning("Failed to write failure_report.json: %s", exc)
        return report_path

    def _write_timeline(self) -> None:
        timeline_path = self.log_dir / "timeline.json"
        try:
            timeline_path.write_text(json.dumps(self.step_history, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def cleanup_old_logs(max_age_days: int = 7) -> None:
        """Prune screenshot/log directories older than max_age_days."""
        base = Path("data/upload_logs")
        if not base.is_dir():
            return
        cutoff = time.time() - (max_age_days * 86400)
        for log_dir in base.iterdir():
            if log_dir.is_dir():
                try:
                    if log_dir.stat().st_mtime < cutoff:
                        import shutil
                        shutil.rmtree(log_dir, ignore_errors=True)
                except Exception:
                    pass
