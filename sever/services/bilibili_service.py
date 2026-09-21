from __future__ import annotations

import binascii
import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from sever.data.db import BilibiliAccountDB

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

_BILIBILI_PUBLIC_KEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg
Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71
nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40
JNrRuoEUXpabUzGB8QIDAQAB
-----END PUBLIC KEY-----"""


def _get_correspond_path(timestamp_ms: int) -> str:
    """Generate RSA-OAEP SHA-256 encrypted correspondPath for Bilibili cookie refresh."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    key = load_pem_public_key(_BILIBILI_PUBLIC_KEY_PEM)
    msg = f"refresh_{timestamp_ms}".encode("utf-8")
    encrypted = key.encrypt(
        msg,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return binascii.hexlify(encrypted).decode("utf-8")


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

    async def check_and_refresh_cookie(self, account_id: int, force: bool = False) -> dict[str, Any]:
        """Check whether Bilibili session requires refresh and perform cryptographic refresh if needed.

        Following the official Bilibili Web Cookie Refresh protocol:
        1. GET https://passport.bilibili.com/x/passport-login/web/cookie/info?csrf={bili_jct}
        2. If data.refresh == True (or force=True with refresh_token):
           - Encrypt refresh_{timestamp} with RSA-OAEP SHA-256 -> correspondPath
           - GET https://www.bilibili.com/correspond/1/{correspondPath} -> parse refresh_csrf
           - POST https://passport.bilibili.com/x/passport-login/web/cookie/refresh with refresh_token
           - POST https://passport.bilibili.com/x/passport-login/web/confirm/refresh with old refresh_token
           - Update DB with new cookies + new refresh_token, sync files, set alive
        3. If data.refresh == False:
           - Session is still fresh; verify via nav and keep alive.
        """
        account = BilibiliAccountDB.get(account_id)
        if not account:
            return {"success": False, "message": f"Account {account_id} not found"}

        data = account.get("data") or {}
        if not isinstance(data, dict):
            return {"success": False, "message": "Invalid account data format"}

        sessdata = data.get("SESSDATA", "")
        bili_jct = data.get("bili_jct", "")
        refresh_token = data.get("refresh_token", "")

        if not sessdata:
            return {"success": False, "message": "Missing SESSDATA"}

        cookie_header = "; ".join(f"{k}={v}" for k, v in data.items() if k != "refresh_token")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
            "Cookie": cookie_header,
        }

        try:
            async with httpx.AsyncClient(headers=headers, timeout=15) as client:
                info_resp = await client.get(
                    f"https://passport.bilibili.com/x/passport-login/web/cookie/info?csrf={bili_jct}"
                )
                if info_resp.status_code != 200:
                    return {"success": False, "message": f"HTTP {info_resp.status_code} checking cookie info"}

                info_body = info_resp.json()
                info_code = info_body.get("code", -1)

                if info_code == -101:
                    BilibiliAccountDB.update_status(account_id, "expired")
                    return {
                        "success": False,
                        "refreshed": False,
                        "message": "Session đã hết hạn trên Bilibili (code -101: chưa đăng nhập). Vui lòng quét lại mã QR để cấp session mới và duy trì tự động.",
                    }

                if info_code != 0:
                    return {
                        "success": False,
                        "refreshed": False,
                        "message": f"Lỗi kiểm tra session: {info_body.get('message', 'Unknown error')}",
                    }

                info_data = info_body.get("data") or {}
                needs_refresh = bool(info_data.get("refresh", False))

                if not needs_refresh and not force:
                    nav_resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
                    if nav_resp.status_code == 200 and nav_resp.json().get("data", {}).get("isLogin"):
                        BilibiliAccountDB.update_status(account_id, "alive")
                    return {
                        "success": True,
                        "refreshed": False,
                        "message": "Session vẫn còn hiệu lực, chưa cần làm mới.",
                        "has_refresh_token": bool(refresh_token),
                    }

                if not refresh_token:
                    logger.warning("bilibili_service: account %d needs refresh but has no refresh_token", account_id)
                    return {
                        "success": False,
                        "refreshed": False,
                        "message": "Session cần làm mới nhưng tài khoản không có refresh_token (được import thủ công không có token). Hãy quét mã QR để có refresh_token tự động duy trì vĩnh viễn.",
                    }

                ts = int(time.time() * 1000)
                correspond_path = _get_correspond_path(ts)

                corr_resp = await client.get(f"https://www.bilibili.com/correspond/1/{correspond_path}")
                if corr_resp.status_code != 200:
                    return {"success": False, "message": f"Lỗi lấy refresh_csrf: HTTP {corr_resp.status_code}"}

                match = re.search(r'<div id="1-name">([^<]+)</div>', corr_resp.text)
                if not match:
                    return {"success": False, "message": "Không trích xuất được refresh_csrf từ correspond page"}
                refresh_csrf = match.group(1).strip()

                refresh_payload = {
                    "csrf": bili_jct,
                    "refresh_csrf": refresh_csrf,
                    "source": "main_web",
                    "refresh_token": refresh_token,
                }
                refresh_resp = await client.post(
                    "https://passport.bilibili.com/x/passport-login/web/cookie/refresh",
                    data=refresh_payload,
                )
                if refresh_resp.status_code != 200:
                    return {"success": False, "message": f"Lỗi gọi cookie refresh: HTTP {refresh_resp.status_code}"}

                ref_body = refresh_resp.json()
                if ref_body.get("code") != 0:
                    return {"success": False, "message": f"Làm mới thất bại: {ref_body.get('message')}"}

                new_refresh_token = ref_body.get("data", {}).get("refresh_token", "")
                new_cookies = dict(refresh_resp.cookies)

                merged = dict(data)
                for k, v in new_cookies.items():
                    merged[k] = v
                if new_refresh_token:
                    merged["refresh_token"] = new_refresh_token

                new_bili_jct = merged.get("bili_jct", bili_jct)

                confirm_headers = dict(headers)
                confirm_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in merged.items() if k != "refresh_token")
                await client.post(
                    "https://passport.bilibili.com/x/passport-login/web/confirm/refresh",
                    data={"csrf": new_bili_jct, "refresh_token": refresh_token},
                    headers=confirm_headers,
                )

                nav_info = await self._fetch_user_nav(merged)
                vip_status = nav_info.get("vipStatus", 0)
                vip_type = nav_info.get("vipType", 0)
                tier = "vip" if (vip_status == 1 or vip_type > 0) else "member"
                uname = nav_info.get("uname", account.get("name", "Bilibili User"))

                BilibiliAccountDB.update_data(
                    account_id,
                    merged,
                    tier=tier,
                    name=f"Default ({uname})" if uname else None,
                )
                BilibiliAccountDB.update_status(account_id, "alive")

                account_dict = BilibiliAccountDB.get(account_id)
                if account_dict:
                    self.get_cookie_path(account_dict, format="netscape")
                    self.get_cookie_path(account_dict, format="text")
                self._sync_default_cookie_files(account_id)

                logger.info("bilibili_service: successfully refreshed account %d (%s, tier=%s)", account_id, uname, tier)
                return {
                    "success": True,
                    "refreshed": True,
                    "message": f"Đã làm mới session Bilibili thành công ({uname}, tier: {tier})!",
                    "account_id": account_id,
                    "tier": tier,
                    "username": uname,
                    "has_refresh_token": True,
                }
        except Exception as exc:
            logger.warning("bilibili_service: check_and_refresh_cookie error for account %d: %s", account_id, exc)
            return {"success": False, "message": f"Exception during refresh: {exc}"}

    async def refresh_all_accounts(self) -> list[dict[str, Any]]:
        """Check and refresh all non-dead Bilibili accounts."""
        accounts = BilibiliAccountDB.list()
        results = []
        for acc in accounts:
            acc_id = acc.get("id")
            if acc_id is None:
                continue
            if acc.get("status") == "dead":
                continue
            try:
                res = await self.check_and_refresh_cookie(int(acc_id))
                results.append({"id": acc_id, "name": acc.get("name"), **res})
            except Exception as exc:
                logger.warning("bilibili_service: error refreshing account %s: %s", acc_id, exc)
                results.append({"id": acc_id, "name": acc.get("name"), "success": False, "message": str(exc)})
        return results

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

            # Đăng nhập thành công! Lấy cookies từ resp.cookies và URL query
            cookies_dict = dict(resp.cookies)
            url_str = data.get("url", "")
            if url_str:
                try:
                    parsed_q = parse_qs(urlparse(url_str).query)
                    for k, vals in parsed_q.items():
                        if vals and k not in cookies_dict:
                            cookies_dict[k] = vals[0]
                except Exception as exc:
                    logger.debug("bilibili qr poll: failed to parse url query: %s", exc)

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
        account_id: int | None = None,
    ) -> int:
        """Lưu hoặc cập nhật session đăng nhập Bilibili vào DB và filesystem."""
        accounts = BilibiliAccountDB.list()
        target_account = None

        if account_id is not None:
            target_account = next((a for a in accounts if a.get("id") == account_id), None)
        elif dedeuserid:
            for acc in accounts:
                acc_data = acc.get("data")
                if isinstance(acc_data, dict) and str(acc_data.get("DedeUserID")) == str(dedeuserid):
                    target_account = acc
                    break

        if target_account:
            actual_id = target_account["id"]
            old_data = target_account.get("data") if isinstance(target_account.get("data"), dict) else {}
            merged_cookies = {**old_data, **cookies}
            BilibiliAccountDB.update_data(actual_id, merged_cookies, tier=tier, name=name)
            BilibiliAccountDB.update_status(actual_id, "alive")
            logger.info("bilibili_service: updated account %d (%s, tier=%s)", actual_id, name, tier)
        else:
            actual_id = BilibiliAccountDB.add(name, cookies, tier=tier)
            BilibiliAccountDB.update_status(actual_id, "alive")
            logger.info("bilibili_service: added new account %d (%s, tier=%s)", actual_id, name, tier)

        # Cập nhật các file cookie tĩnh cho BBDown và yt-dlp
        account_dict = BilibiliAccountDB.get(actual_id)
        if account_dict:
            self.get_cookie_path(account_dict, format="netscape")
            self.get_cookie_path(account_dict, format="text")

        # Đồng bộ sang data/cookies/cookies_bilibili_default.txt và .json
        self._sync_default_cookie_files(actual_id)
        return actual_id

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
