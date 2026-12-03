"""Amplitude tracking client for backend events."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Configuration
AMPLITUDE_API_KEY = os.getenv("AMPLITUDE_API_KEY", "")
AMPLITUDE_ENABLED = os.getenv("AMPLITUDE_ENABLED", "true").lower() == "true"
AMPLITUDE_BATCH_URL = "https://api2.amplitude.com/2/httpapi"
AMPLITUDE_TIMEOUT_SECONDS = 5.0

# User ID (stable identifier for single-user system)
_USER_ID: str | None = None


def get_user_id() -> str:
    """Get stable user ID for single-user system."""
    global _USER_ID
    if _USER_ID is None:
        _USER_ID = f"usr_{socket.gethostname()}"
    return _USER_ID


async def track(
    event_name: str,
    properties: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> None:
    """Send event to Amplitude HTTP API.

    Args:
        event_name: Event name (e.g., "job.created")
        properties: Event properties dict
        user_id: User ID (defaults to system user ID)
    """
    if not AMPLITUDE_ENABLED:
        logger.debug("Amplitude tracking disabled, skipping event: %s", event_name)
        return

    if not AMPLITUDE_API_KEY:
        logger.warning("Amplitude API key not set, cannot track event: %s", event_name)
        return

    payload = {
        "api_key": AMPLITUDE_API_KEY,
        "events": [{
            "user_id": user_id or get_user_id(),
            "event_type": event_name,
            "event_properties": properties or {},
            "time": int(datetime.now(timezone.utc).timestamp() * 1000),
        }]
    }

    try:
        async with httpx.AsyncClient(timeout=AMPLITUDE_TIMEOUT_SECONDS) as client:
            response = await client.post(AMPLITUDE_BATCH_URL, json=payload)
            if response.status_code == 200:
                logger.debug("Amplitude event sent: %s", event_name)
            else:
                logger.warning(
                    "Amplitude track failed: status=%s event=%s response=%s",
                    response.status_code, event_name, response.text
                )
    except httpx.TimeoutException:
        logger.warning("Amplitude track timeout: event=%s", event_name)
    except Exception as exc:
        logger.error("Amplitude track error: event=%s error=%s", event_name, exc)


async def track_batch(events: list[dict[str, Any]]) -> bool:
    """Send multiple events to Amplitude in a single batch.

    Args:
        events: List of event dicts with keys: event_name, properties, user_id (optional)
    """
    if not AMPLITUDE_ENABLED or not AMPLITUDE_API_KEY:
        return True

    if not events:
        return True

    amplitude_events = []
    for event in events:
        amplitude_events.append({
            "user_id": event.get("user_id") or get_user_id(),
            "event_type": event["event_name"],
            "event_properties": event.get("properties", {}),
            "time": event.get("time") or int(datetime.now(timezone.utc).timestamp() * 1000),
            **({"insert_id": event["insert_id"]} if event.get("insert_id") else {}),
        })

    payload = {
        "api_key": AMPLITUDE_API_KEY,
        "events": amplitude_events,
    }

    try:
        async with httpx.AsyncClient(timeout=AMPLITUDE_TIMEOUT_SECONDS) as client:
            response = await client.post(AMPLITUDE_BATCH_URL, json=payload)
            if response.status_code == 200:
                logger.debug("Amplitude batch sent: %d events", len(events))
                return True
            else:
                logger.warning(
                    "Amplitude batch failed: status=%s count=%d response=%s",
                    response.status_code, len(events), response.text
                )
    except Exception as exc:
        logger.error("Amplitude batch error: count=%d error=%s", len(events), exc)

    return False
