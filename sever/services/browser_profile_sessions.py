from __future__ import annotations

import hashlib
import json
import logging
import re
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# One backend for every Chromium launch (controller, uploaders, refresh).
# Cookies encrypted by a different backend (keyring v11) are unreadable, so a
# split here silently logs the profile out. Keep this the only literal.
COOKIE_BACKEND_ARG = "--password-store=basic"


def browser_profile_devtools_port(profile_id: str) -> int:
    digest = hashlib.sha1(profile_id.encode("utf-8")).hexdigest()
    return 40000 + (int(digest[:8], 16) % 10000)


def _is_cookie_db_valid(db_file: Path, platform: str) -> bool:
    """Check if an on-disk cookie DB has active, unexpired auth cookies for the platform.

    The whole stack launches Chrome with ``--password-store=basic`` (v10
    ciphertext). Cookies written by a keyring-backed launch (v11) cannot be
    decrypted by those processes, so a DB holding them is a logged-out profile
    even though the rows are present. Treating v11 as valid made cookie
    restore copy a poison backup over a good DB on every upload.
    """
    if not db_file.exists() or db_file.stat().st_size == 0:
        return False
    chrome_now = int((time.time() + 11644473600) * 1_000_000)
    plat = platform.lower()
    readable = "(length(value) > 0 OR substr(encrypted_value, 1, 3) = x'763130')"
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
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
                # Google session requires core auth cookies: both Google SSO credentials (SID/SAPISID)
                # and YouTube platform auth (__Secure-3PSID/LOGIN_INFO/SID) must be present.
                # A lone __Secure-3PSID on youtube without any Google SSO cookie indicates a revoked/expired session.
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


def facebook_cookies_authenticated(cookies: list[dict]) -> bool:
    """True only when both Facebook auth cookies are present and unexpired.

    One definition for DevTools, Playwright and ``document.cookie`` paths: a
    profile with ``c_user`` but an expired/missing ``xs`` is logged out, and
    treating it as logged in sent uploads into a composer they could not use.
    """
    now = time.time()
    seen = {"c_user": False, "xs": False}
    for cookie in cookies or []:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "")
        if name not in seen or seen[name]:
            continue
        if not (cookie.get("value") or cookie.get("encrypted_value")):
            continue
        raw_expiry = cookie.get("expires", cookie.get("expires_utc"))
        try:
            expiry = float(raw_expiry) if raw_expiry is not None else 0.0
        except (TypeError, ValueError):
            expiry = 0.0
        if expiry > 0:
            if expiry > 1e15:  # Chromium DB: microseconds since 1601
                expiry_seconds = expiry / 1_000_000 - 11644473600
            elif expiry > 1e11:  # milliseconds since epoch
                expiry_seconds = expiry / 1000
            else:  # seconds since epoch (CDP, Playwright)
                expiry_seconds = expiry
            if expiry_seconds <= now:
                continue
        seen[name] = True
    return seen["c_user"] and seen["xs"]


_REFRESH_MARKER = ".session_refresh_at"
_REFRESH_COOLDOWN_SECONDS = 24 * 3600


def _refresh_cooldown_active(profile_dir: Path) -> bool:
    try:
        marker = profile_dir / _REFRESH_MARKER
        return (time.time() - marker.stat().st_mtime) < _REFRESH_COOLDOWN_SECONDS
    except OSError:
        return False


def _mark_refresh_attempt(profile_dir: Path) -> None:
    try:
        (profile_dir / _REFRESH_MARKER).touch()
    except OSError:
        pass


def _profile_owner(profile_dir: Path):
    """Liveness of whatever process owns the profile dir (LIVE/DEAD/UNKNOWN)."""
    from sever.services.browser_broker import profile_liveness, scan_owned_processes

    try:
        owner = scan_owned_processes(profile_dir.parent).get(profile_dir.name)
    except Exception:
        return profile_liveness(profile_dir, None, lookup_failed=True)
    return profile_liveness(profile_dir, owner)


def cookies_replace_allowed(profile_dir: Path, *, require_torn: bool = False) -> bool:
    """True only when replacing ``Cookies`` cannot destroy a live session.

    ``require_torn`` additionally demands the active DB be missing or torn;
    callers that intentionally restore over a stale-but-intact DB pass False,
    but a live/unknown owner or a hot WAL always blocks the copy.
    """
    from sever.services.browser_broker import Liveness, restore_allowed

    owner = _profile_owner(profile_dir)
    if owner is not Liveness.DEAD:
        return False
    if cookies_wal_active(profile_dir):
        return False
    if not require_torn:
        return True
    return restore_allowed(profile_dir, owner, wal_active=False)


def _safe_to_restore(profile_dir: Path) -> bool:
    """Broker rule for replacing Cookies: dead owner, no WAL, DB missing/torn."""
    return cookies_replace_allowed(profile_dir, require_torn=True)


