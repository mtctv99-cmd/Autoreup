#!/usr/bin/env python3
"""Standalone browser-profile tool service for Autoreup V2 workers/UI.

Adapted from legacy sever_v2 browser_controller:
- opens persisted Chrome profiles under `<root>/data/browser_profiles` with
  `--password-store=basic` (required for v10 cookie compatibility)
- confines all user-data-dirs inside the profile root
- tracks per-profile leases (TTL) and running Chrome pids, cleans stale
  Singleton locks and backs up valid cookie DBs on close
- checks on-disk cookie session health without launching a browser

HTTP API on 127.0.0.1:18092 (stdlib only, no external dependencies).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

LOG = logging.getLogger("browser_tool")

DEFAULT_ROOT = Path("/media/reup/Data_sv4/SVRV/autoreup_v2")
PROFILE_SUBDIR = Path("data/browser_profiles")
COOKIE_BACKEND_ARG = "--password-store=basic"
LEASE_TTL_DEFAULT = 1800
OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
OPEN_URLS = {
    "youtube": "https://studio.youtube.com",
    "tiktok": "https://www.tiktok.com/upload",
    "facebook": "https://www.facebook.com",
    "bilibili": "https://member.bilibili.com/platform/upload/video/frame",
    "instagram": "https://www.instagram.com",
}


def profile_owner(profile_path: Path) -> str:
    return profile_path.name


def devtools_port(owner: str) -> int:
    digest = hashlib.sha1(owner.encode("utf-8")).hexdigest()
    return 40000 + (int(digest[:8], 16) % 10000)


def pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        state = stat.rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except Exception:
        return True


def pid_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]


def find_running_pids(profile_dir: Path) -> list[int]:
    """Scan /proc for live Chrome processes holding this exact user-data-dir.

    Chrome overwrites its argv/title so /proc/<pid>/cmdline may be one
    space-delimited string instead of NUL-separated args; match both forms.
    """
    resolved = os.path.realpath(str(profile_dir))
    pattern = re.compile(
        r"(?:^|\s)--user-data-dir=" + re.escape(resolved) + r"(?:\s|$)"
    )
    pids: list[int] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return pids
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        text = raw.replace(b"\0", b" ").decode("utf-8", "replace")
        if pattern.search(text) and pid_alive(pid):
            pids.append(pid)
    return sorted(set(pids))


def cleanup_stale_locks(profile_dir: Path) -> list[str]:
    removed: list[str] = []
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = profile_dir / name
        try:
            if p.exists() or p.is_symlink():
                p.unlink(missing_ok=True)
                removed.append(name)
        except OSError:
            pass
    return removed


def cookie_db_path(profile_dir: Path) -> Path:
    return profile_dir / "Default" / "Cookies"


def is_cookie_db_valid(db_file: Path, platform: str) -> bool:
    """Check on-disk Chromium cookie DB for unexpired auth cookies.

    Mirrors legacy browser_profile_sessions._is_cookie_db_valid:
    - only cookies readable by `--password-store=basic` (plaintext or v10)
    - platform-specific required cookie set
    """
    try:
        if not db_file.exists() or db_file.stat().st_size == 0:
            return False
    except OSError:
        return False
    chrome_now = int((time.time() + 11644473600) * 1_000_000)
    plat = (platform or "").lower()
    readable = "(length(value) > 0 OR substr(encrypted_value, 1, 3) = x'763130')"
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=1.0)
        try:
            if plat == "tiktok":
                row = conn.execute(
                    f"""
                    SELECT 1 FROM cookies
                    WHERE host_key LIKE '%tiktok%'
                      AND name IN ('sessionid', 'sessionid_ss')
                      AND (expires_utc > ? OR expires_utc = 0)
                      AND {readable}
                    LIMIT 1
                    """,
                    (chrome_now,),
                ).fetchone()
            elif plat == "youtube":
                row = conn.execute(
                    f"""
                    SELECT 1 FROM cookies yt
                    WHERE yt.host_key LIKE '%youtube%'
                      AND yt.name IN ('LOGIN_INFO', '__Secure-3PSID', '__Secure-1PSID', 'SID')
                      AND (yt.expires_utc > ? OR yt.expires_utc = 0)
                      AND {readable}
                      AND (
                          EXISTS (
                              SELECT 1 FROM cookies sso
                              WHERE (sso.host_key LIKE '%google.com%' OR sso.host_key LIKE '%google.com.vn%')
                                AND sso.name IN ('SID', 'SAPISID', 'SSID')
                                AND (sso.expires_utc > ? OR sso.expires_utc = 0)
                                AND {readable}
                          )
                          OR yt.name = 'LOGIN_INFO'
                      )
                    LIMIT 1
                    """,
                    (chrome_now, chrome_now),
                ).fetchone()
            elif plat == "facebook":
                row = conn.execute(
                    """
                    SELECT 1 FROM cookies c_user
                    WHERE c_user.host_key LIKE '%facebook%'
                      AND c_user.name = 'c_user'
                      AND (c_user.expires_utc > ? OR c_user.expires_utc = 0)
                      AND (length(c_user.value) > 0 OR substr(c_user.encrypted_value, 1, 3) = x'763130')
                      AND EXISTS (
                          SELECT 1 FROM cookies xs
                          WHERE xs.host_key LIKE '%facebook%'
                            AND xs.name = 'xs'
                            AND (xs.expires_utc > ? OR xs.expires_utc = 0)
                            AND (length(xs.value) > 0 OR substr(xs.encrypted_value, 1, 3) = x'763130')
                      )
                    LIMIT 1
                    """,
                    (chrome_now, chrome_now),
                ).fetchone()
            else:
                row = None
            return row is not None
        finally:
            conn.close()
    except Exception:
        return False


def backup_cookie_db_if_valid(profile_dir: Path, platform: str = "") -> bool:
    """Atomically snapshot a valid cookie DB to Cookies.last_valid.bak."""
    db = cookie_db_path(profile_dir)
    backup = db.with_name("Cookies.last_valid.bak")
    platforms = [platform] if platform else ["youtube", "tiktok", "facebook"]
    try:
        if not any(is_cookie_db_valid(db, p) for p in platforms if p):
            return False
        tmp = backup.with_suffix(".bak.tmp")
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        if is_cookie_db_valid(tmp, platform or "facebook") or is_cookie_db_valid(tmp, platform or "youtube"):
            tmp.replace(backup)
            return True
        tmp.unlink(missing_ok=True)
    except Exception as exc:
        LOG.debug("cookie backup skipped for %s: %s", profile_dir, exc)
    return False


def pick_display_env() -> dict[str, str]:
    env = dict(os.environ)
    current = env.get("DISPLAY", "")

    def socket_ok(disp: str) -> bool:
        if not disp or not disp.startswith(":"):
            return bool(disp)
        num = disp[1:].split(".", 1)[0]
        return num.isdigit() and Path(f"/tmp/.X11-unix/X{num}").exists()

    if not socket_ok(current):
        env.pop("DISPLAY", None)
        for cand in (":99", ":1", ":0"):
            if socket_ok(cand):
                env["DISPLAY"] = cand
                break
    if not env.get("XAUTHORITY"):
        for cand in (f"/run/user/{os.getuid()}/gdm/Xauthority", os.path.expanduser("~/.Xauthority")):
            if Path(cand).exists():
                env["XAUTHORITY"] = cand
                break
    return env


class BrowserToolState:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.profile_root = (self.root / PROFILE_SUBDIR).resolve()
        self.state_file = self.root / "data" / "browser_tool_state.json"
        self.lock = threading.RLock()
        self.processes: dict[str, dict[str, Any]] = {}
        self.leases: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        self.profile_root.mkdir(parents=True, exist_ok=True)
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.processes = dict(raw.get("processes") or {})
            self.leases = dict(raw.get("leases") or {})
        except Exception:
            self.processes = {}
            self.leases = {}
        self._prune()

    def _save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        payload = {"processes": self.processes, "leases": self.leases}
        tmp.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self.state_file)

    def _prune(self) -> None:
        now = time.time()
        for owner in list(self.processes):
            pid = int(self.processes[owner].get("pid") or 0)
            if not pid_alive(pid):
                self.processes.pop(owner, None)
        for owner in list(self.leases):
            exp = float((self.leases[owner] or {}).get("expires_at") or 0)
            if exp <= now:
                self.leases.pop(owner, None)

    def resolve_profile(self, profile_path: str, profile_id: str = "") -> tuple[Path, str]:
        raw = (profile_path or "").strip()
        if not raw:
            if not profile_id:
                raise ValueError("profile_path or profile_id required")
            raw = str(PROFILE_SUBDIR / profile_id)
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if resolved == self.profile_root or self.profile_root not in resolved.parents:
            raise PermissionError(f"profile path outside {self.profile_root}: {raw}")
        owner = profile_owner(resolved)
        if not OWNER_RE.fullmatch(owner):
            raise ValueError(f"invalid profile owner id: {owner!r}")
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved, owner

    def _lease_check(self, owner: str, requester: str) -> str | None:
        lease = self.leases.get(owner)
        if not lease:
            return None
        holder = str(lease.get("reserved_by") or "")
        if not holder:
            return None
        if requester:
            holder_prefix = holder.split(":", 1)[0]
            if requester == "upload_queue" or requester == holder or requester == holder_prefix:
                return None
            if holder.startswith(requester):
                return None
        return holder

    def reserve(self, owner: str, reserved_by: str, ttl_secs: int) -> dict[str, Any]:
        with self.lock:
            self._prune()
            holder = self._lease_check(owner, reserved_by)
            if holder:
                raise RuntimeError(f"profile busy (reserved by {holder})")
            expires_at = time.time() + max(30, int(ttl_secs or LEASE_TTL_DEFAULT))
            self.leases[owner] = {"reserved_by": reserved_by or "unknown", "expires_at": expires_at}
            self._save()
            return {"owner": owner, "reserved_by": reserved_by, "expires_at": expires_at}

    def release(self, owner: str, reserved_by: str) -> bool:
        with self.lock:
            self._prune()
            lease = self.leases.get(owner)
            if not lease:
                return True
            holder = str(lease.get("reserved_by") or "")
            if reserved_by and reserved_by not in ("operator", "admin_ui") and holder:
                if not (
                    holder == reserved_by
                    or holder.split(":", 1)[0] == reserved_by.split(":", 1)[0]
                ):
                    raise PermissionError(f"reservation held by {holder}")
            self.leases.pop(owner, None)
            self._save()
            return True

    def open(
        self,
        profile_path: str,
        profile_id: str,
        platform: str,
        url: str,
        requested_by: str,
        devtools_port_arg: int,
        headless: bool,
    ) -> dict[str, Any]:
        profile_dir, owner = self.resolve_profile(profile_path, profile_id)
        open_url = (url or "").strip() or OPEN_URLS.get((platform or "").lower(), "about:blank")
        if not open_url.startswith(("http://", "https://", "about:blank")):
            raise ValueError(f"refusing disallowed open url: {open_url}")
        with self.lock:
            self._prune()
            holder = self._lease_check(owner, requested_by)
            if holder:
                raise RuntimeError(f"profile busy (reserved by {holder})")
            running = find_running_pids(profile_dir)
            if running:
                self.processes[owner] = {
                    "pid": running[0],
                    "profile_path": str(profile_dir),
                    "platform": platform,
                    "started_at": time.time(),
                }
                self._save()
                return {
                    "message": "Browser already running",
                    "pid": running[0],
                    "owner": owner,
                    "profile_path": str(profile_dir),
                    "profile_id": profile_id or owner,
                    "already_running": True,
                }
            cleanup_stale_locks(profile_dir)
            browser = (
                shutil.which("google-chrome")
                or shutil.which("chromium")
                or shutil.which("chromium-browser")
            )
            if not browser:
                raise RuntimeError("Chrome/Chromium binary not found")
            port = int(devtools_port_arg or 0) or devtools_port(owner)
            cmd = [
                browser,
                f"--user-data-dir={profile_dir}",
                "--profile-directory=Default",
                "--no-profile-picker",
                "--remote-allow-origins=*",
                "--disable-dev-shm-usage",
                COOKIE_BACKEND_ARG,
                "--no-first-run",
                "--new-window",
            ]
            if (platform or "").lower() != "youtube":
                cmd.insert(4, f"--remote-debugging-port={port}")
            if headless:
                cmd.append("--headless=new")
            cmd.append(open_url)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=pick_display_env(),
            )
            time.sleep(0.5)
            if proc.poll() is not None:
                raise RuntimeError(f"Chrome exited immediately (rc={proc.returncode})")
            self.processes[owner] = {
                "pid": proc.pid,
                "profile_path": str(profile_dir),
                "platform": platform,
                "started_at": time.time(),
            }
            self._save()
            return {
                "message": "Browser opened",
                "pid": proc.pid,
                "owner": owner,
                "profile_path": str(profile_dir),
                "profile_id": profile_id or owner,
                "devtools_port": port if (platform or "").lower() != "youtube" else 0,
                "url": open_url,
            }

    def close(self, profile_path: str, profile_id: str, platform: str, requested_by: str, force: bool) -> dict[str, Any]:
        profile_dir, owner = self.resolve_profile(profile_path, profile_id)
        with self.lock:
            self._prune()
            holder = self._lease_check(owner, requested_by)
            if holder and not force:
                raise RuntimeError(f"profile busy (reserved by {holder})")
            pids = set(find_running_pids(profile_dir))
            tracked = self.processes.get(owner)
            if tracked and pid_alive(int(tracked.get("pid") or 0)):
                pids.add(int(tracked["pid"]))
            for pid in sorted(pids):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except Exception:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            deadline = time.time() + 5.0
            while time.time() < deadline and any(pid_alive(p) for p in pids):
                time.sleep(0.15)
            for pid in sorted(pids):
                if pid_alive(pid):
                    try:
                        os.killpg(os.getpgid(pid), signal.SIGKILL)
                    except Exception:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
            cleanup_stale_locks(profile_dir)
            self.processes.pop(owner, None)
            if holder and not force:
                pass
            else:
                self.leases.pop(owner, None)
            self._save()
        backed_up = False
        if not pids:
            return {
                "message": "Browser not running",
                "closed": False,
                "owner": owner,
                "profile_path": str(profile_dir),
            }
        try:
            backed_up = backup_cookie_db_if_valid(profile_dir, platform)
        except Exception:
            pass
        return {
            "message": "Browser closed",
            "closed": True,
            "owner": owner,
            "profile_path": str(profile_dir),
            "pids": sorted(pids),
            "cookie_backup": backed_up,
        }

    def readiness(self, profile_path: str, profile_id: str, platform: str) -> dict[str, Any]:
        profile_dir, owner = self.resolve_profile(profile_path, profile_id)
        db = cookie_db_path(profile_dir)
        valid = is_cookie_db_valid(db, platform)
        return {
            "profile_id": profile_id or owner,
            "owner": owner,
            "platform": platform,
            "cookies_valid": valid,
            "logged_in": valid,
            "status": "healthy" if valid else "login_required",
            "cookie_db_exists": db.exists(),
            "running": bool(find_running_pids(profile_dir)),
        }

    def scan_facebook_pages(self, profile_path: str, profile_id: str, requested_by: str) -> dict[str, Any]:
        profile_dir, owner = self.resolve_profile(profile_path, profile_id)
        with self.lock:
            self._prune()
            err = self._lease_check(owner, requested_by or "api")
            if err:
                raise RuntimeError(err)
        if find_running_pids(profile_dir):
            raise RuntimeError("profile busy: close browser window before scanning pages")
        db = cookie_db_path(profile_dir)
        if not is_cookie_db_valid(db, "facebook"):
            return {"status": "login_required", "pages": [], "message": "Facebook profile chưa đăng nhập."}
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("playwright not installed") from exc

        skip_names = {
            "Tạo Trang", "Lời mời", "Trang thích", "Xem thêm", "Cài đặt", "Trợ giúp",
            "Đăng xuất", "Tìm kiếm Trang", "Trang của bạn", "Trang", "Khám phá",
            "Trang đã thích", "Tạo Trang mới",
        }

        def normalize_url(href: str) -> str | None:
            raw = (href or "").strip()
            if not raw or "facebook.com" not in raw:
                return None
            if "/pages/" not in raw and "profile.php?id=" not in raw:
                return None
            url = ("https://www.facebook.com" + raw) if raw.startswith("/") else raw
            url = url.replace("mbasic.facebook.com", "www.facebook.com").replace("m.facebook.com", "www.facebook.com")
            if "?" in url:
                if "profile.php" in url:
                    base, qs = url.split("?", 1)
                    id_parts = [p for p in qs.split("&") if p.startswith("id=")]
                    url = f"{base}?{id_parts[0]}" if id_parts else base
                else:
                    url = url.split("?", 1)[0]
            return url.rstrip("/")

        deduped: list[dict[str, str]] = []
        seen: set[str] = set()
        cleanup_stale_locks(profile_dir)
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=True,
                viewport={"width": 1280, "height": 720},
                args=[COOKIE_BACKEND_ARG],
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://mbasic.facebook.com/pages/", wait_until="networkidle", timeout=25000)
                if "login" in page.url:
                    return {"status": "login_required", "pages": [], "message": "Facebook session hết hạn."}
                for link in page.query_selector_all("a"):
                    url = normalize_url(link.get_attribute("href") or "")
                    name = (link.inner_text() or "").strip()
                    if url and name and name not in skip_names and len(name) >= 2 and url not in seen:
                        seen.add(url)
                        deduped.append({"name": name, "url": url})
                page.goto("https://www.facebook.com/pages/?category=your_pages", wait_until="networkidle", timeout=35000)
                page.wait_for_timeout(3000)
                for link in page.query_selector_all("div[role='main'] a[href], a[href*='/pages/']"):
                    url = normalize_url(link.get_attribute("href") or "")
                    name = (link.inner_text() or "").strip()
                    if url and name and name not in skip_names and len(name) >= 2 and url not in seen:
                        seen.add(url)
                        deduped.append({"name": name, "url": url})
            finally:
                context.close()
        return {"status": "pages_found" if deduped else "no_pages_found", "pages": deduped}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            self._prune()
            return {
                "processes": dict(self.processes),
                "leases": dict(self.leases),
            }


def make_handler(state: BrowserToolState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AutoreupBrowserTool/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.info("%s - %s", self.address_string(), fmt % args)

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def _read_json(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 1_000_000:
                return {}
            raw = self.rfile.read(length)
            try:
                val = json.loads(raw.decode("utf-8"))
                return val if isinstance(val, dict) else {}
            except Exception:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/health":
                snap = state.snapshot()
                self._json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "browser_tool",
                        "active_count": len(snap["processes"]),
                        "lease_count": len(snap["leases"]),
                        "processes": snap["processes"],
                        "leases": snap["leases"],
                    },
                )
                return
            if path == "/state":
                self._json(HTTPStatus.OK, state.snapshot())
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            body = self._read_json()
            profile_path = str(body.get("profile_path") or "")
            profile_id = str(body.get("profile_id") or "")
            platform = str(body.get("platform") or "").lower()
            try:
                if path == "/open":
                    res = state.open(
                        profile_path=profile_path,
                        profile_id=profile_id,
                        platform=platform,
                        url=str(body.get("url") or ""),
                        requested_by=str(body.get("requested_by") or ""),
                        devtools_port_arg=int(body.get("devtools_port") or 0),
                        headless=bool(body.get("headless")),
                    )
                    self._json(HTTPStatus.OK, res)
                    return
                if path == "/close":
                    res = state.close(
                        profile_path=profile_path,
                        profile_id=profile_id,
                        platform=platform,
                        requested_by=str(body.get("requested_by") or ""),
                        force=bool(body.get("force")),
                    )
                    self._json(HTTPStatus.OK, res)
                    return
                if path == "/reserve":
                    _, owner = state.resolve_profile(profile_path, profile_id)
                    res = state.reserve(
                        owner,
                        str(body.get("reserved_by") or ""),
                        int(body.get("ttl_secs") or LEASE_TTL_DEFAULT),
                    )
                    self._json(HTTPStatus.OK, res)
                    return
                if path == "/release":
                    _, owner = state.resolve_profile(profile_path, profile_id)
                    ok = state.release(owner, str(body.get("reserved_by") or ""))
                    self._json(HTTPStatus.OK, {"released": ok, "owner": owner})
                    return
                if path == "/readiness":
                    res = state.readiness(profile_path, profile_id, platform)
                    self._json(HTTPStatus.OK, res)
                    return
                if path == "/facebook-pages/scan":
                    res = state.scan_facebook_pages(
                        profile_path,
                        profile_id,
                        str(body.get("requested_by") or "api"),
                    )
                    self._json(HTTPStatus.OK, res)
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            except PermissionError as exc:
                self._json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except RuntimeError as exc:
                msg = str(exc)
                code = HTTPStatus.CONFLICT if "busy" in msg else HTTPStatus.INTERNAL_SERVER_ERROR
                self._json(code, {"error": msg})
            except Exception as exc:
                LOG.exception("browser tool error on %s", path)
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--bind", default="127.0.0.1:18092")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host, _, port_s = args.bind.rpartition(":")
    host = host or "127.0.0.1"
    port = int(port_s or 18092)
    state = BrowserToolState(args.root)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    LOG.info("browser_tool listening on %s:%s root=%s", host, port, state.root)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
