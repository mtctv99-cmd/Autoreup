"""Tests for browser_profile_sessions: TikTok session presence checks.

Regression: on Linux Chrome ≥80, sessionid is stored only as
``encrypted_value``. The pre-check does not decrypt (that is the browser's job
at upload time), but it must require the v10 ``--password-store=basic``
ciphertext every launch path uses. A v11 keyring cookie is structurally
present yet undecryptable, and treating it as valid restored a poison backup
over the live DB on every upload.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from sever.services.browser_profile_sessions import (
    COOKIE_BACKEND_ARG,
    _is_cookie_db_valid,
    backup_cookie_db_if_valid,
    cookies_replace_allowed,
    read_facebook_session_from_browser_profile,
    read_tiktok_session_from_browser_profile,
    tiktok_browser_profile_has_session,
)


# Chrome stores ``expires_utc`` in microseconds since 1601-01-01.
_CHROME_EPOCH_OFFSET_SECONDS = 11644473600


def _chrome_expiry_microseconds(seconds_from_now: int) -> int:
    return int((time.time() + seconds_from_now + _CHROME_EPOCH_OFFSET_SECONDS) * 1_000_000)


def _build_chrome_cookies_db(
    profile_path: Path,
    *,
    rows: list[tuple[str, str, str, bytes, int]],
) -> Path:
    """Create a Chrome-shaped Cookies sqlite at ``<profile>/Default/Cookies``.

    Each *row* is ``(host_key, name, value, encrypted_value, expires_utc)``.
    Schema mirrors Chrome 80+ on Linux: cookies have an ``expires_utc`` column.
    """
    default_dir = profile_path / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    db_path = default_dir / "Cookies"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE cookies (
                host_key TEXT,
                name TEXT,
                value TEXT,
                encrypted_value BLOB,
                expires_utc INTEGER
            )
            """
        )
        conn.executemany(
            "INSERT INTO cookies(host_key, name, value, encrypted_value, expires_utc) VALUES (?,?,?,?,?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_has_session_returns_true_when_v10_basic_sessionid_is_present(tmp_path: Path) -> None:
    """A v10 (``--password-store=basic``) session cookie counts as a live session.

    Every launch path in the stack uses the basic backend, so v10 is the only
    ciphertext those Chrome processes can actually decrypt at upload time.
    """
    profile = tmp_path / "tt-profile"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "sessionid",
                "",  # Chrome ≥80 does not store plain value
                b"v10" + b"\x00" * 80,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),  # +30 days
            ),
        ],
    )

    assert tiktok_browser_profile_has_session(str(profile)) is True


def test_has_session_rejects_v11_keyring_sessionid(tmp_path: Path) -> None:
    """A v11 (OS-keyring) cookie is unreadable by the basic-backend launch.

    Accepting it made ``restore_cookies_if_invalid`` copy the v11 backup over
    the live DB on every upload, so the profile could never stay logged in.
    """
    profile = tmp_path / "tt-profile-v11"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "sessionid",
                "",
                b"v11" + b"\x00" * 80,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),
            ),
        ],
    )

    assert tiktok_browser_profile_has_session(str(profile)) is False


def test_has_session_returns_false_when_sessionid_is_missing(tmp_path: Path) -> None:
    profile = tmp_path / "tt-profile-empty"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "ttwid",
                "",
                b"v11" + b"\x00" * 32,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),
            ),
        ],
    )

    assert tiktok_browser_profile_has_session(str(profile)) is False


def test_has_session_returns_false_when_sessionid_is_expired(tmp_path: Path) -> None:
    """An expired sessionid row should not be treated as a live session.

    Chrome leaves expired rows in the cookie store until garbage-collection,
    so the pre-check must verify ``expires_utc > now`` to avoid resurrecting
    profiles that were logged out months ago.
    """
    profile = tmp_path / "tt-profile-expired"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "sessionid",
                "",
                b"v11" + b"\x00" * 80,
                _chrome_expiry_microseconds(-60),  # expired one minute ago
            ),
        ],
    )

    assert tiktok_browser_profile_has_session(str(profile)) is False


def test_has_session_returns_false_when_cookies_db_missing(tmp_path: Path) -> None:
    profile = tmp_path / "no-cookies"
    profile.mkdir()

    assert tiktok_browser_profile_has_session(str(profile)) is False