def backup_cookie_db_if_valid(cookie_db: Path, backup_db: Path, platform: str) -> bool:
    """Consistently snapshot a valid, quiesced Chrome cookie DB."""
    profile_dir = cookie_db.parent.parent
    from sever.services.browser_broker import Liveness

    if (
        cookies_wal_active(profile_dir)
        or _profile_owner(profile_dir) is not Liveness.DEAD
        or not _is_cookie_db_valid(cookie_db, platform)
    ):
        return False
    backup_db.parent.mkdir(parents=True, exist_ok=True)
    temp_db = None
    lock = None
    try:
        # ponytail: coordinates cooperating backup writers only; use a shared
        # profile lease if browser launches and restores also need exclusion.
        lock = sqlite3.connect(backup_db.parent / ".cookie_backup.lock", timeout=0)
        lock.execute("BEGIN EXCLUSIVE")
        before = cookie_db.stat()
        fd, temp_name = tempfile.mkstemp(prefix=f".{backup_db.name}.", dir=backup_db.parent)
        os.close(fd)
        temp_db = Path(temp_name)
        source = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
        try:
            destination = sqlite3.connect(temp_db)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        after = cookie_db.stat()
        if (
            (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns)
            or cookies_wal_active(profile_dir)
            or _profile_owner(profile_dir) is not Liveness.DEAD
            or not _is_cookie_db_valid(temp_db, platform)
        ):
            return False
        os.replace(temp_db, backup_db)
        return True
    except (OSError, sqlite3.Error):
        logger.debug("Failed creating cookie backup %s", backup_db, exc_info=True)
        return False
    finally:
        if lock is not None:
            lock.close()
        if temp_db is not None:
            try:
                temp_db.unlink(missing_ok=True)
            except OSError:
                pass


def restore_cookie_db_atomic(backup_db: Path, cookie_db: Path) -> bool:
    """Replace ``cookie_db`` with ``backup_db`` via a same-dir temp copy + os.replace.

    Caller must already have cleared the owner/WAL and missing/torn guards;
    this helper never decides whether a restore is safe. Copying to a temp
    file in the destination dir keeps the rename on one filesystem, so a
    reader either sees the old DB or the complete new one — never a partial
    cookie store. Neither cookie values nor backup contents are logged.
    """
    temp_db = None
    try:
        cookie_db.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{cookie_db.name}.", dir=cookie_db.parent)
        os.close(fd)
        temp_db = Path(temp_name)
        shutil.copy2(backup_db, temp_db)
        os.replace(temp_db, cookie_db)
        return True
    except OSError as exc:
        logger.warning("cookie restore failed for %s: %s", cookie_db, exc)
        return False
    finally:
        if temp_db is not None:
            try:
                temp_db.unlink(missing_ok=True)
            except OSError:
                pass


def _is_backup_too_old(bak: Path, max_age_seconds: float = 86400 * 30) -> bool:
    """Return True if backup cookie file does not exist or was modified longer ago than max_age_seconds."""
    if not bak.exists():
        logger.debug("browser_profile_sessions: backup %s not found", bak)
        return False
    try:
        st = bak.stat()
        effective_time = max(st.st_mtime, getattr(st, "st_ctime", 0.0))
        age = time.time() - effective_time
        if age > max_age_seconds:
            logger.warning(
                "browser_profile_sessions: backup cookie too old (%.0fs > %.0fs), treating as expired: %s",
                age, max_age_seconds, bak,
            )
            return True
    except OSError as exc:
        logger.warning("browser_profile_sessions: cannot stat backup %s: %s", bak, exc)
    return False


