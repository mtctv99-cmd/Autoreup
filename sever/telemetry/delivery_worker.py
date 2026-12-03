"""Telemetry delivery worker - forwards Redis PipelineEvents to Amplitude."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import redis.asyncio as aioredis

from sever.core.event_emitter import EventEmitter
from sever.core.events import PipelineEvent
from sever.telemetry.client import track_batch

logger = logging.getLogger(__name__)

CONSUMER_GROUP = "telemetry_delivery"
CONSUMER_NAME = "delivery_worker_1"
BATCH_SIZE = 50
POLL_INTERVAL_SECONDS = 1.0


class TelemetryDeliveryWorker:
    """Consumes PipelineEvents from Redis Stream and forwards to Amplitude."""

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        self._emitter = EventEmitter(redis)
        self._running = False

    async def run(self) -> None:
        """Main worker loop."""
        self._running = True
        logger.info("TelemetryDeliveryWorker started")

        # Ensure consumer group exists
        await self._emitter.create_consumer_group(CONSUMER_GROUP)

        while self._running:
            try:
                # Consume events from Redis Stream
                events = await self._pending_events()
                if not events:
                    events = await self._emitter.consume(
                        CONSUMER_GROUP,
                        CONSUMER_NAME,
                        count=BATCH_SIZE,
                    )

                if events:
                    await self._process_batch(events)
                else:
                    await asyncio.sleep(POLL_INTERVAL_SECONDS)

            except asyncio.CancelledError:
                logger.info("TelemetryDeliveryWorker cancelled")
                break
            except Exception as exc:
                logger.error("TelemetryDeliveryWorker error: %s", exc, exc_info=True)
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def _process_batch(self, events: list[tuple[str, PipelineEvent]]) -> None:
        """Process a batch of PipelineEvents and forward to Amplitude."""
        amplitude_events = []

        for msg_id, pipeline_event in events:
            # Transform PipelineEvent → Amplitude event
            amplitude_event = self._transform_event(pipeline_event)
            if amplitude_event:
                amplitude_event["insert_id"] = f"pipeline:{msg_id}"
                try:
                    amplitude_event["time"] = int(datetime.fromisoformat(pipeline_event.ts.replace("Z", "+00:00")).timestamp() * 1000)
                except (ValueError, TypeError, AttributeError, OverflowError):
                    # Redis stream IDs retain the original enqueue time even
                    # when an older producer wrote an invalid event timestamp.
                    amplitude_event["time"] = int(str(msg_id).split("-", 1)[0])
                amplitude_events.append(amplitude_event)

        if amplitude_events and not await track_batch(amplitude_events):
            raise RuntimeError("Telemetry batch not accepted; retaining pending events")
        for msg_id, _ in events:
            await self._emitter.ack(CONSUMER_GROUP, msg_id)

    async def _pending_events(self) -> list[tuple[str, PipelineEvent]]:
        """Replay our durable pending messages before reading new ones, including after restart."""
        results = await self._redis.xreadgroup(CONSUMER_GROUP, CONSUMER_NAME,
                                              {"events:pipeline": "0"}, count=BATCH_SIZE)
        events = []
        for _, messages in results or []:
            for msg_id, fields in messages:
                decoded = {(k.decode() if isinstance(k, bytes) else k):
                           (v.decode() if isinstance(v, bytes) else v) for k, v in fields.items()}
                mid = msg_id.decode() if isinstance(msg_id, bytes) else msg_id
                try:
                    events.append((mid, PipelineEvent.from_dict(decoded)))
                except (KeyError, ValueError):
                    logger.warning("Skipping malformed telemetry event %s", mid)
                    await self._emitter.ack(CONSUMER_GROUP, mid)
        return events

    def _transform_event(self, event: PipelineEvent) -> dict[str, Any] | None:
        """Transform PipelineEvent to Amplitude event format."""
        # Map PipelineEvent status to tracking plan events
        if event.status == "started":
            event_name = "stage.started"
        elif event.status == "done":
            event_name = "stage.completed"
        elif event.status == "failed":
            event_name = "stage.failed"
        else:
            # Skip other statuses (retry_scheduled, interrupted, alert)
            return None

        properties = {
            "job_id": event.job_id,
            "stage": event.stage,
        }

        if event.chunk_index is not None:
            properties["chunk_index"] = event.chunk_index

        if event.segment_index is not None:
            properties["segment_index"] = event.segment_index

        if event.status == "failed":
            if event.error_code:
                properties["error_code"] = event.error_code
            if event.error_message:
                # Truncate to 500 chars
                properties["error_message"] = event.error_message[:500]
            properties["retry_count"] = event.retry_count

        return {
            "event_name": event_name,
            "properties": properties,
        }

    async def stop(self) -> None:
        """Stop the worker."""
        self._running = False
