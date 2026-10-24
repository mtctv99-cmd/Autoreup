"""Alert webhook and the operator close endpoint."""

from __future__ import annotations

import asyncio

import pytest

from sever.notify import webhook


def test_notify_is_a_noop_without_a_webhook(monkeypatch) -> None:
    monkeypatch.delenv("SEVER_ALERT_WEBHOOK", raising=False)
    assert asyncio.run(webhook.notify("hello")) is False


def test_notify_posts_when_configured(monkeypatch) -> None:
    posted: list[dict] = []

    class _Response:
        status_code = 204

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json):
            posted.append({"url": url, "json": json})
            return _Response()

    import httpx

    monkeypatch.setenv("SEVER_ALERT_WEBHOOK", "https://hooks.example/sever")
    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    assert asyncio.run(webhook.notify("orphan browser", title="Browser profile orphan")) is True
    assert posted[0]["url"] == "https://hooks.example/sever"
    assert posted[0]["json"]["title"] == "Browser profile orphan"


def test_notify_soon_never_raises_without_loop(monkeypatch) -> None:
    monkeypatch.delenv("SEVER_ALERT_WEBHOOK", raising=False)
    webhook.notify_soon("sync call")  # no running loop, no webhook: must not raise


def test_close_endpoint_enqueues_controller_command(monkeypatch) -> None:
    from sever.api.routes import crud

    commands: list[dict] = []

    class _Service:
        def get_browser_profile_record(self, profile_id):
            return {"id": profile_id, "name": "MTC", "platform": "facebook"}

    async def fake_enqueue(command):
        commands.append(command)

    monkeypatch.setattr(crud, "_admin_config_service", lambda: _Service())
    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)

    result = asyncio.run(crud.close_browser_profile("61565768766719"))
    assert result["success"] is True
    assert commands[0]["action"] == "close"
    assert commands[0]["profile_id"] == "61565768766719"