def tiktok_browser_profile_has_session(
    profile_path: str,
    devtools_port: int | None = None,
    *,
    allow_restore: bool = False,
) -> bool:
    """Return True when the profile carries an unexpired TikTok ``sessionid``.

    Used as a cheap pre-check before launching the uploader browser. It must
    NOT depend on decrypting the cookie value: on Chrome ≥80 with a Linux
    secret backend (KWallet / freedesktop portal / libsecret), ``sessionid``
    lives only in ``encrypted_value`` (v10/v11) and the legacy peanuts/
    saltysalt path returns garbage. Decryption is the browser's job at upload
    time — here we only confirm the cookie row is present and unexpired.

    The DevTools fast path is still tried first when *devtools_port* is set so
    callers that already have a live browser can confirm the session via
    Network.getCookies; on failure we fall back to the on-disk presence check.
    Read-only by default: an upload-readiness check must not write to the
    profile. Only a caller passing ``allow_restore=True`` may attempt a restore,
    and even then only into a missing/torn (<1024-byte) active DB with a dead
    owner and no hot WAL.
    """
    if devtools_port is not None and _read_tiktok_session_from_devtools(devtools_port):
        return True

    cookie_db = Path(profile_path) / "Default" / "Cookies"
    backup_db = Path(profile_path) / "Default" / "Cookies.last_valid.bak"
    legacy_bak = Path(profile_path) / "Default" / "Cookies.Cookies.bak"

    if cookies_wal_active(profile_path):
        # A live browser may be mid-write on the cookie DB — never copy over
        # or restore under it; the DevTools check above already confirmed the
        # session when a live browser exists.
        logger.info(
            "browser_profile_sessions: Cookies-wal active for %s — skipping on-disk restore/backup",
            profile_path,
        )
        return _is_cookie_db_valid(cookie_db, "tiktok")

    if _is_cookie_db_valid(cookie_db, "tiktok"):
        if backup_db.parent.exists():
            try:
                backup_cookie_db_if_valid(cookie_db, backup_db, "tiktok")
            except Exception:
                pass
        return True

    if not allow_restore:
        # Read-only caller (external upload readiness, upload pre-check): never
        # mutate the profile. A stale backup copied over an intact DB resurrects
        # sessions the platform already rejected.
        logger.debug("tiktok_browser_profile_has_session: read-only check for %s", profile_path)
        return False

    # require_torn adds the missing/<1024-byte rule on top of the owner/WAL
    # guard, so an intact active DB is never overwritten by a backup.
    if not cookies_replace_allowed(Path(profile_path), require_torn=True):
        logger.info(
            "browser_profile_sessions: refusing backup restore for %s — browser live/unknown, WAL hot, or DB intact",
            profile_path,
        )
        return False

    if _is_backup_too_old(backup_db):
        return False

    if _is_cookie_db_valid(backup_db, "tiktok"):
        if restore_cookie_db_atomic(backup_db, cookie_db):
            logger.info("tiktok_browser_profile_has_session: restored %s from backup", cookie_db.name)
            return True

    if _is_backup_too_old(legacy_bak):
        return False

    if _is_cookie_db_valid(legacy_bak, "tiktok"):
        if restore_cookie_db_atomic(legacy_bak, cookie_db):
            restore_cookie_db_atomic(legacy_bak, backup_db)
            logger.info("tiktok_browser_profile_has_session: restored %s from legacy backup", cookie_db.name)
            return True

    logger.debug("tiktok_browser_profile_has_session: no valid session in Cookies or backups for %s", profile_path)
    return False



def _read_facebook_session_from_devtools(port: int) -> str | None:
    """Read c_user/xs cookies from a live Chromium DevTools endpoint."""
    try:
        import requests
        import websocket
    except ImportError:
        return None

    try:
        pages = requests.get(f"http://127.0.0.1:{port}/json", timeout=1).json()
    except Exception:
        logger.debug("browser_profile_sessions: FB DevTools unavailable on port %s", port)
        return None

    websocket_url = None
    for target in pages if isinstance(pages, list) else []:
        candidate_url = str(target.get("url") or "")
        if candidate_url.startswith("https://www.facebook.com"):
            websocket_url = target.get("webSocketDebuggerUrl")
            if websocket_url:
                break
        if websocket_url is None and target.get("webSocketDebuggerUrl"):
            websocket_url = target.get("webSocketDebuggerUrl")
    if not websocket_url:
        return None

    ws = None
    try:
        ws = websocket.create_connection(websocket_url, timeout=2)
        ws.send(json.dumps({
            "id": 1,
            "method": "Network.getCookies",
            "params": {"urls": ["https://www.facebook.com/"]},
        }))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            response = json.loads(ws.recv())
            if response.get("id") != 1:
                continue
            cookies = response.get("result", {}).get("cookies", [])
            required = {
                str(cookie.get("name") or ""): str(cookie.get("value") or "")
                for cookie in cookies
                if str(cookie.get("name") or "") in {"c_user", "xs"}
            }
            if required.get("c_user") and required.get("xs"):
                return required["c_user"]
            return None
    except Exception as exc:
        logger.debug("browser_profile_sessions: FB DevTools cookie read failed on port %s: %s", port, exc)
        return None
    finally:
        if ws is not None:
            ws.close()


