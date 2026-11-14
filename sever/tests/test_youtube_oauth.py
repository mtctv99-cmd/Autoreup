from __future__ import annotations

import io
import json
import socket
import time
from unittest.mock import Mock

import pytest
from cryptography.fernet import InvalidToken
from fastapi import HTTPException

import sever.data.db as db
from sever.api.routes import youtube_oauth


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Network access is forbidden in OAuth tests")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.fixture
def oauth(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "oauth.sqlite")
    monkeypatch.setattr(db, "_db_initialized", False)
    monkeypatch.setattr(youtube_oauth, "_oauth_config", lambda: {
        "client_id": "test-client",
        "client_secret": "test-secret",
        "redirect_uri": "https://example.test/api/youtube-oauth/callback",
        "encryption_key": "test-encryption-key-long-enough-for-test",
    })
    db.BrowserProfilesDB.create("profile", "test", platform="youtube", config={"channel_ucid": "UC-expected"})
    post = Mock(return_value={"access_token": "access-secret", "refresh_token": "refresh-secret"})
    channel = {"id": "UC-expected", "snippet": {"title": "Test channel"}}
    def fake_urlopen(request, *args, **kwargs):
        url = getattr(request, "full_url", "") or str(request)
        if "userinfo" in url:
            return io.BytesIO(json.dumps({"email": "owner@example.test"}).encode())
        return io.BytesIO(json.dumps({"items": [channel]}).encode())

    urlopen = Mock(side_effect=fake_urlopen)
    monkeypatch.setattr(youtube_oauth, "_post_form", post)
    monkeypatch.setattr(youtube_oauth.urllib.request, "urlopen", urlopen)
    return post, urlopen, channel


def add_state(state, expires_at=None):
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO youtube_oauth_states (state, profile_id, expires_at) VALUES (?, ?, ?)",
            (state, "profile", int(time.time()) + 60 if expires_at is None else expires_at),
        )
        conn.commit()


def token_row():
    with db.get_db() as conn:
        return conn.execute("SELECT * FROM youtube_oauth_tokens WHERE profile_id = ?", ("profile",)).fetchone()


def test_oauth_token_encryption_round_trip(monkeypatch) -> None:
    monkeypatch.setattr(
        youtube_oauth,
        "_oauth_config",
        lambda: {
            "client_id": "client-id",
            "client_secret": "client-secret",
            "redirect_uri": "https://example.test/api/youtube-oauth/callback",
            "encryption_key": "test-encryption-key-long-enough-for-test",
        },
    )
    token = "refresh-token-do-not-log"
    encrypted = youtube_oauth._fernet().encrypt(token.encode()).decode()

    assert encrypted != token
    assert youtube_oauth._fernet().decrypt(encrypted.encode()).decode() == token


