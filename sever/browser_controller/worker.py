from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from sever.config.static import get_browser_broker_mode, get_session_refresh_enabled
from sever.core.keys import browser_controller_commands_key, browser_profile_key
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.data.db import TikTokAccountDB
from sever.services.browser_profile_sessions import (
    COOKIE_BACKEND_ARG,
    read_facebook_session_from_browser_profile,
    read_tiktok_session_from_browser_profile,
)

logger = logging.getLogger(__name__)

# TTL for the reservation key set by _handle_reserve. Mirrors
# UploadQueueWorker.PROFILE_RESERVATION_TTL_SECONDS (30 min): a crashed
# controller must not brick a profile with an immortal lock.
BROWSER_RESERVATION_TTL_SECONDS = 30 * 60


def _ensure_display_env() -> None:
    """Inject a live DISPLAY and XAUTHORITY for headed Chrome."""
    import os as _real_os
    env = getattr(_real_os, "environ", None)
    if env is None:
        return

    def _display_socket_exists(display: str) -> bool:
        value = str(display or "").strip()
        if not value:
            return False
        if not value.startswith(":"):
            return True
        number = value[1:].split(".", 1)[0]
        return bool(number.isdigit()) and _real_os.path.exists(f"/tmp/.X11-unix/X{number}")

    current_display = str(env.get("DISPLAY") or "").strip()
    if not _display_socket_exists(current_display):
        env.pop("DISPLAY", None)
        for cand in (":1", ":0", ":99"):
            if _display_socket_exists(cand):
                env["DISPLAY"] = cand
                logger.info("browser_controller: replaced unavailable DISPLAY=%s with %s", current_display, cand)
                break

    if not env.get("XAUTHORITY"):
        getuid = getattr(_real_os, "getuid", None)
        candidates = []
        if callable(getuid):
            try:
                candidates.append(f"/run/user/{getuid()}/gdm/Xauthority")
            except OSError:
                pass
        candidates.append(_real_os.path.expanduser("~/.Xauthority"))
        for xp in candidates:
            if _real_os.path.exists(xp):
                env["XAUTHORITY"] = xp
                break


class BrowserProfileProcessManager:
    def __init__(self) -> None:
        self._processes: dict[str, subprocess.Popen] = {}
        # Root dir cho phép launch browser profile (confinement). Tests có thể
        # override để dùng tmp_path.
        self._browser_profiles_root = lambda: Path("data/browser_profiles").resolve()

    def open_profile(
        self,
        profile_id: str,
        profile_path: str,
        open_url: str,
        devtools_port: int,
        platform: str = "",
    ):
        existing = self._processes.get(profile_id)
        if existing is not None and existing.poll() is None:
            return existing

        base = self._browser_profiles_root()
        try:
            profile_dir = Path(profile_path).resolve()
        except Exception:
            profile_dir = None
        if profile_dir is None or base not in profile_dir.parents:
            raise RuntimeError(
                f"Refusing to open browser profile outside data/browser_profiles: {profile_path}"
            )

        url = str(open_url or "about:blank").strip()
        if not url.startswith(("http://", "https://", "about:blank")):
            raise RuntimeError(f"Refusing to open browser with disallowed URL scheme: {url}")

        profile_dir = Path(profile_path)
        if not profile_dir.is_dir():
            profile_dir.mkdir(parents=True, exist_ok=True)
            logger.info(
                "browser_controller: created profile directory %s for profile %s",
                profile_path, profile_id,
            )
        if not (profile_dir / "Default").is_dir():
            logger.info(
                "browser_controller: profile %s has no Default dir yet (first launch), Chrome will create it",
                profile_id,
            )
        browser = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
        if browser is None:
            raise RuntimeError("Không tìm thấy Chrome/Chromium trên máy để mở browser profile")

        _ensure_display_env()
        if get_browser_broker_mode() != "off":
            from sever.services import browser_broker

            probe = browser_broker.scan_owned_processes(base).get(profile_id)
            liveness = browser_broker.profile_liveness(profile_dir, probe)
            if liveness is browser_broker.Liveness.LIVE and probe is not None:
                # Chrome's own profile lock is no longer disabled, so a second
                # launch would crash. Refuse instead of fighting the owner.
                raise RuntimeError(
                    f"profile {profile_id} is already owned by pid {probe.pid}"
                )
            if liveness is browser_broker.Liveness.DEAD:
                removed = browser_broker.cleanup_stale_locks(profile_dir)
                if removed:
                    logger.info(
                        "browser_controller: removed stale %s for %s",
                        ", ".join(removed), profile_id,
                    )
        cmd = [
            browser,
            f"--user-data-dir={profile_path}",
            "--profile-directory=Default",
            "--no-profile-picker",
            "--remote-allow-origins=*",
            "--disable-dev-shm-usage",
            COOKIE_BACKEND_ARG,
            "--no-first-run",
            "--new-window",
            url,
        ]
        # Only attach remote debugging port when platform actually needs CDP (Facebook, TikTok).
        # Google actively blocks sign-in ("This browser or app may not be secure" rrk=46)
        # and revokes tokens when remote-debugging-port is attached during Google auth.
        if str(platform).lower() != "youtube" and devtools_port:
            cmd.insert(4, f"--remote-debugging-port={devtools_port}")

        process = subprocess.Popen(
            cmd,
            start_new_session=True,
        )
        self._processes[profile_id] = process
        return process

    def close_profile(self, profile_id: str) -> bool:
        process = self._processes.pop(profile_id, None)
        if process is None:
            return False
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sigkill = getattr(signal, "SIGKILL", 9)
                try:
                    os.killpg(os.getpgid(process.pid), sigkill)
                except (AttributeError, OSError):
                    process.kill()
        return True

    def close_all(self) -> None:
        for profile_id in list(self._processes):
            self.close_profile(profile_id)

    def tracked_profiles(self) -> list[tuple[str, Any]]:
        return list(self._processes.items())