def test_facebook_session_requires_both_unexpired_auth_cookies(tmp_path: Path) -> None:
    profile = tmp_path / "fb-profile"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (".facebook.com", "c_user", "id-1", b"", _chrome_expiry_microseconds(3600)),
            (".facebook.com", "xs", "token", b"", _chrome_expiry_microseconds(3600)),
        ],
    )
    cookie_db = profile / "Default" / "Cookies"
    assert _is_cookie_db_valid(cookie_db, "facebook") is True
    assert read_facebook_session_from_browser_profile(str(profile)) == "id-1"


def test_facebook_session_rejects_missing_or_expired_cookie(tmp_path: Path) -> None:
    profile = tmp_path / "fb-invalid"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (".facebook.com", "c_user", "id-1", b"", _chrome_expiry_microseconds(3600)),
            (".facebook.com", "xs", "token", b"", _chrome_expiry_microseconds(-60)),
        ],
    )
    cookie_db = profile / "Default" / "Cookies"
    assert _is_cookie_db_valid(cookie_db, "facebook") is False
    assert read_facebook_session_from_browser_profile(str(profile)) is None


def test_read_tiktok_session_rejects_expired_cookie(tmp_path: Path) -> None:
    profile = tmp_path / "tt-expired-read"
    _build_chrome_cookies_db(
        profile,
        rows=[(".tiktok.com", "sessionid", "expired", b"", _chrome_expiry_microseconds(-60))],
    )
    assert read_tiktok_session_from_browser_profile(str(profile)) is None


def test_backup_keeps_previous_good_db_when_active_invalid_or_busy(tmp_path: Path) -> None:
    profile = tmp_path / "backup-guard"
    active = _build_chrome_cookies_db(
        profile,
        rows=[(".tiktok.com", "sessionid", "good", b"", _chrome_expiry_microseconds(3600))],
    )
    backup = profile / "Default" / "Cookies.last_valid.bak"
    assert backup_cookie_db_if_valid(active, backup, "tiktok") is True
    good_backup = backup.read_bytes()

    conn = sqlite3.connect(active)
    conn.execute("DELETE FROM cookies")
    conn.commit()
    conn.close()
    assert backup_cookie_db_if_valid(active, backup, "tiktok") is False
    assert backup.read_bytes() == good_backup

    conn = sqlite3.connect(active)
    conn.execute(
        "INSERT INTO cookies VALUES (?, ?, ?, ?, ?)",
        (".tiktok.com", "sessionid", "good", b"", _chrome_expiry_microseconds(3600)),
    )
    conn.commit()
    conn.close()
    (profile / "Default" / "Cookies-journal").write_bytes(b"busy")
    assert backup_cookie_db_if_valid(active, backup, "tiktok") is False
    assert backup.read_bytes() == good_backup


def test_read_tiktok_session_returns_plain_value_when_set(tmp_path: Path) -> None:
    """Old-style profiles that still hold a plain ``value`` keep working."""
    profile = tmp_path / "tt-plain"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "sessionid",
                "plain-sid-abc",
                b"",
                _chrome_expiry_microseconds(60 * 60),
            ),
        ],
    )

    assert read_tiktok_session_from_browser_profile(str(profile)) == "plain-sid-abc"


def test_has_session_is_read_only_when_active_db_is_intact(tmp_path: Path) -> None:
    """An intact active Cookies DB must never be overwritten from a stale backup."""
    profile = tmp_path / "tt-corrupted"
    active_db = _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "ttwid",
                "",
                b"v11" + b"\x00" * 32,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),
            ),
        ],
    )
    backup_db = profile / "Default" / "Cookies.last_valid.bak"
    # Build valid backup
    backup_profile = tmp_path / "tt-backup-src"
    _build_chrome_cookies_db(
        backup_profile,
        rows=[
            (
                ".tiktok.com",
                "sessionid",
                "",
                b"v10" + b"\x00" * 80,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),
            ),
        ],
    )
    import shutil
    shutil.copy2(backup_profile / "Default" / "Cookies", backup_db)

    # Default call is read-only; even allow_restore refuses an intact DB.
    assert tiktok_browser_profile_has_session(str(profile)) is False
    assert tiktok_browser_profile_has_session(str(profile), allow_restore=True) is False
    conn = sqlite3.connect(f"file:{active_db}?mode=ro", uri=True)
    row = conn.execute("SELECT name FROM cookies WHERE name = 'sessionid'").fetchone()
    conn.close()
    assert row is None


