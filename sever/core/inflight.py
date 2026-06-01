"""InflightService — thin delegation layer over BlackboardClient for inflight claims.

Provides a focused API for Stage Workers to claim, renew, release, and validate
inflight keys without importing BlackboardClient directly everywhere.

Usage::

    from sever.core.inflight import InflightService
    from sever.core.blackboard import BlackboardClient

    bb = BlackboardClient(redis_client)
    inflight = InflightService(bb)

    claimed = await inflight.claim(
        stage="translate",
        item_id="seg-42",
        worker_id="translate-worker-1",
        ttl=60,
        payload={"job_id": "job-123", "chunk_index": "0", "segment_index": "2",
                 "claimed_at": "2024-01-01T00:00:00+00:00",
                 "heartbeat_at": "2024-01-01T00:00:00+00:00"},
    )
    if not claimed:
        # Another worker already holds the inflight key — skip this item.
        ...
"""

from __future__ import annotations

import logging

from sever.core.blackboard import BlackboardClient

logger = logging.getLogger(__name__)


class InflightService:
    """Delegates inflight claim operations to :class:`~sever.core.blackboard.BlackboardClient`.

    All methods are thin wrappers that add structured logging and a consistent
    interface for Stage Workers.

    Args:
        blackboard: An initialised :class:`BlackboardClient` instance.
    """

    def __init__(self, blackboard: BlackboardClient) -> None:
        self._blackboard = blackboard

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def claim(
        self,
        stage: str,
        item_id: str,
        worker_id: str,
        ttl: int,
        payload: dict[str, str],
    ) -> bool:
        """Atomically claim *item_id* at *stage* for *worker_id* using SET NX.

        Delegates to :meth:`~BlackboardClient.create_inflight`.

        Args:
            stage: Pipeline stage name, e.g. ``"translate"``.
            item_id: Unique identifier for the item being claimed.
            worker_id: ID of the worker making the claim.
            ttl: Time-to-live in seconds for the inflight key.
            payload: Additional fields to store in the inflight record
                (e.g. ``job_id``, ``chunk_index``, ``segment_index``,
                ``claimed_at``, ``heartbeat_at``).

        Returns:
            ``True`` when the claim was created, ``False`` when another worker
            already holds the inflight key.
        """
        result = await self._blackboard.create_inflight(
            stage=stage,
            item_id=item_id,
            worker_id=worker_id,
            ttl=ttl,
            extra=payload,
        )
        if result:
            logger.debug(
                "inflight claimed: stage=%s item_id=%s worker=%s ttl=%ds",
                stage, item_id, worker_id, ttl,
            )
        else:
            logger.warning(
                "inflight claim rejected (already held): stage=%s item_id=%s",
                stage, item_id,
            )
        return result

    async def renew(self, stage: str, item_id: str, ttl: int) -> bool:
        """Extend the TTL of an existing inflight key.

        Delegates to :meth:`~BlackboardClient.renew_inflight`.

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
            ttl: New time-to-live in seconds.

        Returns:
            ``True`` when the key existed and was renewed, ``False`` when it
            had already expired.
        """
        result = await self._blackboard.renew_inflight(stage=stage, item_id=item_id, ttl=ttl)
        if result:
            logger.debug("inflight renewed: stage=%s item_id=%s ttl=%ds", stage, item_id, ttl)
        else:
            # Deferred items (e.g. publish series-order block) intentionally
            # release inflight before the renewal task next ticks. Logging at
            # DEBUG keeps the defer path quiet while still flagging unexpected
            # renew misses for operators inspecting at higher verbosity.
            logger.debug(
                "inflight renew failed (key expired?): stage=%s item_id=%s", stage, item_id
            )
        return result

    async def release(self, stage: str, item_id: str) -> None:
        """Delete the inflight key for *(stage, item_id)*.

        Delegates to :meth:`~BlackboardClient.delete_inflight`.  A no-op when
        the key does not exist (already expired or never created).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
        """
        await self._blackboard.delete_inflight(stage=stage, item_id=item_id)
        logger.debug("inflight released: stage=%s item_id=%s", stage, item_id)

    async def is_valid(self, stage: str, item_id: str) -> bool:
        """Return ``True`` when a non-expired inflight key exists for *(stage, item_id)*.

        Delegates to :meth:`~BlackboardClient.is_inflight_valid`.

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.

        Returns:
            ``True`` if the key exists (TTL > 0), ``False`` otherwise.
        """
        result = await self._blackboard.is_inflight_valid(stage=stage, item_id=item_id)
        logger.debug(
            "inflight is_valid: stage=%s item_id=%s → %s", stage, item_id, result
        )
        return result
