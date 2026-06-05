import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from sever.data.db import BilibiliAccountDB

logger = logging.getLogger(__name__)

class BilibiliProfileService:
    @staticmethod
    def get_best_profile(tier_required: str = "guest") -> dict | None:
        """Select an ALIVE profile with the required tier or higher.
        
        Priority: vip > member > guest
        """
        accounts = BilibiliAccountDB.list()
        alive_accounts = [acc for acc in accounts if acc["status"] == "alive"]
        
        if not alive_accounts:
            logger.warning("No ALIVE Bilibili accounts found in pool")
            return None
            
        tier_priority = {"vip": 3, "member": 2, "guest": 1}
        required_prio = tier_priority.get(tier_required, 1)
        
        # Filter by tier
        eligible = [
            acc for acc in alive_accounts 
            if tier_priority.get(acc["tier"], 1) >= required_prio
        ]
        
        if not eligible:
            logger.warning(f"No Bilibili accounts found with tier >= {tier_required}")
            # Fallback to any alive account if guest is requested
            if tier_required == "guest":
                eligible = alive_accounts
            else:
                return None
                
        # Simple selection: most recently updated/checked first (or random)
        # For now, just pick the first eligible one
        return eligible[0]

    @staticmethod
    def mark_expired(account_id: int) -> None:
        """Mark an account as expired."""
        logger.info(f"Marking Bilibili account {account_id} as EXPIRED")
        BilibiliAccountDB.update_status(account_id, "expired")

    @staticmethod
    def mark_blocked(account_id: int) -> None:
        """Mark an account as blocked."""
        logger.info(f"Marking Bilibili account {account_id} as BLOCKED")
        BilibiliAccountDB.update_status(account_id, "blocked")

    @staticmethod
    def get_cookies_file(account_id: int) -> str | None:
        """Export cookies to a temporary Netscape format file."""
        account = BilibiliAccountDB.get(account_id)
        if not account or not account["data"]:
            return None
            
        import tempfile
        import os
        
        # Bilibili cookies in DB are usually a dict of {name: value}
        cookies_dict = account["data"]
        
        # Create Netscape format content
        # .bilibili.com	TRUE	/	FALSE	1745678900	name	value
        lines = ["# Netscape HTTP Cookie File\n"]
        for name, value in cookies_dict.items():
            # Expiry: 1 year from now if not specified
            expiry = int(time.time() + 31536000)
            lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t{expiry}\t{name}\t{value}\n")
            
        tmp_dir = Path("/tmp/sever_cookies")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        
        tmp_path = tmp_dir / f"cookies_bili_{account_id}.txt"
        tmp_path.write_text("".join(lines))
        
        return str(tmp_path)

    @staticmethod
    async def verify_account(account_id: int) -> bool:
        """Check if the account's cookies are still valid via Bilibili /x/web-interface/nav API."""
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
                    logger.info("Bilibili verify_account: HTTP %d for account %d", resp.status_code, account_id)
                    BilibiliProfileService.mark_expired(account_id)
                    return False
                body = resp.json()
                if body.get("data", {}).get("isLogin") is True:
                    return True
                logger.info("Bilibili verify_account: account %d not logged in", account_id)
                BilibiliProfileService.mark_expired(account_id)
                return False
        except Exception as exc:
            logger.warning("Bilibili verify_account: error for account %d: %s", account_id, exc)
            return False