def read_facebook_session_from_browser_profile(profile_path: str, devtools_port: int | None = None) -> str | None:
    """Return the Facebook ``c_user`` value when the profile carries a
    valid session (both ``c_user`` and ``xs`` must exist), else None.

    Tries the live DevTools endpoint first when *devtools_port* is set,
    then falls back to the on-disk cookie DB.
    """
    if devtools_port is not None:
        session_cookie = _read_facebook_session_from_devtools(devtools_port)
        if session_cookie:
            return session_cookie

    cookie_db = Path(profile_path) / "Default" / "Cookies"
    if not cookie_db.exists():
        return None

    try:
        conn = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
        try:
            chrome_now = int((time.time() + 11644473600) * 1_000_000)
            rows = conn.execute(
                "SELECT name, value, encrypted_value FROM cookies "
                "WHERE host_key LIKE ? AND name IN (?, ?) "
                "AND (expires_utc > ? OR expires_utc = 0)",
                ("%facebook.com", "c_user", "xs", chrome_now),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("browser_profile_sessions: failed to read FB cookies from %s: %s", cookie_db, exc)
        return None

    required: dict[str, str] = {}
    for name, value, encrypted_value in rows:
        cookie_name = str(name)
        if isinstance(value, str) and value:
            required[cookie_name] = value
            continue
        if isinstance(encrypted_value, bytes) and encrypted_value:
            decrypted = _decrypt_chrome_cookie(encrypted_value)
            if decrypted:
                required[cookie_name] = decrypted
            continue

    if required.get("c_user") and required.get("xs"):
        return required["c_user"]
    return None


def read_tiktok_session_from_browser_profile(profile_path: str, devtools_port: int | None = None) -> str | None:
    if devtools_port is not None:
        session_id = _read_tiktok_session_from_devtools(devtools_port)
        if session_id:
            return session_id

    cookie_db = Path(profile_path) / "Default" / "Cookies"
    if not cookie_db.exists():
        return None

    try:
        conn = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
        try:
            chrome_now = int((time.time() + 11644473600) * 1_000_000)
            row = conn.execute(
                """
                SELECT value, encrypted_value
                FROM cookies
                WHERE host_key LIKE '%tiktok%'
                  AND name = 'sessionid'
                  AND (expires_utc > ? OR expires_utc = 0)
                ORDER BY expires_utc DESC
                LIMIT 1
                """,
                (chrome_now,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("chrome_cookie_sync: failed to read TikTok cookies from %s: %s", cookie_db, exc)
        return None

    if row is None:
        return None
    if row[0]:
        return str(row[0])
    return _decrypt_chrome_cookie(row[1])


def _read_tiktok_session_from_devtools(port: int) -> str | None:
    try:
        import requests
        import websocket
    except ImportError:
        return None

    try:
        pages = requests.get(f"http://127.0.0.1:{port}/json", timeout=1).json()
    except Exception:
        logger.debug("browser_profile_sessions: DevTools unavailable on port %s", port)
        return None

    page = next((item for item in pages if item.get("webSocketDebuggerUrl")), None)
    if not page:
        return None

    ws = None
    try:
        ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=2)
        ws.send(json.dumps({"id": 1, "method": "Network.getCookies", "params": {"urls": ["https://www.tiktok.com/"]}}))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            response = json.loads(ws.recv())
            if response.get("id") != 1:
                continue
            cookies = response.get("result", {}).get("cookies", [])
            for cookie in cookies:
                if cookie.get("name") == "sessionid" and cookie.get("value"):
                    return str(cookie["value"])
            return None
    except Exception as exc:
        logger.warning("chrome_cookie_sync: DevTools cookie read failed on port %s: %s", port, exc)
        return None
    finally:
        if ws is not None:
            ws.close()


def _decrypt_chrome_cookie(encrypted_value: bytes) -> str | None:
    if not encrypted_value:
        return None
    if not encrypted_value.startswith(b"v10") and not encrypted_value.startswith(b"v11"):
        try:
            return encrypted_value.decode("utf-8")
        except UnicodeDecodeError:
            return None

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        logger.warning("chrome_cookie_sync: cryptography package is required to decrypt Chrome cookies")
        return None

    payload = encrypted_value[3:]
    if not payload or len(payload) % 16 != 0:
        return None
    key = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, dklen=16)
    iv = b" " * 16
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    decrypted = decryptor.update(payload) + decryptor.finalize()
    pad = decrypted[-1]
    if pad < 1 or pad > 16:
        return None
    raw = decrypted[:-pad]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        if len(raw) > 32:
            try:
                return raw[32:].decode("utf-8")
            except UnicodeDecodeError:
                pass
    return None


def _profile_browser_in_use(profile_id: str) -> bool:
    """True when a browser is already bound to this profile's devtools port or reserved in Redis.

    A live port or active reservation means either an interactive session opened via the controller
    or an upload in flight — touching the profile dir in that state would let
    a second Chromium instance bind the same user-data-dir and corrupt the
    cookie database.
    """
    import socket

    try:
        import redis as _sync_redis
        from sever.config.static import get_redis_url
        from sever.core.keys import browser_profile_key
        r = _sync_redis.Redis.from_url(get_redis_url(), socket_connect_timeout=1, socket_timeout=1)
        if r.exists(f"{browser_profile_key(profile_id)}:reserved_by"):
            return True
        h_res = r.hget(browser_profile_key(profile_id), "browser_reserved_by")
        if h_res and h_res.decode("utf-8", "ignore").strip():
            return True
    except Exception:
        pass

    port = browser_profile_devtools_port(profile_id)
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=0.3)
        sock.close()
        return True
    except Exception:
        return False


_SQLITE_JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"