def test_callback_rejects_wrong_channel_and_consumes_state(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setattr(db, "_db_initialized", False)
    db.BrowserProfilesDB.create("profile", "test", platform="youtube", config={"channel_ucid": "UC-expected"})
    with db.get_db() as conn:
        conn.execute("INSERT INTO youtube_oauth_states (state, profile_id, expires_at) VALUES (?, ?, ?)", ("state", "profile", int(time.time()) + 60))
        conn.commit()
    monkeypatch.setattr(youtube_oauth, "_oauth_config", lambda: {"client_id": "id", "client_secret": "secret", "redirect_uri": "https://example.test/api/youtube-oauth/callback"})
    monkeypatch.setattr(youtube_oauth, "_post_form", lambda *_: {"access_token": "access", "refresh_token": "refresh"})
    monkeypatch.setattr(youtube_oauth.urllib.request, "urlopen", lambda *_, **__: io.BytesIO(json.dumps({"items": [{"id": "UC-wrong"}]}).encode()))

    with pytest.raises(HTTPException) as wrong:
        youtube_oauth.oauth_callback(code="code", state="state", error="")
    assert wrong.value.status_code == 403
    with pytest.raises(HTTPException) as replay:
        youtube_oauth.oauth_callback(code="code", state="state", error="")
    assert replay.value.status_code == 400
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM youtube_oauth_tokens").fetchone()[0] == 0


def test_success_consumes_state_and_stores_encrypted_token(oauth):
    post, urlopen, _ = oauth
    add_state("single-use")

    response = youtube_oauth.oauth_callback(code="code", state="single-use", error="")
    assert response.status_code == 200
    row = token_row()
    assert row["channel_id"] == "UC-expected"
    assert row["channel_name"] == "Test channel"
    assert row["account_email"] == "owner@example.test"
    assert row["refresh_token"] != "refresh-secret"
    assert "refresh-secret" not in row["refresh_token"]
    assert youtube_oauth._fernet().decrypt(row["refresh_token"].encode()).decode() == "refresh-secret"
    with pytest.raises(InvalidToken):
        youtube_oauth._fernet().decrypt(b"refresh-secret")
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM youtube_oauth_states").fetchone()[0] == 0

    with pytest.raises(HTTPException) as replay:
        youtube_oauth.oauth_callback(code="code", state="single-use", error="")
    assert replay.value.status_code == 400
    assert post.call_count == 1 and urlopen.call_count == 2
    assert token_row()["refresh_token"] == row["refresh_token"]


@pytest.mark.parametrize("expired", [False, True], ids=["unknown", "expired"])
def test_invalid_state_never_contacts_google(oauth, expired):
    post, urlopen, _ = oauth
    if expired:
        add_state("invalid", expires_at=int(time.time()) - 60)
    with pytest.raises(HTTPException) as rejected:
        youtube_oauth.oauth_callback(code="code", state="invalid", error="")
    assert rejected.value.status_code == 400
    post.assert_not_called()
    urlopen.assert_not_called()
    assert token_row() is None
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM youtube_oauth_states").fetchone()[0] == 0


def test_mismatch_does_not_replace_existing_token(oauth):
    post, urlopen, channel = oauth
    add_state("first")
    youtube_oauth.oauth_callback(code="code", state="first", error="")
    original = dict(token_row())
    channel["id"] = "UC-other"
    post.return_value["refresh_token"] = "other-refresh"
    add_state("mismatch")

    with pytest.raises(HTTPException) as rejected:
        youtube_oauth.oauth_callback(code="code", state="mismatch", error="")
    assert rejected.value.status_code == 403
    assert dict(token_row()) == original
    with pytest.raises(HTTPException) as replay:
        youtube_oauth.oauth_callback(code="code", state="mismatch", error="")
    assert replay.value.status_code == 400
    assert post.call_count == 2 and urlopen.call_count == 3


def test_reconnect_preserves_refresh_token_when_google_omits_it(oauth):
    post, _, channel = oauth
    add_state("first")
    youtube_oauth.oauth_callback(code="code", state="first", error="")
    original = token_row()["refresh_token"]
    post.return_value = {"access_token": "new-access"}
    channel["snippet"]["title"] = "Renamed channel"
    add_state("reconnect")

    assert youtube_oauth.oauth_callback(code="code", state="reconnect", error="").status_code == 200
    row = token_row()
    assert row["refresh_token"] == original
    assert youtube_oauth._fernet().decrypt(row["refresh_token"].encode()).decode() == "refresh-secret"
    assert row["channel_name"] == "Renamed channel"


def test_new_refresh_token_replaces_existing_token(oauth):
    post, _, _ = oauth
    add_state("first")
    youtube_oauth.oauth_callback(code="code", state="first", error="")
    old_token = token_row()["refresh_token"]
    post.return_value = {"access_token": "new-access", "refresh_token": "new-refresh"}
    add_state("replacement")

    assert youtube_oauth.oauth_callback(code="code", state="replacement", error="").status_code == 200
    encrypted = token_row()["refresh_token"]
    assert encrypted != old_token
    assert encrypted != "new-refresh"
    assert youtube_oauth._fernet().decrypt(encrypted.encode()).decode() == "new-refresh"


def test_missing_refresh_token_on_first_connection_consumes_state(oauth):
    post, urlopen, _ = oauth
    post.return_value = {"access_token": "access-secret"}
    add_state("first")

    with pytest.raises(HTTPException) as rejected:
        youtube_oauth.oauth_callback(code="code", state="first", error="")
    assert rejected.value.status_code == 400
    assert token_row() is None
    with pytest.raises(HTTPException) as replay:
        youtube_oauth.oauth_callback(code="code", state="first", error="")
    assert replay.value.status_code == 400
    assert post.call_count == 1 and urlopen.call_count == 2


def test_missing_refresh_token_never_reuses_different_channel(oauth):
    post, _, _ = oauth
    old_token = youtube_oauth._fernet().encrypt(b"old-refresh").decode()
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO youtube_oauth_tokens VALUES (?, ?, ?, ?, ?, ?)",
            ("profile", "UC-old", "Old channel", "old@example.test", old_token, "old-time"),
        )
        conn.commit()
    post.return_value = {"access_token": "access-secret"}
    add_state("new-channel")

    with pytest.raises(HTTPException) as rejected:
        youtube_oauth.oauth_callback(code="code", state="new-channel", error="")
    assert rejected.value.status_code == 400
    assert token_row()["channel_id"] == "UC-old"
    assert token_row()["refresh_token"] == old_token


class _FakeRequest:
    def __init__(self, origin: str) -> None:
        self.headers = {"origin": origin}


def test_redirect_uri_is_the_registered_value(monkeypatch) -> None:
    config = {"redirect_uri": "http://localhost:18001/api/youtube-oauth/callback"}
    # Google only accepts the URI registered on the OAuth client, whatever origin
    # served the app; the desktop keeps 18001 forwarded to this server instead.
    assert youtube_oauth._redirect_uri(_FakeRequest("http://192.168.1.117:15173"), config) == (
        "http://localhost:18001/api/youtube-oauth/callback"
    )
    monkeypatch.setenv("SEVER_YT_OAUTH_PUBLIC_CALLBACK", "https://yt-oauth.maika.sbs/api/youtube-oauth/callback")
    assert youtube_oauth._redirect_uri(_FakeRequest("http://192.168.1.117:15173"), config) == (
        "https://yt-oauth.maika.sbs/api/youtube-oauth/callback"
    )
    # A public origin is still refused so OAuth cannot be started cross-site.
    assert youtube_oauth._local_origin("https://evil.example.com") is None
    assert youtube_oauth._local_origin("http://192.168.1.117:15173") is not None


def test_new_profile_adopts_the_single_channel(oauth) -> None:
    """Adding a profile and connecting must not require typing the channel ID."""
    _post, _urlopen, _channel = oauth
    with db.get_db() as conn:
        conn.execute("UPDATE browser_profiles SET config = '{}' WHERE id = 'profile'")
        conn.commit()
    add_state("adopt")

    response = youtube_oauth.oauth_callback(code="code", state="adopt", error="")

    assert response.status_code == 200
    config = db.BrowserProfilesDB.get("profile")["config"]
    assert config["channel_ucid"] == "UC-expected"
    assert config["channel_name"] == "Test channel"
