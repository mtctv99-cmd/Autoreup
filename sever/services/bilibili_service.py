from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from sever.data.db import BilibiliAccountDB

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

class BilibiliService:
    """Service for managing Bilibili accounts, profiles and cookies.
    
    Consolidates logic for account pool rotation and cookie formatting.
    """

    def __init__(self, cookie_dir: str | None = None):
        self.cookie_dir = Path(cookie_dir) if cookie_dir else (_PROJECT_ROOT / "data" / "cookies" / "bilibili")
        self.cookie_dir.mkdir(parents=True, exist_ok=True)

    async def get_account_for_task(self, min_tier: str = "guest") -> Optional[Dict[str, Any]]:
        """Select an ALIVE account from the pool matching the required tier or higher."""
        accounts = BilibiliAccountDB.list()
        alive_accounts = [acc for acc in accounts if acc.get("status") == "alive"]
        
        if not alive_accounts:
            logger.warning("bilibili_service: no alive accounts in pool")
            return None
            
        tier_priority = {"guest": 1, "member": 2, "vip": 3, "master": 4}
        min_prio = tier_priority.get(min_tier, 1)
        
        eligible = [
            acc for acc in alive_accounts 
            if tier_priority.get(acc.get("tier", "guest"), 1) >= min_prio
        ]
        
        if not eligible:
            logger.warning("bilibili_service: no accounts matching tier >= %s", min_tier)
            if min_tier == "guest":
                eligible = alive_accounts
            else:
                return None
                
        # Random selection for load balancing
        return random.choice(eligible)

    def get_cookie_path(self, account: Dict[str, Any], format: str = "text") -> str:
        """Export cookies to a file. 
        
        Formats:
        - 'text': Simple SESSDATA=... string (used by BBDown)
        - 'netscape': Standard Netscape cookie file (used by yt-dlp)
        """
        account_id = account["id"]
        
        data = account.get("data")
        cookies_dict = {}
        cookie_str = ""
        
        if isinstance(data, dict):
            cookies_dict = data
            cookie_str = "; ".join([f"{k}={v}" for k, v in data.items()])
        elif isinstance(data, str):
            cookie_str = data
            # Try to parse to dict for netscape format
            for part in cookie_str.split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    cookies_dict[k] = v

        if format == "netscape":
            cookie_file = self.cookie_dir / f"acc_{account_id}_netscape.txt"
            lines = ["# Netscape HTTP Cookie File\n"]
            for name, value in cookies_dict.items():
                expiry = int(time.time() + 31536000) # 1 year
                lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t{expiry}\t{name}\t{value}\n")
            cookie_file.write_text("".join(lines))
        else:
            cookie_file = self.cookie_dir / f"acc_{account_id}.txt"
            cookie_file.write_text(cookie_str)
            
        return str(cookie_file.absolute())

    async def mark_failed(self, account_id: int, reason: str = "dead"):
        """Mark an account as failed (dead, blocked, expired)."""
        BilibiliAccountDB.update_status(account_id, reason)
        logger.error("bilibili_service: account %d marked as %s", account_id, reason.upper())

    async def verify_account(self, account_id: int) -> bool:
        """Verify account session by calling /x/web-interface/nav API.

        Calls Bilibili nav API with account cookies. On non-200 or
        ``isLogin`` !== True, marks account expired and returns False.
        """
        account = BilibiliAccountDB.get(account_id)
        if not account:
            return False
        data = account.get("data")
        cookie_str = ""
        if isinstance(data, dict):
            cookie_str = "; ".join(f"{k}={v}" for k, v in data.items())
        elif isinstance(data, str):
            cookie_str = data
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.bilibili.com/",
            "Cookie": cookie_str,
        }
        try:
            async with httpx.AsyncClient(headers=headers, timeout=10) as client:
                resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
                if resp.status_code != 200:
                    logger.warning("bilibili verify_account: HTTP %d for account %d", resp.status_code, account_id)
                    await self.mark_failed(account_id, "expired")
                    return False
                body = resp.json()
                if body.get("data", {}).get("isLogin") is True:
                    return True
                logger.warning("bilibili verify_account: account %d not logged in", account_id)
                await self.mark_failed(account_id, "expired")
                return False
        except Exception as exc:
            logger.warning("bilibili verify_account: error for account %d: %s", account_id, exc)
            return False

    async def generate_qr_code(self) -> dict:
        """Gọi Bilibili passport API để tạo mã QR đăng nhập."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://passport.bilibili.com/login",
        }
        async with httpx.AsyncClient(headers=headers, timeout=15) as client:
            resp = await client.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate")
            if resp.status_code != 200:
                raise RuntimeError(f"Bilibili QR generate failed with HTTP {resp.status_code}")
            body = resp.json()
            if body.get("code") != 0 or "data" not in body:
                raise RuntimeError(f"Bilibili QR generate returned error: {body.get('message')}")
            data = body["data"]
            return {
                "qr_url": data.get("url", ""),
                "qrcode_key": data.get("qrcode_key", ""),
                "profile_name": "Default",
            }

    async def poll_qr_code(self, qrcode_key: str) -> dict:
        """Poll trạng thái quét mã QR từ Bilibili passport API."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://passport.bilibili.com/login",
        }
        async with httpx.AsyncClient(headers=headers, timeout=15) as client:
            resp = await client.get(
                f"https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key={qrcode_key}"
            )
            if resp.status_code != 200:
                return {"status": -1, "message": f"HTTP {resp.status_code}", "logged_in": False}
            body = resp.json()
            if body.get("code") != 0:
                return {"status": -1, "message": body.get("message", "Error"), "logged_in": False}

            data = body.get("data", {})
            bili_code = data.get("code", -1)
            # 86101: Chưa quét, 86090: Đã quét chờ xác nhận, 86038: Hết hạn, 0: Thành công
            if bili_code != 0:
                messages = {
                    86101: "Chờ quét mã…",
                    86090: "Đã quét — xác nhận trên điện thoại",
                    86038: "QR đã hết hạn",
                }
                msg = messages.get(bili_code, data.get("message", "Chờ quét mã…"))
                return {"status": bili_code, "message": msg, "logged_in": False}

            # Đăng nhập thành công! Lấy cookies
            cookies_dict = dict(resp.cookies)
            refresh_token = data.get("refresh_token", "")
            if refresh_token:
                cookies_dict["refresh_token"] = refresh_token

            # Lấy thông tin user từ nav API
            user_info = await self._fetch_user_nav(cookies_dict)
            uname = user_info.get("uname") or "Bilibili User"
            mid = user_info.get("mid")
            vip_type = user_info.get("vipType", 0)
            vip_status = user_info.get("vipStatus", 0)
            tier = "vip" if (vip_status == 1 or vip_type > 0) else "member"

            # Lưu vào database và file cookie
            account_id = self.save_login_session(
                name=f"Default ({uname})" if uname else "Default",
                cookies=cookies_dict,
                tier=tier,
                dedeuserid=str(mid) if mid else cookies_dict.get("DedeUserID"),
            )

            return {
                "status": 0,
                "message": "Đăng nhập thành công!",
                "logged_in": True,
                "username": uname,
                "profile_name": "Default",
                "account_id": account_id,
            }

    async def _fetch_user_nav(self, cookies: dict) -> dict:
        """Gọi nav API để lấy thông tin user sau khi login."""
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.bilibili.com/",
            "Cookie": cookie_str,
        }
        try:
            async with httpx.AsyncClient(headers=headers, timeout=10) as client:
                resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
                if resp.status_code == 200:
                    data = resp.json().get("data", {})
                    return {
                        "uname": data.get("uname"),
                        "mid": data.get("mid"),
                        "vipType": data.get("vipType", 0),
                        "vipStatus": data.get("vipStatus", 0),
                    }
        except Exception as exc:
            logger.warning("bilibili nav fetch failed: %s", exc)
        return {}

    def save_login_session(
        self,
        name: str,
        cookies: dict,
        tier: str = "member",
        dedeuserid: str | None = None,
    ) -> int:
        """Lưu hoặc cập nhật session đăng nhập Bilibili vào DB và filesystem."""
        accounts = BilibiliAccountDB.list()
        target_account = None

        # Tìm account cũ theo dedeuserid hoặc account đầu tiên
        for acc in accounts:
            acc_data = acc.get("data")
            if isinstance(acc_data, dict) and dedeuserid and str(acc_data.get("DedeUserID")) == str(dedeuserid):
                target_account = acc
                break
        if not target_account and accounts:
            target_account = accounts[0]

        if target_account:
            account_id = target_account["id"]
            old_data = target_account.get("data") if isinstance(target_account.get("data"), dict) else {}
            merged_cookies = {**old_data, **cookies}
            BilibiliAccountDB.update_data(account_id, merged_cookies, tier=tier, name=name)
            BilibiliAccountDB.update_status(account_id, "alive")
            logger.info("bilibili_service: updated account %d (%s, tier=%s)", account_id, name, tier)
        else:
            account_id = BilibiliAccountDB.add(name, cookies, tier=tier)
            BilibiliAccountDB.update_status(account_id, "alive")
            logger.info("bilibili_service: added new account %d (%s, tier=%s)", account_id, name, tier)

        # Cập nhật các file cookie tĩnh cho BBDown và yt-dlp
        account_dict = BilibiliAccountDB.get(account_id)
        if account_dict:
            self.get_cookie_path(account_dict, format="netscape")
            self.get_cookie_path(account_dict, format="text")

        # Đồng bộ sang data/cookies/cookies_bilibili_default.txt và .json
        self._sync_default_cookie_files(account_id)
        return account_id

    def _sync_default_cookie_files(self, account_id: int) -> None:
        """Đồng bộ cookie của account vào default cookie files."""
        account = BilibiliAccountDB.get(account_id)
        if not account:
            return
        netscape_file = self.cookie_dir / f"acc_{account_id}_netscape.txt"
        default_txt = _PROJECT_ROOT / "data" / "cookies" / "cookies_bilibili_default.txt"
        default_json = _PROJECT_ROOT / "data" / "cookies" / "cookies_bilibili_default.json"
        try:
            default_txt.parent.mkdir(parents=True, exist_ok=True)
            if netscape_file.exists():
                import shutil
                shutil.copy2(netscape_file, default_txt)
            if isinstance(account.get("data"), dict):
                default_json.write_text(json.dumps(account["data"], indent=2, ensure_ascii=False))
        except Exception as exc:
            logger.warning("bilibili_service: failed to sync default cookie files: %s", exc)
