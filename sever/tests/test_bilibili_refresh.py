import time
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from httpx import Response

from sever.services.bilibili_service import BilibiliService, _get_correspond_path
from sever.data.db import BilibiliAccountDB


def test_get_correspond_path():
    ts = int(time.time() * 1000)
    corr = _get_correspond_path(ts)
    assert isinstance(corr, str)
    assert len(corr) == 256  # 128-byte RSA encrypted in hex is 256 chars
    int(corr, 16)  # Must be valid hex


@pytest.mark.asyncio
async def test_check_and_refresh_cookie_not_found():
    service = BilibiliService()
    with patch("sever.data.db.BilibiliAccountDB.get", return_value=None):
        res = await service.check_and_refresh_cookie(999)
        assert res["success"] is False
        assert "not found" in res["message"]


@pytest.mark.asyncio
async def test_check_and_refresh_cookie_expired_code_101():
    service = BilibiliService()
    account = {
        "id": 1,
        "name": "Test User",
        "data": {"SESSDATA": "expired_sess", "bili_jct": "csrf_123"},
        "status": "alive",
    }
    mock_resp = MagicMock(spec=Response)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"code": -101, "message": "账号未登录"}

    with patch("sever.data.db.BilibiliAccountDB.get", return_value=account), \
         patch("sever.data.db.BilibiliAccountDB.update_status") as mock_update, \
         patch("httpx.AsyncClient.get", AsyncMock(return_value=mock_resp)):
        res = await service.check_and_refresh_cookie(1)
        assert res["success"] is False
        assert "hết hạn" in res["message"]
        mock_update.assert_called_once_with(1, "expired")


@pytest.mark.asyncio
async def test_check_and_refresh_cookie_not_needed():
    service = BilibiliService()
    account = {
        "id": 1,
        "name": "Test User",
        "data": {"SESSDATA": "valid_sess", "bili_jct": "csrf_123", "refresh_token": "tok_123"},
        "status": "alive",
    }
    info_resp = MagicMock(spec=Response)
    info_resp.status_code = 200
    info_resp.json.return_value = {"code": 0, "data": {"refresh": False}}

    nav_resp = MagicMock(spec=Response)
    nav_resp.status_code = 200
    nav_resp.json.return_value = {"code": 0, "data": {"isLogin": True}}

    async def mock_get(url, *args, **kwargs):
        if "cookie/info" in str(url):
            return info_resp
        return nav_resp

    with patch("sever.data.db.BilibiliAccountDB.get", return_value=account), \
         patch("sever.data.db.BilibiliAccountDB.update_status") as mock_update, \
         patch("httpx.AsyncClient.get", AsyncMock(side_effect=mock_get)):
        res = await service.check_and_refresh_cookie(1)
        assert res["success"] is True
        assert res["refreshed"] is False
        mock_update.assert_called_once_with(1, "alive")


@pytest.mark.asyncio
async def test_check_and_refresh_cookie_needs_refresh_but_no_token():
    service = BilibiliService()
    account = {
        "id": 1,
        "name": "Test User",
        "data": {"SESSDATA": "needs_refresh", "bili_jct": "csrf_123"},  # no refresh_token
        "status": "alive",
    }
    info_resp = MagicMock(spec=Response)
    info_resp.status_code = 200
    info_resp.json.return_value = {"code": 0, "data": {"refresh": True}}

    with patch("sever.data.db.BilibiliAccountDB.get", return_value=account), \
         patch("httpx.AsyncClient.get", AsyncMock(return_value=info_resp)):
        res = await service.check_and_refresh_cookie(1)
        assert res["success"] is False
        assert "không có refresh_token" in res["message"]


@pytest.mark.asyncio
async def test_check_and_refresh_cookie_full_success():
    service = BilibiliService()
    account = {
        "id": 1,
        "name": "Old User",
        "data": {
            "SESSDATA": "old_sess",
            "bili_jct": "old_csrf",
            "DedeUserID": "12345",
            "refresh_token": "old_token",
        },
        "status": "alive",
        "tier": "member",
    }

    info_resp = MagicMock(spec=Response)
    info_resp.status_code = 200
    info_resp.json.return_value = {"code": 0, "data": {"refresh": True}}

    corr_resp = MagicMock(spec=Response)
    corr_resp.status_code = 200
    corr_resp.text = '<html><body><div id="1-name">test_refresh_csrf_token</div></body></html>'

    refresh_resp = MagicMock(spec=Response)
    refresh_resp.status_code = 200
    refresh_resp.json.return_value = {
        "code": 0,
        "message": "0",
        "data": {
            "status": 0,
            "message": "",
            "refresh_token": "new_refresh_token_xyz",
        },
    }
    refresh_resp.cookies = {
        "SESSDATA": "new_sess_abc",
        "bili_jct": "new_csrf_def",
        "DedeUserID": "12345",
    }

    confirm_resp = MagicMock(spec=Response)
    confirm_resp.status_code = 200
    confirm_resp.json.return_value = {"code": 0}

    nav_resp = MagicMock(spec=Response)
    nav_resp.status_code = 200
    nav_resp.json.return_value = {
        "code": 0,
        "data": {
            "isLogin": True,
            "uname": "RefreshedVIPUser",
            "mid": 12345,
            "vipStatus": 1,
            "vipType": 2,
        },
    }

    async def mock_get(url, *args, **kwargs):
        url_s = str(url)
        if "cookie/info" in url_s:
            return info_resp
        if "correspond" in url_s:
            return corr_resp
        if "web-interface/nav" in url_s:
            return nav_resp
        return MagicMock(status_code=404)

    async def mock_post(url, *args, **kwargs):
        url_s = str(url)
        if "cookie/refresh" in url_s:
            return refresh_resp
        if "confirm/refresh" in url_s:
            return confirm_resp
        return MagicMock(status_code=404)

    with patch("sever.data.db.BilibiliAccountDB.get", return_value=account), \
         patch("sever.data.db.BilibiliAccountDB.update_data") as mock_update_data, \
         patch("sever.data.db.BilibiliAccountDB.update_status") as mock_update_status, \
         patch.object(service, "get_cookie_path", return_value="/tmp/cookie.txt"), \
         patch.object(service, "_sync_default_cookie_files"), \
         patch("httpx.AsyncClient.get", AsyncMock(side_effect=mock_get)), \
         patch("httpx.AsyncClient.post", AsyncMock(side_effect=mock_post)):

        res = await service.check_and_refresh_cookie(1)
        assert res["success"] is True
        assert res["refreshed"] is True
        assert res["tier"] == "vip"
        assert res["username"] == "RefreshedVIPUser"
        mock_update_status.assert_called_once_with(1, "alive")
        mock_update_data.assert_called_once()
        call_args = mock_update_data.call_args
        assert call_args[0][0] == 1  # account_id
        updated_dict = call_args[0][1]
        assert updated_dict["SESSDATA"] == "new_sess_abc"
        assert updated_dict["refresh_token"] == "new_refresh_token_xyz"
        assert call_args[1]["tier"] == "vip"
