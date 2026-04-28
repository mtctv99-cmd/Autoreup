"""Dynamic config for sever without app-layer services."""

from __future__ import annotations

import json
import logging
from typing import Any

import redis.asyncio as aioredis

from sever.config.runtime_settings import (
    get_default_render_profile,
    get_render_profile,
    get_runtime_settings,
)
from sever.config.static import get_redis_url

logger = logging.getLogger(__name__)


async def get_shared_tier_configs() -> list[dict]:
    try:
        from sever.data.db import SettingsDB

        configs = SettingsDB.get("shared_tier_configs")
        if isinstance(configs, list):
            return configs
    except Exception as exc:
        logger.warning("dynamic config: failed to get sqlite tier configs: %s", exc)

    try:
        all_settings = await get_runtime_settings()
        worker_settings = all_settings.get("workers", {})
        configs = (
            worker_settings.get("SHARED_TIER_CONFIGS")
            or worker_settings.get("TRANSLATE_TIER_CONFIGS")
            or worker_settings.get("METADATA_TIER_CONFIGS")
            or []
        )
        if isinstance(configs, list):
            return configs
    except Exception as exc:
        logger.warning("dynamic config: failed to get tier configs: %s", exc)
    return []


async def get_render_config(profile_id: str = "0") -> dict[str, Any]:
    try:
        return await get_render_profile(profile_id)
    except Exception as exc:
        logger.warning(
            "dynamic config: render profile unavailable for %s: %s",
            profile_id,
            exc,
        )
        return get_default_render_profile()



async def get_target_channels_for_job(job_id: str) -> list[str]:
    try:
        redis = aioredis.from_url(get_redis_url())
        raw = await redis.hget(f"job:{job_id}", "target_channels")
        await redis.aclose()
        if raw:
            value = raw.decode() if isinstance(raw, bytes) else raw
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(channel) for channel in parsed if channel]
    except Exception as exc:
        logger.debug("dynamic config: failed to get target channels for job %s: %s", job_id, exc)
    return []
