"""QueueConsumerBase — Redis List-backed queue consumer for sever workers.

Implements dequeue (BLPOP), enqueue (RPUSH), ack (no-op for Redis Lists), and
nack (LPUSH — re-enqueue to front so the item is retried next).

Usage::

    import redis.asyncio as aioredis
    from sever.core.queue_consumer import QueueConsumerBase

    redis_client = aioredis.from_url("redis://localhost:6379")
    consumer = QueueConsumerBase(redis_client)

    item = await consumer.dequeue("queue:translate", timeout=5)
    if item:
        # process …
        await consumer.ack(item)
    else:
        # timeout — no item available
        pass
"""

from __future__ import annotations

import json
import logging
from typing import Optional

import redis.asyncio as aioredis

from sever.core.contracts import QUEUE_ITEM_SCHEMAS, validate_queue_item

logger = logging.getLogger(__name__)


def _queue_stage_name(queue_name: str) -> str | None:
    if not queue_name.startswith("queue:"):
        return None
    stage = queue_name.split(":", 1)[1]
    return stage if stage in QUEUE_ITEM_SCHEMAS else None


class QueueConsumerBase:
    """Redis List-backed queue consumer.

    Items are serialised as JSON strings.  ``dequeue`` uses ``BLPOP`` so the
    call blocks (up to *timeout* seconds) rather than busy-polling.  ``nack``
    re-enqueues to the *front* of the list via ``LPUSH`` so the item is the
    next one picked up.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
    """

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def dequeue(self, queue_name: str, timeout: int = 5) -> Optional[dict]:
        """Block until an item is available on *queue_name* or *timeout* expires.

        Uses ``BLPOP`` which atomically pops from the left of the list.  The
        item is considered consumed immediately — there is no separate ack step
        for Redis Lists (unlike Redis Streams with consumer groups).

        Args:
            queue_name: Redis key of the queue list, e.g. ``"queue:translate"``.
            timeout: Seconds to block waiting for an item.  ``0`` blocks
                indefinitely.  Defaults to ``5``.

        Returns:
            Decoded item dict, or ``None`` when the timeout expires with no
            item available.
        """
        result = await self._redis.blpop(queue_name, timeout=timeout)
        if result is None:
            logger.debug("dequeue timeout on %s (no item within %ds)", queue_name, timeout)
            return None

        _key, raw = result
        text = raw.decode() if isinstance(raw, bytes) else raw
        try:
            item: dict = json.loads(text)
            logger.debug("dequeued item from %s: %s", queue_name, item.get("item_id", "<unknown>"))
            return item
        except json.JSONDecodeError:
            logger.error("dequeue: corrupt JSON on %s — dropping item: %r", queue_name, text)
            return None

    async def enqueue(self, queue_name: str, item: dict) -> None:
        """Push *item* to the *right* (tail) of *queue_name* via ``RPUSH``.

        Normal enqueue — item will be processed in FIFO order.

        Args:
            queue_name: Redis key of the queue list.
            item: Dict to serialise and push.
        """
        stage = _queue_stage_name(queue_name)
        if stage is not None:
            validate_queue_item(stage, item)
        serialised = json.dumps(item)
        await self._redis.rpush(queue_name, serialised)
        logger.debug("enqueued item to %s: %s", queue_name, item.get("item_id", "<unknown>"))

    async def ack(self, item: dict) -> None:  # noqa: ARG002
        """Acknowledge successful processing of *item*.

        For Redis Lists this is a no-op: the item was already removed from the
        queue by ``BLPOP`` at dequeue time.

        Args:
            item: The item dict that was dequeued (unused).
        """
        # Redis List semantics: BLPOP is destructive — no explicit ack needed.
        logger.debug("ack (no-op for Redis List): %s", item.get("item_id", "<unknown>"))

    async def nack(self, item: dict, queue_name: str) -> None:
        """Re-enqueue *item* to the *front* of *queue_name* via ``LPUSH``.

        The item will be the next one dequeued, giving it priority over items
        already waiting in the queue.

        Args:
            item: The item dict to re-enqueue.
            queue_name: Redis key of the queue list to push back to.
        """
        stage = _queue_stage_name(queue_name)
        if stage is not None:
            validate_queue_item(stage, item)
        serialised = json.dumps(item)
        await self._redis.lpush(queue_name, serialised)
        logger.warning(
            "nack: re-enqueued item to front of %s: %s",
            queue_name,
            item.get("item_id", "<unknown>"),
        )