def cookies_wal_active(profile_path: str | Path) -> bool:
    """True when a live Chromium may still hold the Cookies DB open.

    Checks BOTH SQLite journal modes:
      - non-empty ``Cookies-wal`` (WAL mode, writer mid-checkpoint);
      - hot ``Cookies-journal`` (rollback journal with active magic header;
        SQLite PERSIST mode zeroes the 8-byte header upon commit without
        unlinking the file, so size > 0 alone falsely flags inactive journals).

    Copying or overwriting ``Cookies`` in either state produces a
    corrupt/inconsistent backup.
    """
    default_dir = Path(profile_path) / "Default"
    wal = default_dir / "Cookies-wal"
    try:
        if wal.exists() and wal.stat().st_size > 0:
            return True
    except OSError:
        pass

    journal = default_dir / "Cookies-journal"
    try:
        if journal.exists() and journal.stat().st_size >= 8:
            with open(journal, "rb") as f:
                header = f.read(8)
            if header == _SQLITE_JOURNAL_MAGIC:
                return True
    except OSError:
        pass

    return False


# ---------------------------------------------------------------------------
# Channel display-name auto-discovery
# ---------------------------------------------------------------------------
# The browser_profiles.name column starts as whatever the operator typed when
# adding the profile. During each 12h session refresh the profile is already
# logged in inside headless Chromium, so we visit the platform's own "me"
# page and read the authoritative display name, then persist it to SQLite
# (name + config.display_name) and re-project it to Redis so the web UI and
# workers all see the corrected name.

_GENERIC_NAME_FALLBACKS = {"", "youtube", "tiktok", "facebook", "login", "home", "feed", "404 not found", "not found", "404"}

_TITLE_SUFFIXES = (" - YouTube", " | TikTok", " ｜ TikTok", " | Facebook", " ｜ Facebook")


def _clean_channel_name(raw: object) -> str | None:
    """Normalise a scraped display name; None when it is not a usable name."""
    if not raw:
        return None
    name = re.sub(r"\s+", " ", str(raw)).strip()
    name = re.sub(r"^\(\d+\+?\)\s*", "", name).strip()
    if not name or len(name) > 100:
        return None
    lowered = name.lower()
    for suffix in _TITLE_SUFFIXES:
        if lowered.endswith(suffix.lower()):
            name = name[: -len(suffix)].strip(" -｜|")
            lowered = name.lower()
            break
    if not name or lowered in _GENERIC_NAME_FALLBACKS:
        return None
    if not any(c.isalnum() for c in name):
        return None
    return name


def _parse_tiktok_profile_title(title: str | None) -> str | None:
    """TikTok profile <title>: 'Nickname (@handle) ｜ TikTok' → 'Nickname'."""
    if not title:
        return None
    match = re.match(r"^(.*?)\s*\(@[^)]+\)\s*(?:[|｜].*)?$", title)
    return match.group(1) if match else None


async def _extract_channel_display_name(page: object, platform: str) -> str | None:
    """Navigate the signed-in profile to its own channel page and scrape the name.

    Every failure path returns None — the refresh cycle must never turn a
    naming hiccup into a session failure.
    """
    plat = platform.lower()
    try:
        if plat == "youtube":
            # youtube.com/@me redirects to the signed-in channel's own page;
            # og:title there is the bare channel name.
            await page.goto("https://www.youtube.com/@me", wait_until="load", timeout=30000)
            await page.wait_for_timeout(1500)
            if "/@" not in page.url:
                return None
            raw = await page.evaluate(
                "document.querySelector('meta[property=\"og:title\"]')?.content"
                " || document.querySelector('#page-header h1, ytd-channel-name #text, #channel-title')?.textContent"
            )
            if not raw:
                raw = await page.title()
            return _clean_channel_name(raw)
        if plat == "tiktok":
            await page.goto("https://www.tiktok.com/@me", wait_until="load", timeout=30000)
            await page.wait_for_timeout(1500)
            if "login" in page.url:
                return None
            raw = await page.evaluate(
                "document.querySelector('h1[data-e2e=\"user-title\"], h2[data-e2e=\"user-title\"]')?.textContent"
            )
            if not raw:
                raw = _parse_tiktok_profile_title(await page.title())
            return _clean_channel_name(raw)
        if plat == "facebook":
            # Login profiles only — page profiles share the parent dir, so
            # facebook.com/me resolves to the personal account, not the page.
            await page.goto("https://www.facebook.com/me", wait_until="load", timeout=30000)
            await page.wait_for_timeout(1500)
            if "login" in page.url or "checkpoint" in page.url:
                return None
            raw = await page.evaluate("document.querySelector('meta[property=\"og:title\"]')?.content")
            if not raw:
                raw = await page.title()
            return _clean_channel_name(raw)
    except Exception as exc:
        logger.debug("display-name extraction failed for %s: %s", platform, exc)
    return None


