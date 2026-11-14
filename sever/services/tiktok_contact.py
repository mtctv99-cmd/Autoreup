"""Contact info (email / phone) of a TikTok account, read from its own session.

TikTok masks the values server-side (``t***1@gmail.com``), so this is identity
confirmation, not a source of full addresses. The data comes from the profile's
own Chrome cookies, so a profile that is logged out returns nothing.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

_INFO_URL = "https://www.tiktok.com/passport/web/account/info/?aid=1459"
_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _session_cookies(profile_dir: Path) -> dict[str, str]:
    db = profile_dir / "Default" / "Cookies"
    if not db.exists():
        return {}
    from sever.services.browser_profile_sessions import _decrypt_chrome_cookie

    jar: dict[str, str] = {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        for name, encrypted, value in conn.execute(
            "SELECT name, encrypted_value, value FROM cookies WHERE host_key LIKE '%tiktok.com%'"
        ):
            plain = value or (_decrypt_chrome_cookie(encrypted) if encrypted else "")
            if plain:
                jar[name] = plain
    except sqlite3.Error:
        logger.debug("TikTok cookie read failed for %s", profile_dir, exc_info=True)
    finally:
        conn.close()
    return jar


def fetch(profile_dir: Path) -> dict[str, str]:
    """Return {'account_email', 'account_mobile', 'account_handle'}; empty when unknown."""
    cookies = _session_cookies(profile_dir)
    if "sessionid" not in cookies:
        return {}
    try:
        import requests

        response = requests.get(
            _INFO_URL,
            cookies=cookies,
            headers={"User-Agent": _UA},
            timeout=15,
        )
        data = response.json().get("data") or {}
    except Exception:
        logger.debug("TikTok account info request failed for %s", profile_dir, exc_info=True)
        return {}
    if not data.get("user_id_str"):
        return {}
    return {
        "account_email": str(data.get("email") or ""),
        "account_mobile": str(data.get("mobile") or ""),
        "account_handle": str(data.get("username") or data.get("screen_name") or ""),
    }