class BrowserControllerWorker(WorkerRuntimeBase):
    def __init__(self, *, redis: Any, manager: BrowserProfileProcessManager | None = None, worker_id: str = "browser_controller") -> None:
        super().__init__()
        self.redis = redis
        self.worker_id = worker_id
        self._manager = manager or BrowserProfileProcessManager()
        self._leases: dict[str, Any] = {}

    async def run(self) -> None:
        self._running = True
        self._periodic_task = asyncio.create_task(self._periodic_session_refresh_loop())
        self._reaper_task = asyncio.create_task(self._periodic_reaper_loop())
        self._broker_task = asyncio.create_task(self._periodic_broker_reconcile_loop())
        self._cookie_backup_task = asyncio.create_task(self._periodic_cookie_backup_loop())
        while self._running:
            try:
                item = await self.redis.blpop(browser_controller_commands_key(), timeout=1)
            except Exception as exc:
                logger.warning(
                    "browser_controller: blpop failed — %s, retrying in 5s",
                    exc,
                )
                await asyncio.sleep(5)
                continue
            if item is None:
                await asyncio.sleep(0)
                continue
            _, payload = item
            try:
                command = json.loads(self._decode(payload))
            except json.JSONDecodeError:
                logger.warning("browser_controller: invalid command payload")
                continue
            await self.handle_command(command)

    async def _periodic_session_refresh_loop(self) -> None:
        """Run 2 times a day (every 12 hours) to keep all platform sessions alive."""
        from sever.services.browser_profile_sessions import refresh_all_browser_profiles
        if not get_session_refresh_enabled():
            logger.info(
                "browser_controller: scheduled session refresh disabled "
                "(SEVER_SESSION_REFRESH_ENABLED=false)"
            )
            return
        # Cross-process marker: the loop lives inside one worker, but a restart
        # (or a second controller left over from a restart) used to fire a full
        # refresh immediately — several browser logins on the same profile in
        # minutes, which the platforms report to the user as login requests.
        marker_key = "sv2:browser_controller:session_refresh_last_at"
        # Single-flight claim: the marker is written only after a sweep ends,
        # so two loops starting together both read "never ran" and both sweep
        # (prod: three Facebook refreshes in four minutes). The claim is taken
        # before the sweep and released after it.
        claim_key = "sv2:browser_controller:session_refresh_claim"
        # Wait 60s after startup before first check
        await asyncio.sleep(60)
        while self._running:
            last_run = 0.0
            try:
                raw = await self.redis.get(marker_key)
                if raw is not None:
                    last_run = float(raw.decode() if isinstance(raw, bytes) else raw)
            except Exception:
                last_run = 0.0
            if last_run and (time.time() - last_run) < 10 * 3600:
                await asyncio.sleep(1800)
                continue
            claimed = False
            try:
                claimed = bool(
                    await self.redis.set(
                        claim_key,
                        f"{self.worker_id}:{time.time()}",
                        nx=True,
                        ex=2 * 3600,
                    )
                )
            except Exception:
                claimed = False
            if not claimed:
                logger.info("browser_controller: session sweep already running elsewhere — skipping")
                await asyncio.sleep(1800)
                continue
            try:
                logger.info("browser_controller: starting scheduled 2x-daily session keepalive & backup...")
                results = await refresh_all_browser_profiles()
                logger.info("browser_controller: completed scheduled session keepalive: %s", results)
                try:
                    await self.redis.set(marker_key, str(time.time()))
                except Exception:
                    pass
            except Exception as exc:
                logger.warning("browser_controller: scheduled session keepalive failed: %s", exc)
            finally:
                try:
                    await self.redis.delete(claim_key)
                except Exception:
                    pass
            # Sleep 12 hours (43200 seconds)
            await asyncio.sleep(12 * 3600)

    async def _periodic_cookie_backup_loop(self) -> None:
        """Snapshot valid cookie DBs every 12h without launching a browser.

        Keeps ``Cookies.last_valid.bak`` inside the 30-day restore window even
        for profiles that get no uploads, so a later logout still has a
        restorable snapshot. Never opens Chromium — no login notifications.
        """
        from sever.services.browser_profile_sessions import backup_all_browser_profiles
        await asyncio.sleep(60)
        while self._running:
            try:
                sweep = asyncio.create_task(asyncio.to_thread(backup_all_browser_profiles))
                try:
                    results = await asyncio.shield(sweep)
                except asyncio.CancelledError:
                    await sweep  # A cancelled to_thread keeps running; wait before shutdown.
                    raise
                backed_up = sum(1 for ok in results.values() if ok)
                logger.info(
                    "browser_controller: cookie backup sweep done: %d/%d profiles refreshed",
                    backed_up, len(results),
                )
            except Exception as exc:
                logger.warning("browser_controller: cookie backup sweep failed: %s", exc)
            await asyncio.sleep(12 * 3600)

    def _profile_dir(self, profile_id: str, profile_path: str = "") -> Path:
        """Resolve the dir the browser actually launched with.

        ``profile_path`` is the value the controller itself wrote to Redis on
        open/reserve. Using it keeps backup/reaper on that dir instead of the
        default ``data/browser_profiles/<id>`` layout.
        """
        root_fn = getattr(self._manager, "_browser_profiles_root", None)
        root = root_fn() if callable(root_fn) else Path("data/browser_profiles").resolve()
        fallback = root / profile_id
        if not profile_path:
            return fallback
        try:
            cand = Path(profile_path)
            if not cand.is_absolute():
                cand = Path.cwd() / cand
            real = cand.resolve()
            if root.resolve() in real.parents:
                return real
        except OSError:
            pass
        return fallback

    async def _periodic_reaper_loop(self) -> None:
        """Poll tracked Chrome processes every 3s, reap dead processes, and sync Redis states."""
        while self._running:
            try:
                for profile_id, proc in list(self._manager._processes.items()):
                    if proc.poll() is not None:
                        self._manager._processes.pop(profile_id, None)
                        key = browser_profile_key(profile_id)
                        await self.redis.hset(
                            key,
                            mapping={
                                "browser_state": "stopped",
                                "browser_pid": "",
                                "browser_last_seen_at": str(time.time()),
                            },
                        )
                        logger.info("browser_controller: profile %s process exited (code %s)", profile_id, proc.returncode)
                        # Auto-backup cookies upon browser exit if valid and quiesced
                        try:
                            from sever.services.browser_profile_sessions import backup_cookie_db_if_valid
                            state = await self.redis.hgetall(key)
                            raw_path = self._decode((state or {}).get(b"profile_path", ""))
                            pdir = self._profile_dir(profile_id, raw_path)
                            cdb = pdir / "Default" / "Cookies"
                            bdb = pdir / "Default" / "Cookies.last_valid.bak"
                            if any(backup_cookie_db_if_valid(cdb, bdb, platform) for platform in ("youtube", "tiktok", "facebook")):
                                logger.info("browser_controller: auto-backed up cookies for %s upon browser exit", profile_id)
                        except Exception as bkp_exc:
                            logger.debug("browser_controller: reaper cookie backup error for %s: %s", profile_id, bkp_exc)
            except Exception as exc:
                logger.debug("browser_controller: reaper error: %s", exc)
            await asyncio.sleep(3)

    async def _periodic_broker_reconcile_loop(self) -> None:
        """Heal profile ownership: adopt nothing, report or kill orphans.

        Runs in shadow mode (log only) until SEVER_BROWSER_BROKER=on. A browser
        that holds a profile with no lease is an orphan: it blocks every later
        upload for that channel (prod: 42 minutes of "profile busy").
        """
        from sever.services import browser_broker

        root_fn = getattr(self._manager, "_browser_profiles_root", None)
        root = root_fn() if callable(root_fn) else Path("data/browser_profiles").resolve()
        while self._running:
            mode = get_browser_broker_mode()
            if mode != "off":
                # Keep every browser we own leased for as long as it runs: a
                # user login session must never be reaped just because the
                # lease age passed its TTL.
                for leased_profile, lease in list(self._leases.items()):
                    process = self._manager._processes.get(leased_profile)
                    if process is not None and process.poll() is None:
                        try:
                            await browser_broker.renew(self.redis, lease)
                        except Exception:
                            pass
                    else:
                        try:
                            await browser_broker.release(self.redis, lease)
                        except Exception:
                            pass
                        self._leases.pop(leased_profile, None)
                try:
                    actions = await browser_broker.reconcile(self.redis, root, mode=mode)
                    if any(actions.values()) and actions != getattr(self, "_last_reconcile", None):
                        logger.warning(
                            "browser_controller: broker reconcile (%s) %s", mode, actions
                        )
                        from sever.notify.webhook import notify_soon

                        notify_soon(
                            f"broker reconcile ({mode}) {actions}",
                            title="Browser profile orphan",
                        )
                    self._last_reconcile = actions
                except Exception as exc:
                    logger.debug("browser_controller: broker reconcile failed: %s", exc)
            await asyncio.sleep(60)

    async def stop(self) -> None:
        await super().stop()
        if hasattr(self, "_cookie_backup_task") and self._cookie_backup_task is not None:
            self._cookie_backup_task.cancel()
            try:
                await self._cookie_backup_task
            except asyncio.CancelledError:
                pass
            self._cookie_backup_task = None
        if hasattr(self, "_broker_task") and self._broker_task is not None:
            self._broker_task.cancel()
            try:
                await self._broker_task
            except asyncio.CancelledError:
                pass
            self._broker_task = None
        if hasattr(self, "_reaper_task") and self._reaper_task is not None:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
            self._reaper_task = None
        if hasattr(self, "_periodic_task") and self._periodic_task is not None:
            self._periodic_task.cancel()
            try:
                await self._periodic_task
            except asyncio.CancelledError:
                pass
            self._periodic_task = None
        if hasattr(self, "_poll_task") and self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        self._manager.close_all()

    async def handle_command(self, command: dict[str, Any]) -> None:
        action = str(command.get("action") or "")
        profile_id = str(command.get("profile_id") or "")
        if not profile_id:
            return
        if action == "open":
            await self._handle_open(command, profile_id)
        elif action == "facebook_login_wait":
            await self._handle_facebook_login_wait(command, profile_id)
        elif action == "reserve":
            await self._handle_reserve(command, profile_id)
        elif action == "release":
            await self._handle_release(profile_id, command)
        elif action == "close":
            await self._handle_close(profile_id)

    async def _handle_open(self, command: dict[str, Any], profile_id: str) -> None:
        # A Facebook page shares the login identity's user-data-dir. Older API
        # callers still send the page id; key the browser by the directory's
        # owner so leases/process tracking cannot split from the real profile.
        profile_path_arg = str(command.get("profile_path") or "")
        if profile_path_arg:
            owner_id = Path(profile_path_arg).name
            if owner_id and owner_id != profile_id:
                logger.info(
                    "browser_controller: open %s reuses profile owner %s",
                    profile_id,
                    owner_id,
                )
                profile_id = owner_id
                command["profile_id"] = owner_id
        key = browser_profile_key(profile_id)
        # Reservation check: never open a second Chrome on the same
        # user-data-dir — the uploader holds ``sv2:profiles:browser:{id}:reserved_by``
        # (and/or browser_reserved_by) while an upload runs. Report busy instead.
        state = await self.redis.hgetall(key)
        reserved_by = self._decode(state.get(b"browser_reserved_by", "")) if state else ""
        reservation_key = f"{browser_profile_key(profile_id)}:reserved_by"
        reserved_token = await self._redis_value(reservation_key)

        # Allow open if the reservation is held by the same requester (e.g. upload_queue)
        requester = str(command.get("requested_by") or "")
        cmd_id = str(command.get("command_id") or "")
        job_id = str(command.get("job_id") or "")
        holder = reserved_token or reserved_by
        is_our_reservation = False
        if holder:
            holder_prefix = holder.split(":", 1)[0]
            if requester == "upload_queue":
                is_our_reservation = True
            elif requester and (requester == holder or requester == holder_prefix):
                is_our_reservation = True
            elif cmd_id and cmd_id.startswith(holder_prefix):
                is_our_reservation = True
            elif job_id and (job_id == holder_prefix or holder.startswith(job_id)):
                is_our_reservation = True

        if (reserved_by or reserved_token) and not is_our_reservation:
            await self.redis.hset(
                key,
                mapping={
                    "browser_state": "busy",
                    "browser_reserve_error": f"profile busy (reserved by {reserved_by or reserved_token})",
                    "browser_command_id": str(command.get("command_id") or ""),
                    "browser_last_seen_at": str(time.time()),
                },
            )
            return
        if get_browser_broker_mode() != "off":
            from sever.services import browser_broker

            lease = await browser_broker.acquire(
                self.redis,
                profile_id,
                f"controller:{self.worker_id}",
                ttl=4 * 3600,
            )
            if lease is None:
                logger.warning(
                    "browser_controller: profile %s is leased by another owner — refusing open",
                    profile_id,
                )
                await self.redis.hset(
                    key,
                    mapping={
                        "browser_state": "busy",
                        "browser_reserve_error": "profile leased by another owner",
                        "browser_command_id": str(command.get("command_id") or ""),
                        "browser_last_seen_at": str(time.time()),
                    },
                )
                return
            self._leases[profile_id] = lease
        now = str(time.time())
        await self.redis.hset(
            key,
            mapping={
                "browser_state": "opening",
                "browser_command_id": str(command.get("command_id") or ""),
                "browser_managed_by": self.worker_id,
                "browser_started_at": now,
                "browser_last_seen_at": now,
                "profile_path": str(command.get("profile_path") or ""),
                "open_url": str(command.get("open_url") or "about:blank"),
                "devtools_port": str(command.get("devtools_port") or ""),
                "session_sync_state": "pending",
            },
        )
        try:
            try:
                process = self._manager.open_profile(
                    profile_id,
                    str(command.get("profile_path") or ""),
                    str(command.get("open_url") or "about:blank"),
                    int(command.get("devtools_port") or 0),
                    str(command.get("platform") or ""),
                )
            except TypeError:
                process = self._manager.open_profile(
                    profile_id,
                    str(command.get("profile_path") or ""),
                    str(command.get("open_url") or "about:blank"),
                    int(command.get("devtools_port") or 0),
                )
        except Exception as exc:
            await self.redis.hset(
                key,
                mapping={
                    "browser_state": "failed",
                    "browser_error": str(exc),
                    "browser_last_seen_at": str(time.time()),
                },
            )
            return

        session_sync_state = self._sync_tiktok_session(command)
        await self.redis.hset(
            key,
            mapping={
                "browser_state": "running",
                "browser_pid": str(process.pid),
                "browser_managed_by": self.worker_id,
                "browser_command_id": str(command.get("command_id") or ""),
                "browser_last_seen_at": str(time.time()),
                "session_sync_state": session_sync_state,
            },
        )
        if session_sync_state == "pending" and str(command.get("platform") or "").lower() == "tiktok":
            self._poll_task = asyncio.create_task(self.poll_tiktok_session_sync(command), name=f"{self.worker_id}:tiktok-session-sync:{profile_id}")
        if command.get("facebook_login_wait"):
            asyncio.create_task(
                self._handle_facebook_login_wait(command, profile_id),
                name=f"{self.worker_id}:facebook-login-wait:{profile_id}",
            )

    async def _handle_reserve(self, command: dict[str, Any], profile_id: str) -> None:
        key = browser_profile_key(profile_id)
        reservation_key = f"{browser_profile_key(profile_id)}:reserved_by"
        state = await self.redis.hgetall(key)
        reserved_by = self._decode(state.get(b"browser_reserved_by", "")) if state else ""
        reserved_token = await self._redis_value(reservation_key)
        if reserved_by or reserved_token:
            await self.redis.hset(
                key,
                mapping={
                    "browser_reserve_error": "profile busy",
                    "browser_last_seen_at": str(time.time()),
                },
            )
            return
        now = str(time.time())
        res_by = str(command.get("reserved_by") or "")
        setter = getattr(self.redis, "set", None)
        if setter is not None:
            try:
                # TTL mirrors UploadQueueWorker.PROFILE_RESERVATION_TTL_SECONDS:
                # without it a crashed controller bricks the profile forever.
                await setter(reservation_key, res_by, ex=BROWSER_RESERVATION_TTL_SECONDS)
            except TypeError:
                # Fakes without `ex` support still get the key (no TTL).
                try:
                    await setter(reservation_key, res_by)
                except Exception:
                    pass
            except Exception:
                pass
        await self.redis.hset(
            key,
            mapping={
                "browser_state": "reserved",
                "browser_reserved_by": res_by,
                "browser_reserved_at": now,
                "browser_last_seen_at": now,
                "browser_managed_by": self.worker_id,
                "profile_path": str(command.get("profile_path") or ""),
                "browser_reserve_error": "",
            },
        )

    async def _handle_release(self, profile_id: str, command: dict[str, Any] | None = None) -> None:
        reservation_key = f"{browser_profile_key(profile_id)}:reserved_by"
        current = await self._redis_value(reservation_key)
        if current:
            # Ownership check: only clear the key when the requester provably
            # owns it (job-id prefix of the token vs command.reserved_by).
            # The browser_reserved_by hash field is a mirror, not a
            # credential — anyone sending release without the right
            # reserved_by must not be able to drop another job's lock. A
            # refused key is left alone; it carries a TTL and self-expires.
            requester = str((command or {}).get("reserved_by") or "")
            owned = bool(requester) and current.split(":", 1)[0] == requester.split(":", 1)[0]
            if not owned:
                logger.warning(
                    "browser_controller: release for %s refused — reservation held by %s (requester=%r)",
                    profile_id, current, requester or "<none>",
                )
                current = ""
        if current:
            deleter = getattr(self.redis, "delete", None)
            if deleter is not None:
                try:
                    await deleter(reservation_key)
                except Exception:
                    pass
        await self.redis.hset(
            browser_profile_key(profile_id),
            mapping={
                "browser_state": "closed",
                "browser_reserved_by": "",
                "browser_reserved_at": "",
                "browser_last_seen_at": str(time.time()),
            },
        )

    async def _handle_close(self, profile_id: str) -> None:
        # Resolve a page id to the login identity that actually owns the dir.
        owner_path = ""
        try:
            state = await self.redis.hgetall(browser_profile_key(profile_id))
            owner_path = self._decode((state or {}).get(b"profile_path", ""))
            owner_id = Path(owner_path).name if owner_path else ""
            if owner_id and owner_id != profile_id:
                logger.info(
                    "browser_controller: close %s targets profile owner %s",
                    profile_id,
                    owner_id,
                )
                profile_id = owner_id
        except Exception:
            pass

        close_profile = getattr(self._manager, "close_profile", None)
        closed = None
        if close_profile is not None:
            closed = close_profile(profile_id)

        # After a controller restart ``_processes`` is empty, so close_profile
        # returns False even though the old Chrome still owns the profile.
        # An explicit close must still free it — unless an upload holds the
        # profile reservation, in which case that browser is not an orphan.
        if not closed:
            from sever.services import browser_broker

            try:
                reserved = await self.redis.get(f"{browser_profile_key(profile_id)}:reserved_by")
            except Exception:
                reserved = None
            if not reserved:
                root_fn = getattr(self._manager, "_browser_profiles_root", None)
                root = root_fn() if callable(root_fn) else Path("data/browser_profiles").resolve()
                probe = browser_broker.scan_owned_processes(root).get(profile_id)
                profile_dir = self._profile_dir(profile_id, owner_path)
                if probe is not None and browser_broker.profile_liveness(profile_dir, probe) is browser_broker.Liveness.LIVE:
                    if browser_broker.stop_process(probe.pid) is browser_broker.Liveness.DEAD:
                        browser_broker.cleanup_stale_locks(profile_dir)
                        logger.info("browser_controller: closed orphan browser %s (pid=%s)", profile_id, probe.pid)

        if self._leases:
            from sever.services import browser_broker

            lease = self._leases.pop(profile_id, None)
            if lease is not None:
                await browser_broker.release(self.redis, lease)

        # Automatically back up valid session cookies upon browser close
        # Guard: never overwrite / backup while a hot SQLite journal
        # (Cookies-wal OR Cookies-journal) means a writer may be mid-write.
        try:
            from sever.services.browser_profile_sessions import backup_cookie_db_if_valid
            profile_dir = self._profile_dir(profile_id, owner_path)
            cookie_db = profile_dir / "Default" / "Cookies"
            backup_db = profile_dir / "Default" / "Cookies.last_valid.bak"
            if any(backup_cookie_db_if_valid(cookie_db, backup_db, platform) for platform in ("youtube", "tiktok", "facebook")):
                logger.info("browser_controller: auto-backed up valid session cookies for %s", profile_id)
        except Exception as bkp_exc:
            logger.debug("browser_controller: cookie backup on close skipped: %s", bkp_exc)

        await self._handle_release(profile_id)

    async def poll_tiktok_session_sync(self, command: dict[str, Any], *, attempts: int = 60, interval_seconds: int = 5) -> bool:
        profile_id = str(command.get("profile_id") or "")
        if not profile_id:
            return False
        for attempt in range(attempts):
            if attempt > 0:
                await asyncio.sleep(interval_seconds)
            state = self._sync_tiktok_session(command)
            await self.redis.hset(
                browser_profile_key(profile_id),
                mapping={
                    "session_sync_state": state,
                    "session_synced_at": str(time.time()) if state == "synced" else "",
                    "browser_last_seen_at": str(time.time()),
                },
            )
            if state == "synced":
                return True
            if state == "failed":
                return False
        return False

    async def _handle_facebook_login_wait(self, command: dict[str, Any], profile_id: str) -> None:
        """Wait for the user to log in to Facebook in the opened browser.

        Polls c_user/xs cookies (up to 180s), then records the result on
        the profile hash so the API can report it.
        """
        key = browser_profile_key(profile_id)
        await self.redis.hset(
            key,
            mapping={
                "facebook_login_state": "waiting",
                "browser_last_seen_at": str(time.time()),
            },
        )
        attempts = int(command.get("timeout_seconds") or 180) // 2
        logged_in = False
        for attempt in range(max(attempts, 1)):
            if attempt > 0:
                await asyncio.sleep(2)
            session_cookie = read_facebook_session_from_browser_profile(
                str(command.get("profile_path") or ""),
                devtools_port=int(command.get("devtools_port") or 0),
            )
            if session_cookie:
                logged_in = True
                break
        await self.redis.hset(
            key,
            mapping={
                "facebook_login_state": "logged_in" if logged_in else "timeout",
                "facebook_logged_in_at": str(time.time()) if logged_in else "",
                "browser_last_seen_at": str(time.time()),
            },
        )

    def _sync_tiktok_session(self, command: dict[str, Any]) -> str:
        if str(command.get("platform") or "").lower() != "tiktok":
            return "idle"
        try:
            session_id = read_tiktok_session_from_browser_profile(
                str(command.get("profile_path") or ""),
                devtools_port=int(command.get("devtools_port") or 0),
            )
            if not session_id:
                return "pending"
            tts_profile_id = command.get("tts_profile_id")
            if tts_profile_id is None:
                return "synced"
            account = TikTokAccountDB.get(int(tts_profile_id))
            if account is None:
                return "failed"
            data = dict(account.get("data") or {})
            data["browser_profile_id"] = str(command.get("profile_id") or data.get("browser_profile_id") or "")
            data["sessionid"] = session_id
            TikTokAccountDB.update_data(int(tts_profile_id), data)
            return "synced"
        except Exception:
            logger.warning("browser_controller: TikTok session sync failed", exc_info=True)
            return "failed"

    def _decode(self, value: Any) -> str:
        return value.decode() if isinstance(value, bytes) else str(value)

    async def _redis_value(self, key: str) -> str:
        """Best-effort raw-value read supporting real redis + fakes w/o get."""
        getter = getattr(self.redis, "get", None)
        if getter is None:
            return ""
        try:
            value = await getter(key)
        except Exception:
            return ""
        return self._decode(value or "")
