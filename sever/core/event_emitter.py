"""EventEmitter — async Redis Stream producer/consumer for pipeline events.

Wraps ``XADD``, ``XREADGROUP``, ``XGROUP_CREATE``, and ``XACK`` so that
callers work with typed :class:`~sever.core.events.PipelineEvent` objects
rather than raw Redis Stream dicts.
"""

from __future__ import annotations

import logging
from typing import List, Tuple

import redis.asyncio as aioredis

from sever.core.events import PipelineEvent

logger = logging.getLogger(__name__)

_BUSYGROUP_PREFIX = "BUSYGROUP"
_NOGROUP_PREFIX = "NOGROUP"


class EventEmitter:
    """Async Redis Stream producer/consumer for :class:`PipelineEvent` objects.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
        stream_key: Redis Stream key. Defaults to ``"events:pipeline"``.
    """

    def __init__(
        self,
        redis: aioredis.Redis,
        stream_key: str = "events:pipeline",
    ) -> None:
        self._redis = redis
        self._stream_key = stream_key

    async def emit(self, event: PipelineEvent) -> None:
        """Publish a PipelineEvent to the Redis Stream via ``XADD``."""
        payload = event.to_dict()
        maxlen = 20000
        try:
            from sever.config.static import _get_positive_int_env
            maxlen = _get_positive_int_env("SEVER_EVENTS_STREAM_MAXLEN", 20000)
        except Exception:
            maxlen = 20000
        await self._redis.xadd(self._stream_key, payload, maxlen=maxlen, approximate=True)
        logger.debug(
            "event emitted: stream=%s stage=%s status=%s job_id=%s",
            self._stream_key, event.stage, event.status, event.job_id,
        )

    async def consume(
        self,
        consumer_group: str,
        consumer_name: str,
        count: int = 10,
    ) -> List[Tuple[str, PipelineEvent]]:
        """Read pending messages from the stream via a consumer group.

        Uses ``XREADGROUP`` with ``>`` to fetch only new (undelivered) messages.

        Returns:
            List of ``(message_id, PipelineEvent)`` tuples.
        """
        try:
            results = await self._redis.xreadgroup(
                consumer_group,
                consumer_name,
                {self._stream_key: ">"},
                count=count,
            )
        except aioredis.ResponseError as exc:
            if _NOGROUP_PREFIX not in str(exc):
                raise
            await self.create_consumer_group(consumer_group)
            results = await self._redis.xreadgroup(
                consumer_group,
                consumer_name,
                {self._stream_key: ">"},
                count=count,
            )

        events: List[Tuple[str, PipelineEvent]] = []
        if not results:
            return events

        for _stream, messages in results:
            for msg_id, fields in messages:
                msg_id_str = msg_id.decode() if isinstance(msg_id, bytes) else msg_id
                decoded_fields: dict[str, str] = {
                    (k.decode() if isinstance(k, bytes) else k): (
                        v.decode() if isinstance(v, bytes) else v
                    )
                    for k, v in fields.items()
                }
                try:
                    event = PipelineEvent.from_dict(decoded_fields)
                    events.append((msg_id_str, event))
                except (KeyError, ValueError):
                    logger.warning(
                        "consume: failed to deserialize message %s — acking and skipping", msg_id_str
                    )
                    await self._redis.xack(self._stream_key, consumer_group, msg_id_str)

        return events

    async def create_consumer_group(self, consumer_group: str) -> None:
        """Create a consumer group, creating the stream if needed.

        Silently ignores BUSYGROUP error if the group already exists.
        """
        try:
            await self._redis.xgroup_create(
                self._stream_key, consumer_group, id="0", mkstream=True,
            )
            logger.info(
                "consumer group created: stream=%s group=%s",
                self._stream_key, consumer_group,
            )
        except aioredis.ResponseError as exc:
            if _BUSYGROUP_PREFIX in str(exc):
                logger.debug(
                    "consumer group already exists (BUSYGROUP ignored): stream=%s group=%s",
                    self._stream_key, consumer_group,
                )
            else:
                raise

    async def ack(self, consumer_group: str, message_id: str) -> None:
        """Acknowledge a processed message via ``XACK``."""
        await self._redis.xack(self._stream_key, consumer_group, message_id)
        logger.debug(
            "message acked: stream=%s group=%s msg_id=%s",
            self._stream_key, consumer_group, message_id,
        )