async def _sync_browser_profile_projection(profile_id: str) -> None:
    """Re-project the renamed profile to Redis (best-effort, never raises)."""
    try:
        from sever.config.dynamic import _get_dynamic_redis
        from sever.services.admin_config import AdminConfigService

        service = AdminConfigService(redis=_get_dynamic_redis())
        await service.project_browser_profile(profile_id)
    except Exception as exc:
        logger.debug("display-name: redis projection skipped for %s: %s", profile_id, exc)


async def _persist_channel_display_name(profile_id: str, platform: str, display_name: str) -> bool:
    """Write the scraped name into browser_profiles (SQLite + Redis projection)."""
    from sever.data.db import BrowserProfilesDB

    record = BrowserProfilesDB.get(profile_id)
    if not record:
        return False
    cfg = dict(record.get("config") or {})
    if platform.lower() == "facebook" and cfg.get("facebook_role") == "page":
        return False

    old_name = str(record.get("name") or "")
    if cfg.get("display_name") and old_name != cfg.get("display_name"):
        # Operator renamed the profile after the last auto-update — keep it.
        logger.debug(
            "display-name: %s manually renamed (%r != auto %r) — keeping operator name",
            profile_id, old_name, cfg.get("display_name"),
        )
        return False

    cfg["display_name"] = display_name
    cfg["display_name_updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if display_name != old_name:
        logger.info("display-name: %s (%s) renamed %r -> %r", profile_id, platform, old_name, display_name)
    BrowserProfilesDB.update(profile_id, name=display_name, config=cfg)
    await _sync_browser_profile_projection(profile_id)
    return True


async def refresh_profile_session(platform: str, profile_id: str, profile_path: str | None = None) -> bool:
    """Proactively ping platform studio in headless mode to renew session tokens
    and create automatic backup of the working cookie database.
    """
    import os
    import shutil
    from pathlib import Path
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.warning("refresh_profile_session: playwright not installed")
        return False

    if _profile_browser_in_use(profile_id):
        logger.info(
            "refresh_profile_session: profile %s (%s) is in use by a live browser — skipping refresh",
            profile_id, platform,
        )
        return False

    pdir = profile_path or f"data/browser_profiles/{profile_id}"
    pdir_path = Path(pdir)
    if not pdir_path.exists() and not pdir_path.is_absolute():
        alt = Path(__file__).resolve().parents[2] / pdir
        if alt.exists():
            pdir_path = alt
    if not pdir_path.exists():
        return False

    # Only clear stale singleton files when no browser holds the profile —
    # deleting them under a running Chromium lets a second instance corrupt
    # the shared cookie DB. The port/Redis check above misses browsers opened
    # without a devtools port, so ask the broker about the real owner.
    from sever.services.browser_broker import Liveness

    owner = _profile_owner(pdir_path)
    if owner is Liveness.LIVE:
        logger.info(
            "refresh_profile_session: %s (%s) is owned by a live process — skipping refresh",
            profile_id, platform,
        )
        return False
    if owner is Liveness.UNKNOWN:
        logger.warning(
            "refresh_profile_session: %s (%s) ownership unknown — refusing to touch the profile",
            profile_id, platform,
        )
        return False
    for f in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
        lp = pdir_path / f
        if lp.exists():
            try:
                os.remove(lp)
            except Exception:
                pass

    cookie_db = pdir_path / "Default" / "Cookies"
    backup_db = pdir_path / "Default" / "Cookies.last_valid.bak"
    legacy_bak = pdir_path / "Default" / "Cookies.Cookies.bak"

    # ponytail: active sessions stay valid for months unless challenged by
    # anti-bot checks — and a headless ping is itself such a challenge. Trust
    # the on-disk DB first; only browse when it is actually invalid. Facebook
    # is included: every refresh launches a fresh Chromium with the server UA,
    # which FB reports to the phone as a login request.
    platform_key = platform.lower()
    if platform_key in {"youtube", "tiktok", "facebook"}:
        if _is_cookie_db_valid(cookie_db, platform_key):
            if not cookies_wal_active(pdir_path):
                backup_cookie_db_if_valid(cookie_db, backup_db, platform_key)
                logger.info("refresh_profile_session: preserved valid %s session from local DB for %s", platform_key, profile_id)
            return True
        elif not _is_backup_too_old(backup_db, 86400 * 30) and _is_cookie_db_valid(backup_db, platform_key):
            if not _safe_to_restore(pdir_path):
                logger.info(
                    "refresh_profile_session: %s backup restore unsafe right now — skipping",
                    profile_id,
                )
                return False
            if not restore_cookie_db_atomic(backup_db, cookie_db):
                return False
            logger.info("refresh_profile_session: restored %s session from valid backup for %s", platform_key, profile_id)
            return True

    # A profile that just failed a refresh (or was refreshed) stays on cooldown:
    # sweeping it every 12h would launch a new server-side login each cycle,
    # which the platforms report to the owner as login requests.
    if _refresh_cooldown_active(pdir_path):
        logger.info(
            "refresh_profile_session: %s (%s) refreshed recently — skipping browser launch",
            profile_id, platform,
        )
        return False
    _mark_refresh_attempt(pdir_path)

    url_map = {
        "tiktok": "https://www.tiktok.com/tiktokstudio/content",
        "youtube": "https://studio.youtube.com",
        "facebook": "https://business.facebook.com/latest/home",
    }
    target_url = url_map.get(platform.lower(), "https://www.google.com")

    try:
        from sever.config.static import get_browser_headless_mode
        from sever.browser_controller.worker import _ensure_display_env

        headless = get_browser_headless_mode()
        if not headless:
            _ensure_display_env()
        async with async_playwright() as p:
            chrome_bin = shutil.which("google-chrome") or "/opt/google/chrome/chrome"
            launch_kwargs = {
                "user_data_dir": str(pdir_path),
                "headless": headless,
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    # Same cookie-encryption backend as browser_controller and
                    # the uploaders. Mixing keyring (v11) and basic (v10) makes
                    # a valid Cookies DB unreadable and looks like a logout.
                    COOKIE_BACKEND_ARG,
                ],
                "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.7871.181 Safari/537.36",
            }
            if chrome_bin and Path(chrome_bin).exists():
                launch_kwargs["executable_path"] = chrome_bin

            context = await p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else await context.new_page()
            try:
                await page.goto(target_url, wait_until="load", timeout=30000)
                for _ in range(8):
                    curr = page.url.lower()
                    if platform == "youtube" and "accounts.google.com" in curr and "passive=true" in curr:
                        await page.wait_for_timeout(1000)
                    else:
                        break
                await page.wait_for_timeout(2000)
                curr = page.url.lower()
                is_valid = True
                if platform == "tiktok":
                    is_valid = "login" not in curr and "tiktokstudio/content" in curr
                elif platform == "youtube":
                    is_valid = "signin" not in curr and "accounts.google.com" not in curr and "studio.youtube.com" in curr
                elif platform == "facebook":
                    is_valid = "login" not in curr and "checkpoint" not in curr and "business.facebook.com" in curr

                if is_valid and _is_cookie_db_valid(cookie_db, platform):
                    if cookies_wal_active(pdir_path):
                        # Our own headless browser may still be mid-checkpoint;
                        # copying now would snapshot a torn DB. Skip — the next
                        # refresh cycle (12h) will back up a quiesced DB.
                        logger.info(
                            "refresh_profile_session: Cookies-wal active for %s (%s) — skip backup this cycle",
                            profile_id, platform,
                        )
                    else:
                        backup_cookie_db_if_valid(cookie_db, backup_db, platform)
                        logger.info("refresh_profile_session: successfully refreshed and backed up cookies for %s (%s)", profile_id, platform)
                else:
                    logger.warning("refresh_profile_session: profile %s (%s) requires login (url=%s)", profile_id, platform, curr)
                    # Safe rollback: ONLY overwrite if backup has valid auth cookies
                    # and is fresh (<48h), AND active DB was wiped/corrupted (<1024 bytes).
                    # If active DB already exists and server rejected it, rolling back
                    # the same backup causes an infinite failed loop.
                    if not cookies_replace_allowed(pdir_path):
                        logger.info(
                            "refresh_profile_session: no safe rollback for %s — browser live/unknown or WAL hot",
                            profile_id,
                        )
                    elif not _is_backup_too_old(backup_db, 86400 * 30) and _is_cookie_db_valid(backup_db, platform):
                        try:
                            if not cookie_db.exists() or cookie_db.stat().st_size < 1024:
                                restore_cookie_db_atomic(backup_db, cookie_db)
                                logger.info("refresh_profile_session: rolled back %s from valid backup after failed refresh", cookie_db)
                            else:
                                logger.info("refresh_profile_session: active DB exists but rejected by server; manual login required for %s", profile_id)
                        except Exception as rb_exc:
                            logger.warning("refresh_profile_session: failed rollback for %s: %s", cookie_db, rb_exc)
                    elif not _is_backup_too_old(legacy_bak, 86400 * 30) and _is_cookie_db_valid(legacy_bak, platform):
                        try:
                            if not cookie_db.exists() or cookie_db.stat().st_size < 1024:
                                restore_cookie_db_atomic(legacy_bak, cookie_db)
                                restore_cookie_db_atomic(legacy_bak, backup_db)
                                logger.info("refresh_profile_session: recovered %s from legacy backup after failed refresh", cookie_db)
                            else:
                                logger.info("refresh_profile_session: active DB exists but rejected by server; manual login required for %s", profile_id)
                        except Exception as rb_exc:
                            logger.warning("refresh_profile_session: failed legacy recovery for %s: %s", cookie_db, rb_exc)

                if is_valid:
                    # ponytail: Do not let headless scrape override operator-assigned profile names
                    # because @me landing pages can capture trending feed titles or 404s.
                    pass

                return is_valid
            finally:
                await context.close()
    except Exception as exc:
        logger.warning("refresh_profile_session failed for %s (%s): %s", profile_id, platform, exc)
        # Restoring a backup is a broker decision: owner DEAD, no WAL, and the
        # active DB missing/torn. A failed ping proves none of that.
        if not _safe_to_restore(pdir_path):
            logger.info(
                "refresh_profile_session: no restore for %s (owner alive/unknown, WAL active, or DB intact)",
                profile_id,
            )
            return False
        if not _is_backup_too_old(backup_db, 86400 * 30) and _is_cookie_db_valid(backup_db, platform):
            restore_cookie_db_atomic(backup_db, cookie_db)
            logger.info("refresh_profile_session: rolled back %s from valid backup after exception", cookie_db)
        elif not _is_backup_too_old(legacy_bak, 86400 * 30) and _is_cookie_db_valid(legacy_bak, platform):
            restore_cookie_db_atomic(legacy_bak, cookie_db)
            logger.info("refresh_profile_session: recovered %s from legacy backup after exception", cookie_db)
        return False


