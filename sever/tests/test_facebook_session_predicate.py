"""Regression: a Facebook session is valid only with both ``c_user`` and ``xs``.

Two production predicates accepted ``c_user`` alone
(``upload_queue/worker.py::_verify_facebook_login_sync`` and
``upload_queue/facebook_uploader.py::_verify_fb_session``), while
``_is_cookie_db_valid`` required the pair. A profile with an expired ``xs``
therefore looked logged in: the uploader walked into the composer and failed a
step later, and the stale-browser guard kept the orphan browser alive.
"""

import json
import time
import urllib.request

import pytest

from sever.upload_queue.facebook_uploader import FacebookManifestUploader
from sever.upload_queue.worker import _verify_facebook_login_sync


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeWebSocket:
    def __init__(self, cookies: list[dict]) -> None:
        self._cookies = cookies

    def send(self, _payload: str) -> None:
        pass

    def recv(self) -> str:
        return json.dumps({"id": 1, "result": {"cookies": self._cookies}})

    def close(self) -> None:
        pass


def test_cdp_login_check_requires_both_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [{"url": "https://www.facebook.com/", "webSocketDebuggerUrl": "ws://test"}]
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda _url, timeout=0: _FakeResponse(json.dumps(pages).encode()),
    )
    import websocket

    monkeypatch.setattr(
        websocket,
        "create_connection",
        lambda *_a, **_k: _FakeWebSocket([{"name": "c_user", "value": "1000123"}]),
    )

    assert _verify_facebook_login_sync("profile", 40000) is False


class _FakeContext:
    def __init__(self, cookies: list[dict]) -> None:
        self._cookies = cookies

    def cookies(self, _urls):
        return self._cookies


class _FakePage:
    def __init__(self, cookies: list[dict], document: str = "") -> None:
        self.context = _FakeContext(cookies)
        self._document = document

    def evaluate(self, _script: str) -> str:
        return self._document


def test_uploader_session_check_requires_both_cookies(tmp_path) -> None:
    uploader = FacebookManifestUploader(str(tmp_path), job_id="predicate-test")
    uploader._page = _FakePage([{"name": "c_user", "value": "1000123"}], "c_user=1000123")

    assert uploader._verify_fb_session() is False


def test_shared_predicate_handles_expiry_units() -> None:
    from sever.services.browser_profile_sessions import facebook_cookies_authenticated

    now = time.time()
    valid = [
        {"name": "c_user", "value": "1", "expires": now + 3600},
        {"name": "xs", "value": "t", "expires": now + 3600},
    ]
    assert facebook_cookies_authenticated(valid) is True

    # Session cookies: Playwright reports -1, Chromium DB reports 0.
    session_only = [
        {"name": "c_user", "value": "1", "expires": -1},
        {"name": "xs", "value": "t", "expires": 0},
    ]
    assert facebook_cookies_authenticated(session_only) is True

    expired_xs = [
        {"name": "c_user", "value": "1", "expires": now + 3600},
        {"name": "xs", "value": "t", "expires": now - 60},
    ]
    assert facebook_cookies_authenticated(expired_xs) is False

    # Chromium DB stores microseconds since 1601.
    chrome_expired = [
        {"name": "c_user", "value": "1", "expires_utc": (now + 3600 + 11644473600) * 1_000_000},
        {"name": "xs", "value": "t", "expires_utc": (now - 60 + 11644473600) * 1_000_000},
    ]
    assert facebook_cookies_authenticated(chrome_expired) is False
