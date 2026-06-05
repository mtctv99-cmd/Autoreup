from __future__ import annotations

import json
import logging
import os
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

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
