import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from httpx import ASGITransport, AsyncClient

from sever.api.app import app
from sever.services.bilibili_service import BilibiliService
from sever.data.db import BilibiliAccountDB


@pytest.mark.asyncio
async def test_bilibili_status_returns_profiles():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/bilibili/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        data = body["data"]
        assert "logged_in" in data
        assert "profiles" in data
        assert isinstance(data["profiles"], list)


@pytest.mark.asyncio
async def test_bilibili_qr_generate_and_poll():
    transport = ASGITransport(app=app)
    mock_qr_data = {
        "qr_url": "https://account.bilibili.com/h5/auth/scan?qrcode_key=test_key",
        "qrcode_key": "test_key",
        "profile_name": "Default",
    }
    mock_poll_data = {
        "status": 86101,
        "message": "Chờ quét mã…",
        "logged_in": False,
    }

    with patch.object(BilibiliService, "generate_qr_code", AsyncMock(return_value=mock_qr_data)):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/api/bilibili/qr-generate")
            assert resp.status_code == 200
            assert resp.json()["data"]["qrcode_key"] == "test_key"

    with patch.object(BilibiliService, "poll_qr_code", AsyncMock(return_value=mock_poll_data)):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/bilibili/qr-poll?qr_key=test_key")
            assert resp.status_code == 200
            assert resp.json()["data"]["status"] == 86101
            assert resp.json()["data"]["logged_in"] is False


@pytest.mark.asyncio
async def test_bilibili_poll_qr_success_saves_account(tmp_path):
    service = BilibiliService(cookie_dir=str(tmp_path))
    fake_cookies = {
        "SESSDATA": "sess123",
        "bili_jct": "csrf456",
        "DedeUserID": "999999",
    }
    mock_acc = {"id": 99, "name": "Default", "data": fake_cookies, "tier": "vip", "status": "alive"}
    with patch.object(service, "_fetch_user_nav", AsyncMock(return_value={"uname": "TestUser", "mid": 999999, "vipStatus": 1})), \
         patch.object(BilibiliAccountDB, "list", return_value=[mock_acc]), \
         patch.object(BilibiliAccountDB, "get", return_value=mock_acc), \
         patch.object(BilibiliAccountDB, "update_data", MagicMock()) as mock_upd, \
         patch.object(BilibiliAccountDB, "update_status", MagicMock()), \
         patch.object(service, "get_cookie_path", MagicMock(return_value=str(tmp_path / "cookie.txt"))), \
         patch.object(service, "_sync_default_cookie_files", MagicMock()):
        account_id = service.save_login_session("Default (TestUser)", fake_cookies, tier="vip", dedeuserid="999999")
        assert account_id == 99
        mock_upd.assert_called_once()
