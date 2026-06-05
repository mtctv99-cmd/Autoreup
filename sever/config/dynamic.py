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

# Shared Redis connection for dynamic config lookups (lazy-init).
_shared_redis: aioredis.Redis | None = None


def _get_dynamic_redis() -> aioredis.Redis:
    global _shared_redis
    if _shared_redis is None:
        _shared_redis = aioredis.from_url(get_redis_url(), decode_responses=True)
    return _shared_redis


async def get_shared_tier_configs() -> list[dict]:
    try:
        from sever.data.db import SettingsDB

        configs = SettingsDB.hydrated_shared_tier_configs()
        if isinstance(configs, list) and configs:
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



async def get_worker_bilibili_profile_override(worker_type: str) -> str | None:
    """Get worker-specific Bilibili profile override from SettingsDB.

    Args:
        worker_type: One of "metadata", "download", "watcher"
    """
    try:
        from sever.data.db import SettingsDB

        overrides = SettingsDB.get("worker_profile_overrides") or {}
        key = f"{worker_type}_bilibili_profile"
        value = overrides.get(key)
        if value and isinstance(value, str) and value.strip():
            return value.strip()
    except Exception as exc:
        logger.debug("dynamic config: failed to get worker profile override: %s", exc)
    return None


async def get_keep_job_output_artifacts() -> bool:
    """Check if job output artifacts should be kept after render/publish."""
    try:
        from sever.data.db import SettingsDB

        pipeline_output = SettingsDB.get("pipeline_output") or {}
        return bool(pipeline_output.get("keep_job_output_artifacts", False))
    except Exception as exc:
        logger.debug("dynamic config: failed to check keep_job_output_artifacts: %s", exc)
    return False


async def get_target_channels_for_job(job_id: str) -> list[str]:
    try:
        redis = _get_dynamic_redis()
        raw = await redis.hget(f"job:{job_id}", "target_channels")
        if raw:
            value = raw.decode() if isinstance(raw, bytes) else raw
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(channel) for channel in parsed if channel]
    except Exception as exc:
        logger.debug("dynamic config: failed to get target channels for job %s: %s", job_id, exc)
    return []
