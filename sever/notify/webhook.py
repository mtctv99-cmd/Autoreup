"""Minimal alert webhook.

Prod had no outbound notification: incidents were only visible in logs, so a
leaked browser or a logged-out profile was found hours later. This module is
the single exit point for operational alerts; it is a no-op when
``SEVER_ALERT_WEBHOOK`` is unset, and it never raises into the caller.
"""

from __future__ import annotations

import asyncio
import logging
import os

logger = logging.getLogger(__name__)


def webhook_url() -> str:
    return (os.getenv("SEVER_ALERT_WEBHOOK") or "").strip()


async def notify(text: str, *, title: str = "Sever alert", level: str = "warning") -> bool:
    """POST one alert; returns False when disabled or the post failed."""
    url = webhook_url()
    logger.warning("%s [%s]: %s", title, level, text)
    if not url:
        return False
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                url,
                json={"title": title, "level": level, "text": text},
            )
        return 200 <= response.status_code < 300
    except Exception as exc:  # network, DNS, bad URL — never break the worker
        logger.debug("notify: webhook post failed: %s", exc)
        return False


def notify_soon(text: str, *, title: str = "Sever alert", level: str = "warning") -> None:
    """Fire an alert from sync or async code without awaiting it."""
    if not webhook_url():
        logger.warning("%s [%s]: %s", title, level, text)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("%s [%s]: %s", title, level, text)
        return
    loop.create_task(notify(text, title=title, level=level))
