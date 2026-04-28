from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import List, Optional

import redis.asyncio as aioredis

from sever.core.keys import system_logs_key

DEFAULT_LOG_LIMIT = 100
MAX_LOG_HISTORY = 1000

class LogService:
    """Service for managing system-wide logs in Redis."""

    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def append_log(self, level: str, message: str, actor: str = "system"):
        """Append a log entry to the Redis list and cap the size."""
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": level.upper(),
            "actor": actor,
            "message": message
        }
        key = system_logs_key()
        await self.redis.rpush(key, json.dumps(entry))
        await self.redis.ltrim(key, -MAX_LOG_HISTORY, -1)

    async def get_logs(self, limit: int = DEFAULT_LOG_LIMIT, offset: int = 0) -> List[dict]:
        """Fetch logs from Redis with pagination."""
        key = system_logs_key()
        # LRANGE is inclusive, and we want most recent logs first if possible,
        # but the standard log viewer usually expects chronological order.
        # We store chronological (RPUSH), so we read the tail.
        
        total = await self.redis.llen(key)
        if total == 0:
            return []

        # Calculate start and end indices for LRANGE (negative indices for tail)
        start = max(0, total - offset - limit)
        end = max(0, total - offset - 1)
        
        if start > end:
            return []

        raw_entries = await self.redis.lrange(key, start, end)
        
        entries = []
        for raw in raw_entries:
            try:
                entries.append(json.loads(raw))
            except (json.JSONDecodeError, TypeError):
                continue
                
        return entries
