from __future__ import annotations

from uuid import uuid4

import redis.asyncio as aioredis

from sever.control.registry import get_worker_type_definition
from sever.core.blackboard import BlackboardClient
from sever.core.event_emitter import EventEmitter
from sever.core.heartbeat import HeartbeatService
from sever.core.inflight import InflightService
from sever.core.metrics import MetricsAdapter
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.observer.observer_worker import PipelineObserverWorker
from sever.recovery.recovery_worker import RecoveryWorker
from sever.workers.audio_chunk_worker import AudioChunkWorker
from sever.workers.download_worker import DownloadWorker
from sever.workers.job_init_worker import JobInitWorker
from sever.workers.merge_worker import MergeWorker
from sever.workers.metadata_worker import MetadataWorker
from sever.workers.publish_worker import PublishWorker
from sever.workers.qc_worker import QCWorker
from sever.workers.segment_render_worker import SegmentRenderWorker
from sever.workers.stt_worker import STTWorker
from sever.workers.translate_worker import TranslateWorker
from sever.workers.tts_worker import TTSWorker
from sever.workers.video_clip_worker import VideoClipWorker
from sever.workers.watcher_worker import WatcherWorker


STAGE_WORKER_CLASSES = {
    "job_init": JobInitWorker,
    "metadata": MetadataWorker,
    "download": DownloadWorker,
    "audio_chunk": AudioChunkWorker,
    "stt": STTWorker,
    "translate": TranslateWorker,
    "tts": TTSWorker,
    "qc": QCWorker,
    "video_clip": VideoClipWorker,
    "segment_render": SegmentRenderWorker,
    "merge": MergeWorker,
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
        self._wrapped._running = True
        await self._heartbeat.start(self.worker_id)
        await self._heartbeat.renew_once()
        try:
            await self._wrapped.run()
        finally:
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
        return worker_cls(
            redis=redis,
            blackboard=blackboard,
            queue_consumer=queue_consumer,
            heartbeat=heartbeat,
            inflight=inflight,
            metrics=metrics,
            stage=worker_name,
            queue_name=f"queue:{worker_name}",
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

    raise ValueError(f"Worker type {worker_name} is not buildable yet")
