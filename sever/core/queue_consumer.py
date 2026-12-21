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

from sever.core.contracts import (
    PRIORITY_QUEUE_STAGES,
    QUEUE_ITEM_SCHEMAS,
    validate_queue_item,
)

logger = logging.getLogger(__name__)


def _queue_stage_name(queue_name: str) -> str | None:
    """Resolve *queue_name* to its pipeline stage for validation/canonicalisation.

    Accepts ``queue:{stage}`` for every schema stage and the registered
    ``queue:{stage}:priority`` siblings. Unknown names return ``None`` so
    callers can reject them instead of silently skipping validation.
    """
    if not queue_name.startswith("queue:"):
        return None
    stage = queue_name.split(":", 1)[1]
    if stage in QUEUE_ITEM_SCHEMAS:
        return stage
    base, sep, suffix = stage.partition(":")
    if sep and suffix == "priority" and base in PRIORITY_QUEUE_STAGES:
        return base
    return None


def _canonical_queue_item(stage: str | None, item: dict) -> dict:
    base_stage = stage.split(":", 1)[0] if stage and ":" in stage else stage
    # ``retry_count`` is only diagnostics (workers read the counter from the
    # durable hash, never from the queue payload). Producers attach it at
    # different times (nack path vs recovery requeue), so two serialisations
    # of the same item differ byte-wise and survive the byte-exact LREM dedup
    # — the same segment ends up queued twice and gets TTS'd twice. Strip it
    # at the queue boundary so every producer emits the identical payload.
    # ``_source_queue`` is runtime routing metadata stamped by ``dequeue``
    # so retries return to the queue the item was actually consumed from;
    # it must never be serialised into the payload either.
    item = {k: v for k, v in item.items() if k not in ("retry_count", "_source_queue")}
    if base_stage == "audio_chunk":
        from sever.core.contracts import normalize_audio_job_item

        return normalize_audio_job_item(item)
    if base_stage == "stt":
        return {
            **item,
            "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}",
        }
    if base_stage == "overlay_chunk":
        lang = item.get("language")
        if lang:
            return {
                **item,
                "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}:{lang}",
            }
        return {
            **item,
            "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}",
        }
    if base_stage == "tts":
        lang = item.get("language") or "vi"
        return {
            **item,
            "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}:segment:{item['segment_index']}:{lang}",
        }
    return item


