"""WatcherStateClient — Authority cho Watcher-specific state.

Theo Constitution Rule 5, state authority phải được tập trung.
WatcherStateClient quản lý:
- Playlist source metadata (playlist:source:{id})
- Source internal queues (playlist:source:{id}:queue)
- Source seen sets (playlist:source:{id}:seen)
- Watcher command queue (queue:watcher_command)

KHÔNG quản lý workflow state (job/chunk/segment) - đó là trách nhiệm của BlackboardClient.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import redis.asyncio as aioredis

from sever.core.keys import (
    playlist_source_key,
    playlist_source_queue_key,
    playlist_source_seen_key,
    playlist_sources_all,
    watcher_source_jobs_key,
    watcher_queue,
)

logger = logging.getLogger(__name__)


class WatcherStateClient:
    """Centralized authority cho Watcher-specific state operations.
    
    Tách biệt khỏi BlackboardClient để giữ separation of concerns:
    - BlackboardClient: Workflow state (jobs, chunks, segments, queues)
    - WatcherStateClient: Watcher state (playlist sources, internal queues)
    """

    def __init__(self, redis: aioredis.Redis):
        self._redis = redis

    # ==================== Source Metadata Operations ====================

    async def update_scan_metadata(self, key: str, fields: dict[str, str]) -> None:
        await self._redis.hset(key, mapping=fields)

    async def update_source_scan_time(self, source_id: str, timestamp: str) -> None:
        """Update last_scan timestamp cho source.
        
        Args:
            source_id: Unique source identifier
            timestamp: ISO 8601 timestamp string
        """
        await self._redis.hset(playlist_source_key(source_id), "last_scan", timestamp)
        logger.debug("Updated scan time for source %s: %s", source_id, timestamp)

    async def update_source_metadata(self, source_id: str, fields: dict[str, str]) -> None:
        """Update multiple metadata fields cho source.
        
        Args:
            source_id: Unique source identifier
            fields: Dictionary of field names to values
        """
        if not fields:
            return
        await self._redis.hset(playlist_source_key(source_id), mapping=fields)
        logger.debug("Updated %d fields for source %s", len(fields), source_id)

    async def get_source_metadata(self, source_id: str) -> dict[str, str]:
        """Get all metadata fields cho source.
        
        Args:
            source_id: Unique source identifier
            
        Returns:
            Dictionary of field names to values (decoded strings)
        """
        raw_data = await self._redis.hgetall(playlist_source_key(source_id))
        return {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw_data.items()
        }

    async def register_source(self, source_id: str, fields: dict[str, str]) -> None:
        """Register new playlist source.

        Args:
            source_id: Unique source identifier
            fields: Initial metadata fields
        """
        pipe = self._redis.pipeline(transaction=True)
        pipe.hset(playlist_source_key(source_id), mapping=fields)
        pipe.sadd(playlist_sources_all(), source_id)
        await pipe.execute()
        logger.info("Registered new source: %s", source_id)

    async def delete_source(self, source_id: str) -> None:
        """Delete source và tất cả related data.
        
        Args:
            source_id: Unique source identifier
        """
        pipe = self._redis.pipeline()
        pipe.delete(playlist_source_key(source_id))
        pipe.delete(playlist_source_queue_key(source_id))
        pipe.delete(playlist_source_seen_key(source_id))
        pipe.delete(f"source:shortfilm:{source_id}")
        pipe.delete(f"source:shortfilm:{source_id}:queue")
        pipe.delete(f"source:shortfilm:{source_id}:seen")
        pipe.delete(f"watcher:source:{source_id}:jobs")
        pipe.srem(playlist_sources_all(), source_id)
        await pipe.execute()
        logger.info("Deleted source: %s", source_id)

    async def list_all_sources(self) -> set[str]:
        """Get all registered source IDs.
        
        Returns:
            Set of source IDs (decoded strings)
        """
        raw_ids = await self._redis.smembers(playlist_sources_all())
        return {
            (sid.decode() if isinstance(sid, bytes) else sid)
            for sid in raw_ids
        }

    # ==================== Source Queue Operations ====================

    async def push_to_source_queue(self, source_id: str, items: list[str]) -> None:
        """Push items vào source internal queue (FIFO).
        
        Args:
            source_id: Unique source identifier
            items: List of JSON-encoded video metadata strings
        """
        if not items:
            return
        await self._redis.rpush(playlist_source_queue_key(source_id), *items)
        logger.debug("Pushed %d items to source %s queue", len(items), source_id)

    async def get_source_queue_items(
        self, source_id: str, start: int = 0, end: int = -1
    ) -> list[str]:
        """Get items từ source queue.
        
        Args:
            source_id: Unique source identifier
            start: Start index (0-based)
            end: End index (-1 for all)
            
        Returns:
            List of items (decoded strings)
        """
        raw_items = await self._redis.lrange(
            playlist_source_queue_key(source_id), start, end
        )
        return [
            (item.decode() if isinstance(item, bytes) else item)
            for item in raw_items
        ]

    async def get_source_queue_length(self, source_id: str) -> int:
        """Get số lượng items trong source queue.
        
        Args:
            source_id: Unique source identifier
            
        Returns:
            Queue length
        """
        return await self._redis.llen(playlist_source_queue_key(source_id))

    async def rewrite_source_queue(self, source_id: str, items: list[str]) -> None:
        """Atomically rewrite source queue với items mới.
        
        Dùng pipeline để đảm bảo atomicity.
        
        Args:
            source_id: Unique source identifier
            items: New list of items (replaces entire queue)
        """
        queue_key = playlist_source_queue_key(source_id)
        pipe = self._redis.pipeline()
        pipe.delete(queue_key)
        if items:
            pipe.rpush(queue_key, *items)
        await pipe.execute()
        logger.debug("Rewrote source %s queue with %d items", source_id, len(items))

    # ==================== Generic Queue / Set Operations ====================

    async def push_queue_items(self, queue_key: str, items: list[str]) -> None:
        """Push items vào một queue bất kỳ."""
        if not items:
            return
        await self._redis.rpush(queue_key, *items)

    async def rewrite_queue(self, queue_key: str, items: list[str]) -> None:
        """Atomically rewrite a queue with new items."""
        pipe = self._redis.pipeline()
        pipe.delete(queue_key)
        if items:
            pipe.rpush(queue_key, *items)
        await pipe.execute()

    async def add_to_seen_set(self, set_key: str, member: str) -> bool:
        """Add member to seen set. Returns True if new."""
        return bool(await self._redis.sadd(set_key, member))

    async def mark_watcher_job(self, source_id: str, job_id: str) -> None:
        """Track a job_id for a watcher source."""
        await self._redis.sadd(watcher_source_jobs_key(source_id), job_id)

    # ==================== Source Seen Set Operations ====================

    async def mark_as_seen(self, source_id: str, identity: str) -> bool:
        """Mark video identity as seen cho source.
        
        Args:
            source_id: Unique source identifier
            identity: Video identity (BVID hoặc composite key)
            
        Returns:
            True nếu identity mới (chưa seen), False nếu đã seen
        """
        result = await self._redis.sadd(playlist_source_seen_key(source_id), identity)
        return result > 0

    async def is_seen(self, source_id: str, identity: str) -> bool:
        """Check xem video identity đã seen chưa.
        
        Args:
            source_id: Unique source identifier
            identity: Video identity
            
        Returns:
            True nếu đã seen, False nếu chưa
        """
        return await self._redis.sismember(
            playlist_source_seen_key(source_id), identity
        )

    async def get_seen_count(self, source_id: str) -> int:
        """Get số lượng videos đã seen cho source.
        
        Args:
            source_id: Unique source identifier
            
        Returns:
            Count of seen videos
        """
        return await self._redis.scard(playlist_source_seen_key(source_id))

    # ==================== Watcher Command Queue ====================

    async def send_command(
        self,
        command: str,
        args: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        """Send a JSON command envelope to the watcher command queue.

        Supported commands include SCAN for existing sources, CREATE_JOB for
        explicit watcher jobs, and DRIP for forced drip-feed processing.
        """
        from datetime import datetime, timezone
        
        message = {
            "command": command,
            "args": args,
            "payload": payload or {},
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        }
        await self._redis.rpush(watcher_queue(), json.dumps(message))
        logger.info("Watcher command sent: %s", message)
