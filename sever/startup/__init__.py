"""Startup service for sever.

Entry point::

    from sever.startup import run_startup
    summary = await run_startup(redis_client, event_emitter)
"""

from __future__ import annotations

import logging
from typing import Optional

import redis.asyncio as aioredis

from sever.config.static import ensure_scratch_dir
from sever.core.event_emitter import EventEmitter
from sever.startup.resume import startup_resume
from sever.startup.sanitize import startup_sanitize

logger = logging.getLogger(__name__)


async def run_startup(
    redis: aioredis.Redis,
    event_emitter: Optional[EventEmitter] = None,
) -> dict:
    """Run the full startup sequence: sanitize then resume.

    Phase 1 — sanitize: deletes ephemeral keys. Re-raises on failure.
    Phase 2 — resume: requeues interrupted items. Logs but continues on error.

    Returns:
        Combined summary dict with keys:
        deleted_workers, deleted_inflight, deleted_locks, resumed_items, failed_items
    """
    scratch_dir = ensure_scratch_dir()
    logger.info("run_startup: scratch dir ready at %s", scratch_dir)

    try:
        sanitize_summary = await startup_sanitize(redis)
    except Exception as exc:
        logger.error("run_startup: startup_sanitize failed — aborting: %s", exc, exc_info=True)
        raise

    resume_summary: dict = {"resumed_items": 0, "failed_items": 0}
    try:
        resume_summary = await startup_resume(redis, event_emitter)
    except Exception as exc:
        logger.error("run_startup: startup_resume error — %s", exc, exc_info=True)

    combined = {**sanitize_summary, **resume_summary}
    logger.info("run_startup: complete — %s", combined)
    return combined