def _legacy_queue_item_variants(stage: str | None, item: dict) -> list[dict]:
    base_stage = stage.split(":", 1)[0] if stage and ":" in stage else stage
    if base_stage == "stt":
        return [
            {**item, "item_id": f"{item['job_id']}:chunk:{item['chunk_index']}"},
            {**item, "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}"},
        ]
    if base_stage == "overlay_chunk":
        lang = item.get("language")
        if lang:
            return [
                {**item, "item_id": f"{item['job_id']}:chunk:{item['chunk_index']}:{lang}"},
                {**item, "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}:{lang}"},
                {**item, "item_id": f"{item['job_id']}:chunk:{item['chunk_index']}"},
                {**item, "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}"},
            ]
        return [
            {**item, "item_id": f"{item['job_id']}:chunk:{item['chunk_index']}"},
            {**item, "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}"},
        ]
    if base_stage == "tts":
        lang = item.get("language") or "vi"
        return [
            {
                **item,
                "item_id": f"{item['job_id']}:chunk:{item['chunk_index']}:segment:{item['segment_index']}:{lang}",
            },
            {
                **item,
                "item_id": f"job:{item['job_id']}:chunk:{item['chunk_index']}:segment:{item['segment_index']}:{lang}",
            },
        ]
    return [item]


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

    async def dequeue(self, queue_name: str | list[str], timeout: int = 1) -> Optional[dict]:
        """Block until an item is available on *queue_name* or *timeout* expires.

        Uses ``BLPOP`` which atomically pops from the left of the list (or lists in priority order).
        The item is considered consumed immediately — there is no separate ack step
        for Redis Lists (unlike Redis Streams with consumer groups).

        Args:
            queue_name: Redis key of the queue list (or list of queue keys in priority order).
            timeout: Seconds to block waiting for an item.  ``0`` blocks
                indefinitely.  Defaults to ``1``.

        Returns:
            Decoded item dict, or ``None`` when the timeout expires with no
            item available.
        """
        result = await self._redis.blpop(queue_name, timeout=timeout)
        if result is None:
            logger.debug("dequeue timeout on %s (no item within %ds)", queue_name, timeout)
            return None

        key, raw = result
        source_queue = key.decode() if isinstance(key, bytes) else key
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        try:
            item = json.loads(text)
            if not isinstance(item, dict):
                raise ValueError("queue payload must be a JSON object")
        except (json.JSONDecodeError, ValueError) as exc:
            dead_letter = f"{source_queue}:dead_letter"
            record = json.dumps(
                {"queue": source_queue, "raw_payload": text, "error": str(exc)},
                sort_keys=True,
            )
            try:
                await self._redis.rpush(dead_letter, record)
            except Exception:
                # BLPOP already removed the item. Put original payload back at
                # queue head before surfacing DLQ failure; never silently lose it.
                try:
                    await self._redis.lpush(source_queue, raw)
                except AttributeError:
                    # Minimal Redis doubles may omit LPUSH; RPUSH still retains
                    # payload rather than dropping it (production Redis has LPUSH).
                    await self._redis.rpush(source_queue, text)
                logger.exception("dequeue: dead-letter write failed for %s; item restored", source_queue)
                raise
            logger.error("dequeue: invalid JSON on %s — dead-lettered: %r", source_queue, text)
            return None

        # Stamp the actual queue the item was consumed from so retry paths can
        # requeue onto the queue it was actually consumed from.
        item["_source_queue"] = source_queue
        logger.debug("dequeued item from %s: %s", source_queue, item.get("item_id", "<unknown>"))
        return item

    async def enqueue(self, queue_name: str, item: dict) -> None:
        """Push *item* to the *right* (tail) of *queue_name* via ``RPUSH``.

        Normal enqueue — item will be processed in FIFO order.

        Args:
            queue_name: Redis key of the queue list.
            item: Dict to serialise and push.
        """
        stage = _queue_stage_name(queue_name)
        if stage is None and queue_name.startswith("queue:"):
            raise ValueError(
                f"enqueue: unknown queue {queue_name!r} — not a registered stage or priority queue"
            )
        if stage is not None:
            validate_queue_item(stage, item)
        item = _canonical_queue_item(stage, item)
        from sever.core.revisions import revision_context

        if stage == "final_concat" or (stage is not None and revision_context.get()):
            from sever.core.blackboard import BlackboardClient

            await BlackboardClient(self._redis).enqueue_stage_item(
                stage, item, destination=queue_name if stage != "final_concat" else None,
            )
            return
        serialised = json.dumps(item, sort_keys=True)
        async with self._redis.pipeline(transaction=True) as pipe:
            for variant in _legacy_queue_item_variants(stage, item):
                pipe.lrem(queue_name, 0, json.dumps(variant, sort_keys=True))
            pipe.rpush(queue_name, serialised)
            await pipe.execute()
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
        if stage is None and queue_name.startswith("queue:"):
            raise ValueError(
                f"nack: unknown queue {queue_name!r} — not a registered stage or priority queue"
            )
        if stage is not None:
            validate_queue_item(stage, item)
        # Canonicalise like enqueue so the LPUSHed copy is byte-identical to
        # the normal copy and the next enqueue's LREM dedup removes it.
        item = _canonical_queue_item(stage, item)
        if stage == "final_concat":
            from sever.core.blackboard import BlackboardClient

            await BlackboardClient(self._redis).enqueue_stage_item(stage, item, front=True)
            return
        serialised = json.dumps(item, sort_keys=True)
        await self._redis.lpush(queue_name, serialised)
        logger.warning(
            "nack: re-enqueued item to front of %s: %s",
            queue_name,
            item.get("item_id", "<unknown>"),
        )