def test_has_session_does_not_overwrite_cookies_when_wal_active(tmp_path: Path) -> None:
    """Regression: a non-empty Cookies-wal means a live Chromium may be
    mid-write — restoring/overwriting the active Cookies DB in that state
    corrupts the session database. The helper must not touch the DB and must
    still report the on-disk state truthfully."""
    from sever.services.browser_profile_sessions import cookies_wal_active

    profile = tmp_path / "tt-wal"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (
                ".tiktok.com",
                "ttwid",
                "",
                b"v11" + b"\x00" * 32,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),
            ),
        ],
    )
    backup_db = profile / "Default" / "Cookies.last_valid.bak"
    backup_src = tmp_path / "tt-wal-src"
    _build_chrome_cookies_db(
        backup_src,
        rows=[
            (
                ".tiktok.com",
                "sessionid",
                "",
                b"v10" + b"\x00" * 80,
                _chrome_expiry_microseconds(60 * 60 * 24 * 30),
            ),
        ],
    )
    import shutil
    shutil.copy2(backup_src / "Default" / "Cookies", backup_db)
    # Simulate a live writer: non-empty WAL side file
    (profile / "Default" / "Cookies-wal").write_bytes(b"\x00" * 32)

    assert cookies_wal_active(str(profile)) is True
    # No session in active DB, but WAL active — must NOT restore from backup.
    assert tiktok_browser_profile_has_session(str(profile)) is False
    conn = sqlite3.connect(f"file:{profile / 'Default' / 'Cookies'}?mode=ro", uri=True)
    row = conn.execute("SELECT name FROM cookies WHERE name = 'sessionid'").fetchone()
    conn.close()
    assert row is None  # untouched by backup restore


def test_cookies_wal_active_false_when_no_wal(tmp_path: Path) -> None:
    from sever.services.browser_profile_sessions import cookies_wal_active

    profile = tmp_path / "tt-nowal"
    _build_chrome_cookies_db(profile, rows=[(".tiktok.com", "sessionid", "x", b"", _chrome_expiry_microseconds(60))])
    assert cookies_wal_active(str(profile)) is False


def test_flatten_browser_profile_tags_and_notes():
    from sever.api.services.profiles import flatten_browser_profile, upload_target_from_browser_profile

    profile = {
        "id": "test-prof",
        "name": "Test Profile",
        "platform": "youtube",
        "config": {
            "tags": ["Hoạt hình", "Tu tiên"],
            "notes": "Kênh chính phát triển mảng 3D",
        },
    }
    flattened = flatten_browser_profile(profile)
    assert flattened["tags"] == ["Hoạt hình", "Tu tiên"]
    assert flattened["notes"] == "Kênh chính phát triển mảng 3D"

    target = upload_target_from_browser_profile(profile)
    assert target["tags"] == ["Hoạt hình", "Tu tiên"]
    assert target["notes"] == "Kênh chính phát triển mảng 3D"

    # Test stringified JSON tags
    profile_json_tags = {
        "id": "test-prof-2",
        "config": {
            "tags": '["Hài hước", "Shorts"]',
        },
    }
    flat2 = flatten_browser_profile(profile_json_tags)
    assert flat2["tags"] == ["Hài hước", "Shorts"]
    assert flat2["notes"] == ""