async def refresh_tiktok_profile_session(profile_id: str, profile_path: str | None = None) -> bool:
    return await refresh_profile_session("tiktok", profile_id, profile_path)


def _browser_profile_rows() -> list[tuple[str, str, str, dict]]:
    """Return (id, platform, name, config) for every login profile, skipping FB pages."""
    import sqlite3

    from sever.data.db import _DB_PATH as db_path
    if not Path(db_path).exists():
        logger.warning("browser profile scan: DB not found at %s", db_path)
        return []

    profiles: list[tuple[str, str, str, dict]] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT id, platform, name, config FROM browser_profiles").fetchall()
            for r in rows:
                pid, platform, name = str(r[0]), str(r[1] or ""), str(r[2] or "")
                if not platform:
                    continue
                try:
                    parsed = json.loads(r[3] or "{}") if r[3] else {}
                    cfg = parsed if isinstance(parsed, dict) else {}
                except Exception:
                    cfg = {}
                if platform.lower() == "facebook" and cfg.get("facebook_role") == "page":
                    continue
                profiles.append((pid, platform, name, cfg))
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("browser profile scan: DB read error: %s", exc)
        return []
    return profiles

def _resolve_contained_profile_dir(pid: str, cfg: dict) -> Path | None:
    """Resolve profile dir inside data/browser_profiles (blocks traversal/symlink escape)."""
    roots = [Path("data/browser_profiles"), Path(__file__).resolve().parents[2] / "data" / "browser_profiles"]
    raw = str(cfg.get("profile_path") or cfg.get("path") or f"data/browser_profiles/{pid}").strip()
    for base in roots:
        if not base.exists():
            continue
        base_real = base.resolve()
        cand = Path(raw) if Path(raw).is_absolute() else (base.parent.parent / raw if base != roots[0] else Path(raw))
        if not cand.exists():
            continue
        cand_real = cand.resolve()
        if base_real in cand_real.parents:
            return cand_real
    return None

