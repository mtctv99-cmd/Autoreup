from __future__ import annotations

from uuid import uuid4

import redis.asyncio as aioredis

from sever.browser_controller.worker import BrowserControllerWorker
from sever.control.registry import get_worker_type_definition
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import dequeue_queue_names
from sever.core.event_emitter import EventEmitter
from sever.core.heartbeat import HeartbeatService
from sever.core.inflight import InflightService
from sever.core.metrics import MetricsAdapter
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.observer.observer_worker import PipelineObserverWorker
from sever.recovery.recovery_worker import RecoveryWorker
from sever.telemetry.delivery_worker import TelemetryDeliveryWorker
from sever.upload_queue.worker import UploadQueueWorker
from sever.workers.audio_chunk_worker import AudioChunkWorker
from sever.workers.download_worker import DownloadWorker
from sever.workers.watermark_worker import WatermarkWorker
from sever.workers.job_init_worker import JobInitWorker
from sever.workers.final_concat_worker import FinalConcatWorker
from sever.workers.metadata_worker import MetadataWorker
from sever.workers.overlay_chunk_worker import OverlayChunkWorker
from sever.workers.publish_worker import PublishWorker
from sever.workers.stt_worker import STTWorker
from sever.workers.thumbnail_worker import ThumbnailWorker
from sever.workers.translate_worker import TranslateWorker
from sever.workers.tts_worker import TTSWorker
from sever.workers.watcher_worker import WatcherWorker


STAGE_WORKER_CLASSES = {
    "job_init": JobInitWorker,
    "metadata": MetadataWorker,
    "download": DownloadWorker,
    "watermark": WatermarkWorker,
    "audio_chunk": AudioChunkWorker,
    "stt": STTWorker,
    "translate": TranslateWorker,
    "tts": TTSWorker,
    "overlay_chunk": OverlayChunkWorker,
    "final_concat": FinalConcatWorker,
    "publish": PublishWorker,
}


class ControlWorkerRuntime(WorkerRuntimeBase):
    def __init__(
        self,
        *,
        worker_name: str,
        worker_id: str,
        redis: aioredis.Redis,
        wrapped: WorkerRuntimeBase,
    ) -> None:
        super().__init__()
        self.worker_name = worker_name
        self.worker_id = worker_id
        self._wrapped = wrapped
        self._heartbeat = HeartbeatService(redis)

    async def run(self) -> None:
        await self._heartbeat.start(self.worker_id)
        await self._heartbeat.renew_once()
        self._wrapped._running = True
        try:
            await self._wrapped.run()
        finally:
            await self._heartbeat.mark_stopping()
            await self._heartbeat.stop()

    async def stop(self) -> None:
        await super().stop()
        await self._wrapped.stop()


def build_worker_runtime(worker_name: str, redis: aioredis.Redis):
    definition = get_worker_type_definition(worker_name)
    if definition is None:
        raise ValueError(f"Unknown worker type: {worker_name}")

    if worker_name in STAGE_WORKER_CLASSES:
        worker_id = f"{worker_name}-{uuid4().hex[:8]}"
        blackboard = BlackboardClient(redis)
        queue_consumer = QueueConsumerBase(redis)
        heartbeat = HeartbeatService(redis)
        inflight = InflightService(blackboard)
        metrics = MetricsAdapter(redis)
        event_emitter = EventEmitter(redis)
        worker_cls = STAGE_WORKER_CLASSES[worker_name]
        dequeue_queues = dequeue_queue_names(worker_name)
        return worker_cls(
            redis=redis,
            blackboard=blackboard,
            queue_consumer=queue_consumer,
            heartbeat=heartbeat,
            inflight=inflight,
            metrics=metrics,
            stage=worker_name,
            queue_name=dequeue_queues,
            worker_id=worker_id,
            event_emitter=event_emitter,
        )

    worker_id = f"{worker_name}-{uuid4().hex[:8]}"
    if worker_name == "watcher":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=WatcherWorker(redis),
        )
    if worker_name == "observer":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=PipelineObserverWorker(redis=redis, event_emitter=EventEmitter(redis)),
        )
    if worker_name == "recovery":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=RecoveryWorker(redis=redis, blackboard=BlackboardClient(redis), event_emitter=EventEmitter(redis)),
        )
    if worker_name == "upload_queue":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=UploadQueueWorker(redis=redis),
        )
    if worker_name == "browser_controller":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=BrowserControllerWorker(redis=redis, worker_id=worker_id),
        )
    if worker_name == "telemetry_delivery":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=TelemetryDeliveryWorker(redis=redis),
        )
    if worker_name == "thumbnail":
        return ControlWorkerRuntime(
            worker_name=worker_name,
            worker_id=worker_id,
            redis=redis,
            wrapped=ThumbnailWorker(redis=redis),
        )

    raise ValueError(f"Worker type {worker_name} is not buildable yet")