def test_cookies_wal_active_detects_hot_rollback_journal(tmp_path: Path) -> None:
    """Regression (P1): prod Chrome 150 uses a rollback journal
    (Cookies-journal), not WAL — a WAL-only check never fired there, so
    backups were still copied over a hot DB. Both side files must count."""
    from sever.services.browser_profile_sessions import cookies_wal_active

    profile = tmp_path / "tt-journal"
    default_dir = profile / "Default"
    default_dir.mkdir(parents=True)
    _build_chrome_cookies_db(profile, rows=[(".tiktok.com", "sessionid", "x", b"", _chrome_expiry_microseconds(60))])

    assert cookies_wal_active(str(profile)) is False  # neither side file present

    # Prod-trace shape: hot rollback journal has magic header
    magic = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
    (default_dir / "Cookies-journal").write_bytes(magic + b"\x00" * 12816)
    assert cookies_wal_active(str(profile)) is True

    # Inactive journal in SQLite PERSIST mode (zeroed header) is quiesced — not hot
    (default_dir / "Cookies-journal").write_bytes(b"\x00" * 12824)
    assert cookies_wal_active(str(profile)) is False

    # Zero-length journal is quiesced — not hot
    (default_dir / "Cookies-journal").write_bytes(b"")
    assert cookies_wal_active(str(profile)) is False


def test_youtube_session_accepts_secure_psid_without_login_info(tmp_path: Path) -> None:
    """Regression: Google no longer sets LOGIN_INFO. A prod profile logged in
    with __Secure-3PSID only was reported logged out, which blocked every
    scheduled YouTube upload behind a bogus 'account is logged out' error."""
    profile = tmp_path / "yt-modern"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (".youtube.com", "__Secure-3PSID", "token", b"", _chrome_expiry_microseconds(86400 * 30)),
            (".youtube.com", "__Secure-3PAPISID", "token", b"", _chrome_expiry_microseconds(86400 * 30)),
            (".google.com", "SID", "token", b"", _chrome_expiry_microseconds(86400 * 30)),
        ],
    )
    assert _is_cookie_db_valid(profile / "Default" / "Cookies", "youtube") is True


def test_youtube_session_rejects_expired_psid(tmp_path: Path) -> None:
    profile = tmp_path / "yt-expired"
    _build_chrome_cookies_db(
        profile,
        rows=[(".youtube.com", "__Secure-3PSID", "token", b"", _chrome_expiry_microseconds(-60))],
    )
    assert _is_cookie_db_valid(profile / "Default" / "Cookies", "youtube") is False


def _fake_playwright_module(launch_error: Exception | None = None):
    """Minimal stand-in for ``playwright.async_api`` used to prove we never browse."""
    import types

    calls: list[str] = []

    class _Chromium:
        @staticmethod
        async def launch_persistent_context(**kwargs):
            calls.append("launch")
            raise launch_error or AssertionError("browser must not be launched")

    class _Ctx:
        chromium = _Chromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    return types.SimpleNamespace(async_playwright=lambda: _Ctx()), calls


def test_refresh_skips_browser_when_facebook_cookies_are_valid(tmp_path, monkeypatch) -> None:
    """FB refresh must trust a valid local DB: every refresh is a fresh
    Chromium login from the server, which FB reports as a login request."""
    import asyncio
    import sys

    from sever.services import browser_profile_sessions as sessions

    profile = tmp_path / "fb-valid"
    _build_chrome_cookies_db(
        profile,
        rows=[
            (".facebook.com", "c_user", "10001", b"", _chrome_expiry_microseconds(86400 * 30)),
            (".facebook.com", "xs", "token", b"", _chrome_expiry_microseconds(86400 * 30)),
        ],
    )
    fake_mod, calls = _fake_playwright_module()
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(sessions, "_profile_browser_in_use", lambda _pid: False)

    assert asyncio.run(sessions.refresh_profile_session("facebook", "fb-valid", str(profile))) is True
    assert calls == []