def backup_all_browser_profiles() -> dict[str, bool]:
    """Snapshot valid cookie DBs without launching any browser.

    Refreshes backup file mtime inside the 30-day restore window; does not
    renew server-side session expiry.
    """
    results: dict[str, bool] = {}
    for pid, platform, _, cfg in _browser_profile_rows():
        pdir = _resolve_contained_profile_dir(pid, cfg)
        if pdir is None:
            continue
        cookie_db = pdir / "Default" / "Cookies"
        backup_db = pdir / "Default" / "Cookies.last_valid.bak"
        try:
            results[f"{platform}:{pid}"] = backup_cookie_db_if_valid(cookie_db, backup_db, platform)
        except Exception as exc:
            logger.warning("backup_all_browser_profiles: %s (%s) failed: %s", pid, platform, exc)
            results[f"{platform}:{pid}"] = False
    return results

async def refresh_all_browser_profiles() -> dict[str, bool]:
    """Scan all browser profiles in DB (TikTok, YouTube, Facebook) and refresh their sessions."""
    results = {}
    for pid, platform, _, cfg in _browser_profile_rows():
        # The configured profile_path is authoritative: refreshing the default
        # data/browser_profiles/<id> would renew a different (or missing) dir.
        pdir = _resolve_contained_profile_dir(pid, cfg)
        results[f"{platform}:{pid}"] = await refresh_profile_session(
            platform, pid, str(pdir) if pdir is not None else None
        )
    return results


async def refresh_all_tiktok_profiles() -> dict[str, bool]:
    """Backward compatibility alias."""
    return await refresh_all_browser_profiles()

