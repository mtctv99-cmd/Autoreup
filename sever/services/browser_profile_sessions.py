from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def browser_profile_devtools_port(profile_id: str) -> int:
    digest = hashlib.sha1(profile_id.encode("utf-8")).hexdigest()
    return 40000 + (int(digest[:8], 16) % 10000)


def tiktok_browser_profile_has_session(profile_path: str, devtools_port: int | None = None) -> bool:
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
    """
    if devtools_port is not None and _read_tiktok_session_from_devtools(devtools_port):
        return True

    cookie_db = Path(profile_path) / "Default" / "Cookies"
    if not cookie_db.exists():
        return False

    # Chrome stores expires_utc as microseconds since 1601-01-01 UTC.
    chrome_now = int((time.time() + 11644473600) * 1_000_000)
    try:
        conn = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
        try:
            row = conn.execute(
                """
                SELECT 1
                FROM cookies
                WHERE host_key LIKE '%tiktok%'
                  AND name = 'sessionid'
                  AND expires_utc > ?
                  AND (length(value) > 0 OR length(encrypted_value) > 0)
                LIMIT 1
                """,
                (chrome_now,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning(
            "tiktok_browser_profile_has_session: failed to read TikTok cookies from %s: %s",
            cookie_db,
            exc,
        )
        return False

    return row is not None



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
            rows = conn.execute(
                "SELECT name, value, encrypted_value FROM cookies "
                "WHERE host_key LIKE ? AND name IN (?, ?)",
                ("%facebook.com", "c_user", "xs"),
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
            row = conn.execute(
                """
                SELECT value, encrypted_value
                FROM cookies
                WHERE host_key LIKE '%tiktok%'
                  AND name = 'sessionid'
                ORDER BY expires_utc DESC
                LIMIT 1
                """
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
    try:
        return decrypted[:-pad].decode("utf-8")
    except UnicodeDecodeError:
        return None