def test_refresh_keeps_working_cookie_db_when_ping_fails(tmp_path, monkeypatch) -> None:
    """A failed ping (network/bot check) must not clobber a logged-in DB."""
    import asyncio
    import sys

    from sever.services import browser_profile_sessions as sessions

    profile = tmp_path / "fb-ping-fail"
    # Locally expired cookies -> the refresh really tries to browse.
    _build_chrome_cookies_db(
        profile,
        rows=[
            (".facebook.com", "c_user", "10001", b"", _chrome_expiry_microseconds(-60)),
            (".facebook.com", "xs", "token", b"", _chrome_expiry_microseconds(-60)),
        ],
    )
    cookie_db = profile / "Default" / "Cookies"
    (profile / "Default" / "Cookies.last_valid.bak").write_bytes(b"stale-backup")
    before = cookie_db.read_bytes()

    fake_mod, calls = _fake_playwright_module(launch_error=RuntimeError("network down"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(sessions, "_profile_browser_in_use", lambda _pid: False)

    assert asyncio.run(sessions.refresh_profile_session("facebook", "fb-ping-fail", str(profile))) is False
    assert calls == ["launch"]
    assert cookie_db.read_bytes() == before


def test_refresh_skips_launch_during_cooldown(tmp_path, monkeypatch) -> None:
    """A profile that just failed a refresh must not open a new browser every sweep."""
    import asyncio
    import sys

    from sever.services import browser_profile_sessions as sessions
    from sever.services.browser_broker import Liveness

    profile = tmp_path / "fb-cooldown"
    _build_chrome_cookies_db(
        profile,
        rows=[(".facebook.com", "c_user", "1", b"", _chrome_expiry_microseconds(-60))],
    )
    (profile / ".session_refresh_at").write_text("", encoding="utf-8")

    fake_mod, calls = _fake_playwright_module()
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(sessions, "_profile_browser_in_use", lambda _pid: False)
    monkeypatch.setattr(sessions, "_profile_owner", lambda _p: Liveness.DEAD)

    assert asyncio.run(
        sessions.refresh_profile_session("facebook", "fb-cooldown", str(profile))
    ) is False
    assert calls == []


def test_refresh_refuses_to_touch_a_profile_owned_by_a_live_process(tmp_path, monkeypatch) -> None:
    import asyncio
    import sys

    from sever.services import browser_profile_sessions as sessions
    from sever.services.browser_broker import Liveness

    profile = tmp_path / "fb-live"
    _build_chrome_cookies_db(
        profile,
        rows=[(".facebook.com", "c_user", "1", b"", _chrome_expiry_microseconds(-60))],
    )
    (profile / "SingletonLock").write_text("reup-123", encoding="utf-8")

    fake_mod, calls = _fake_playwright_module()
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(sessions, "_profile_browser_in_use", lambda _pid: False)
    monkeypatch.setattr(sessions, "_profile_owner", lambda _p: Liveness.LIVE)

    assert asyncio.run(
        sessions.refresh_profile_session("facebook", "fb-live", str(profile))
    ) is False
    assert calls == []
    assert (profile / "SingletonLock").exists()


def test_cookie_backend_has_one_literal() -> None:
    """Every launch path must share the same backend; drift silently logs out."""
    assert COOKIE_BACKEND_ARG == "--password-store=basic"


def test_cookies_replace_allowed_refuses_live_owner(tmp_path: Path, monkeypatch) -> None:
    from sever.services import browser_profile_sessions as sessions
    from sever.services.browser_broker import Liveness

    monkeypatch.setattr(sessions, "_profile_owner", lambda _p: Liveness.LIVE)
    assert cookies_replace_allowed(tmp_path) is False


def test_tiktok_restore_does_not_overwrite_when_owner_is_live(tmp_path: Path, monkeypatch) -> None:
    """Regression: the pre-check copied a backup over Cookies while Chrome held it."""
    from sever.services import browser_profile_sessions as sessions

    profile = tmp_path / "tt-live-restore"
    _build_chrome_cookies_db(
        profile,
        rows=[(".tiktok.com", "ttwid", "visitor", b"", _chrome_expiry_microseconds(3600))],
    )
    backup = profile / "Default" / "Cookies.last_valid.bak"
    _build_chrome_cookies_db(
        tmp_path / "backup-src",
        rows=[(".tiktok.com", "sessionid", "sid", b"", _chrome_expiry_microseconds(86400))],
    )
    backup.write_bytes((tmp_path / "backup-src" / "Default" / "Cookies").read_bytes())

    monkeypatch.setattr(
        sessions,
        "cookies_replace_allowed",
        lambda _p, require_torn=False: False,
    )

    assert tiktok_browser_profile_has_session(str(profile)) is False
    conn = sqlite3.connect(f"file:{profile / 'Default' / 'Cookies'}?mode=ro", uri=True)
    names = [row[0] for row in conn.execute("SELECT name FROM cookies").fetchall()]
    conn.close()
    assert "sessionid" not in names
