from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import redis.asyncio as aioredis
from fastapi import APIRouter, Body, Depends, File, Form, Query, UploadFile, status, HTTPException
from fastapi.params import Path as PathParam
from fastapi.params import Depends as DependsParam
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from sever.api.schemas import ApiResponse, ok
from sever.api.services.actions import (
    enqueue_manual_retry,
)
from sever.api.services.jobs import (
    build_job_counts_payload,
    build_job_list_payload,
    cancel_job_or_error,
    create_job_payload,
    job_audit_response_from_payloads,
    job_detail_response_from_payload,
    job_list_response_from_payload,
    job_summary_response_from_payload,
    normalize_pagination_limit,
    normalize_pagination_offset,
    normalize_status_filters,
    read_job_audit_response_payloads,
    read_job_detail_payload_or_error,
    update_job_payload,
    delete_job_payload,
    prune_orphan_job_payload,
)
from sever.api.services.metrics import (
    metrics_snapshot_response_from_payload,
    build_metrics_snapshot,
    queue_metrics_snapshot_response_from_payload,
    build_queue_metrics_snapshot,
    worker_metrics_snapshot_response_from_payload,
    build_worker_metrics_snapshot,
)
from sever.api.services.profiles import ProfileService
from sever.services.iqiyi_source_service import IqiyiSourceService
from sever.services.translation_service import LANGUAGE_RULES
from sever.api.services.logs import LogService
from sever.services.tts_service import get_tts_service
from sever.api.services.artifacts import ArtifactService
from sever.api.services.workers import (
    list_worker_summaries,
    worker_detail_response_from_payload,
    workers_list_response_from_payloads,
)
from sever.api.services.system import (
    build_system_capabilities_payload,
    build_system_control_response_payload_or_error,
    build_system_status_payload,
    system_control_response_from_payload,
    system_status_response_from_payload,
    build_worker_scale_detail_payload_or_error,
    build_worker_start_detail_payload_or_error,
    build_worker_stop_detail_payload_or_error,
    get_worker_detail_payload_or_error,
)
from sever.api.services.settings import (
    activate_settings_payload,
    build_current_settings_payload,
    build_settings_history_payload,
    build_settings_schema_payload,
    build_validation_error,
    rollback_settings_payload,
    settings_payload_response_from_payload,
    validate_settings_payload,
)
from sever.api.services.watcher import (
    PlaylistCreateRequest,
    WatcherCommandRequest,
    WatcherService,
)
from sever.control.runtime import WorkerRuntimeManager
from sever.telemetry.client import track
from sever.api.routes.short_films import create_short_film_source
from sever.adapters_tts import TTSAdapter
from pathlib import Path
import tempfile

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v2", tags=["main"])


async def _get_redis() -> aioredis.Redis:
    from sever.api.app import get_redis

    return await get_redis()


def _get_runtime_manager() -> WorkerRuntimeManager | None:
    from sever.api.app import get_runtime_manager

    return get_runtime_manager()


class CreateJobRequest(BaseModel):
    source_url: str
    title: Optional[str] = None
    download_type: Optional[str] = None
    series_mode: Optional[str] = None
    render_profile_id: Optional[str] = None
    voice_id: Optional[str] = None
    target_channels: Optional[List[str]] = None
    upload_immediately: Optional[bool] = None
    series_title_reuse: Optional[bool] = None
    intro_trim_seconds: Optional[float] = None
    excluded_episodes: Optional[List[int]] = None


class SourcePreviewRequest(BaseModel):
    source_url: str


class JobSummary(BaseModel):
    job_ids: list[str] = []
    job_id: str
    status: str
    created_at: str
    title: Optional[str]


class JobDetail(BaseModel):
    job_id: str
    status: str
    source_url: str
    title: Optional[str]
    created_at: str
    updated_at: str
    job_stage_states: dict[str, str]
    chunk_stage_scopes: List[str]
    segment_stage_scopes: List[str]
    pipeline_meta: dict[str, Any]
    capabilities: dict[str, bool]


class JobCounts(BaseModel):
    total: int
    by_status: dict[str, int]


class JobList(BaseModel):
    items: List[JobSummary]
    total: int
    offset: int
    limit: int


class AuditRecord(BaseModel):
    job_id: str
    stage: str
    attempt: int
    decision: str
    reason: str
    actor: str
    ts: str
    chunk_index: Optional[int]
    segment_index: Optional[int]


class RetryRequest(BaseModel):
    stage: Optional[str] = None
    item_id: Optional[str] = None
    chunk_index: Optional[int] = None
    segment_index: Optional[int] = None
    reason: str = "manual retry"


class WorkerInstance(BaseModel):
    worker_key: str
    runtime_status: str
    last_heartbeat_at: Optional[str]
    queue: Optional[str]
    current_job: Optional[str]


class WorkerTypeSummary(BaseModel):
    name: str
    instances: List[WorkerInstance]
    actual_scale: int
    desired_scale: Optional[int]
    desired_state: str
    capabilities: dict[str, bool]


class WorkersList(BaseModel):
    items: List[WorkerTypeSummary]


class WorkerDetail(BaseModel):
    name: str
    instances: List[WorkerInstance]
    actual_scale: int
    desired_scale: int
    desired_state: str
    capabilities: dict[str, bool]


class WorkerScaleRequest(BaseModel):
    desired_scale: int


class StageMetrics(BaseModel):
    stage: str
    queue_depth: int
    metrics: Dict[str, str]


class WorkerHealth(BaseModel):
    worker_key: str
    runtime_status: str
    last_heartbeat_at: Optional[str]
    heartbeat_age_seconds: Optional[float]
    healthy: bool


class MetricsSnapshot(BaseModel):
    stages: List[StageMetrics]
    workers: List[WorkerHealth]


class QueueMetricsSnapshot(BaseModel):
    stages: List[StageMetrics]


class WorkerMetricsSnapshot(BaseModel):
    workers: List[WorkerHealth]


class SystemStatus(BaseModel):
    service: str
    api_version: str
    redis_connected: bool
    capabilities: dict[str, bool]


class SystemControlResponse(BaseModel):
    action: str
    status: str
    message: str


class SettingsPayload(BaseModel):
    settings: dict[str, Any]
    version: Optional[dict[str, Any]] = None


class SettingsPayloadRequest(BaseModel):
    settings: dict[str, Any]


class ActivateSettingsRequest(BaseModel):
    settings: dict[str, Any]
    actor: str = "api"
    reason: str = "settings activation"


class RollbackSettingsRequest(BaseModel):
    target_version_id: Optional[str] = None
    version_id: Optional[str] = None

    @property
    def effective_version_id(self) -> Optional[str]:
        return self.target_version_id or self.version_id


class JobUpdateRequest(BaseModel):
    title: Optional[str] = None
    target_channels: Optional[List[str]] = None
    voice_id: Optional[str] = None
    render_profile_id: Optional[str] = None


class TTSPreviewRequest(BaseModel):
    text: str
    voice_config: dict[str, Any]


class PlaylistUpdateRequest(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    profile_id: Optional[str] = None
    target_channels: Optional[List[str]] = None
    active: Optional[bool] = None


class PlaylistVideoConfigUpdateRequest(BaseModel):
    render_profile_id: Optional[str] = None
    voice_id: Optional[str] = None
    target_channels: Optional[List[str]] = None
    title: Optional[str] = None


class PlaylistReorderRequest(BaseModel):
    video_ids: List[str]


class PlaylistReupRequest(BaseModel):
    target_channels: Optional[List[str]] = None


async def _validate_source_url(url: str) -> None:
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Invalid source_url: must be http or https")
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(status_code=400, detail="Invalid source_url: no hostname")
    try:
        loop = asyncio.get_running_loop()
        addrs = await loop.run_in_executor(None, socket.getaddrinfo, hostname, 80)
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Invalid source_url: could not resolve hostname")
    for addr in addrs:
        ip_str = addr[4][0]
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid source_url: private IP not allowed ({ip_str})",
            )


def _normalize_runtime_manager(runtime_manager: WorkerRuntimeManager | None) -> WorkerRuntimeManager | None:
    if isinstance(runtime_manager, DependsParam):
        return None
    return runtime_manager


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@router.get("/health")
async def health() -> dict[str, str]:
    from sever.version import APP_VERSION
    return {"status": "ok", "version": APP_VERSION}


@router.post("/sources/preview", response_model=ApiResponse[dict[str, Any]])
async def preview_source(body: SourcePreviewRequest) -> ApiResponse[dict[str, Any]]:
    """Tự nhận diện nguồn; trả tên nguồn + danh sách tập cho UI."""
    url = (body.source_url or "").strip()
    await _validate_source_url(url)
    if not IqiyiSourceService.is_iqiyi_url(url):
        return ok({"source": "bilibili", "source_name": "Bilibili", "episodes": []})
    videos = await IqiyiSourceService().discover_videos(url)
    first = videos[0] if videos else {}
    return ok({
        "source": "iqiyi",
        "source_name": "iQIYI",
        "series_identity": first.get("series_identity") or "",
        "album_id": first.get("album_id") or "",
        "title": first.get("series_title") or "",
        "episodes": [
            {"episode": item["episode"], "title": item["title"], "identity": item["identity"]}
            for item in videos
        ],
    })


# === /api/v2/jobs ============================

@router.post("/jobs", response_model=ApiResponse[JobSummary], status_code=status.HTTP_201_CREATED)
async def create_job(
    body: CreateJobRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[JobSummary]:
    now = _now_iso()
    await _validate_source_url(body.source_url)
    series_mode = (body.series_mode or "").strip().lower() or None
    if series_mode and series_mode != "merge":
        raise HTTPException(status_code=400, detail="Invalid series_mode: only 'merge' is supported")
    iqiyi_merge = IqiyiSourceService.is_iqiyi_url(body.source_url) and series_mode == "merge"
    if body.download_type == "short_film" and not iqiyi_merge:
        result = await create_short_film_source(
            redis,
            url=body.source_url,
            name=body.title,
            voice_id=body.voice_id,
            target_channels=body.target_channels,
        )
        payload = {
            "job_id": result["id"],
            "status": "source_created",
            "created_at": now,
            "title": body.title or f"Short Film Source {result['id']}",
        }
        return ok(job_summary_response_from_payload(payload, JobSummary))

    if body.download_type == "playlist" and not iqiyi_merge:

        playlist_options: dict[str, Any] = {}
        if body.voice_id:
            playlist_options["voice_id"] = body.voice_id
        if body.upload_immediately is not None:
            playlist_options["upload_immediately"] = body.upload_immediately
        if body.series_title_reuse is not None:
            playlist_options["series_title_reuse"] = body.series_title_reuse
        if body.excluded_episodes is not None:
            playlist_options["excluded_episodes"] = [int(ep) for ep in body.excluded_episodes]

        service = WatcherService(redis)
        result = await service.add_playlist(PlaylistCreateRequest(
            url=body.source_url,
            name=body.title,
            profile_id=body.render_profile_id or "",
            target_channels=body.target_channels or [],
            source_type="playlist",
            active=True,
            options=playlist_options,
        ))
        payload = {
            "job_id": result["id"],
            "status": "source_created",
            "created_at": now,
            "title": body.title or f"Playlist Source {result['id']}",
        }
        return ok(job_summary_response_from_payload(payload, JobSummary))

    try:
        payload = await create_job_payload(
            redis,
            source_url=body.source_url,
            title=body.title,
            download_type="video" if iqiyi_merge else body.download_type,
            series_mode=series_mode,
            render_profile_id=body.render_profile_id,
            voice_id=body.voice_id,
            target_channels=body.target_channels,
            upload_immediately=body.upload_immediately,
            series_title_reuse=body.series_title_reuse,
            intro_trim_seconds=body.intro_trim_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ok(job_summary_response_from_payload(payload, JobSummary))


@router.get("/jobs", response_model=ApiResponse[JobList])
async def list_jobs(
    status: Optional[List[str]] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[JobList]:
    payload = await build_job_list_payload(
        redis,
        status=normalize_status_filters(status),
        limit=normalize_pagination_limit(limit),
        offset=normalize_pagination_offset(offset),
    )
    return ok(job_list_response_from_payload(payload, JobList))


@router.get("/jobs/counts", response_model=ApiResponse[JobCounts])
async def get_job_counts(redis: aioredis.Redis = Depends(_get_redis)) -> ApiResponse[JobCounts]:
    return ok(JobCounts.model_validate(await build_job_counts_payload(redis)))


@router.get("/jobs/{job_id}", response_model=ApiResponse[JobDetail])
async def get_job(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[JobDetail]:
    payload = await read_job_detail_payload_or_error(redis, job_id)
    return ok(job_detail_response_from_payload(payload, JobDetail))


@router.get("/jobs/{job_id}/audit", response_model=ApiResponse[List[AuditRecord]])
async def get_job_audit(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[List[AuditRecord]]:
    payloads = await read_job_audit_response_payloads(
        redis,
        job_id,
        on_parse_error=lambda bad_job_id: logger.warning(
            "audit: failed to parse entry for job %s — skipping", bad_job_id
        ),
    )
    return ok(job_audit_response_from_payloads(payloads, AuditRecord))


@router.post("/jobs/{job_id}/retry", response_model=ApiResponse[dict[str, str]])
async def retry_job(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    body: RetryRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, str]]:
    return ok(
        await enqueue_manual_retry(
            redis,
            job_id=job_id,
            stage=body.stage,
            item_id=body.item_id,
            chunk_index=body.chunk_index,
            segment_index=body.segment_index,
            reason=body.reason,
        )
    )


@router.post("/jobs/{job_id}/cancel", response_model=ApiResponse[dict[str, str]])
async def cancel_job(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, str]]:
    return ok(await cancel_job_or_error(redis, job_id))


@router.delete("/jobs/{job_id}", response_model=ApiResponse[dict[str, str]])
async def delete_job(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, str]]:
    return ok(await delete_job_payload(redis, job_id))


@router.post("/jobs/{job_id}/prune-orphan", response_model=ApiResponse[dict[str, Any]])
async def prune_orphan_job(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    dry_run: bool = Query(default=True),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    return ok(await prune_orphan_job_payload(redis, job_id, dry_run=dry_run))


@router.patch("/jobs/{job_id}/chunks/{chunk_index}/segments/{segment_index}", response_model=ApiResponse)
async def edit_job_segment(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    chunk_index: int = PathParam(ge=0),
    segment_index: int = PathParam(ge=0),
    body: dict[str, Any] = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse:
    from sever.api.services.jobs import edit_segment_payload
    return ok(await edit_segment_payload(redis, job_id, chunk_index, segment_index, body))


@router.patch("/jobs/{job_id}", response_model=ApiResponse[JobDetail])
async def update_job(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    body: JobUpdateRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[JobDetail]:
    payload = await update_job_payload(redis, job_id, body.model_dump(exclude_unset=True))
    return ok(job_detail_response_from_payload(payload, JobDetail))


# === /api/v2/workers =========================

@router.get("/workers", response_model=ApiResponse[WorkersList])
async def list_workers(
    redis: aioredis.Redis = Depends(_get_redis),
    runtime_manager: WorkerRuntimeManager | None = Depends(_get_runtime_manager),
) -> ApiResponse[WorkersList]:
    payloads = await list_worker_summaries(redis, _normalize_runtime_manager(runtime_manager))
    return ok(workers_list_response_from_payloads(payloads, WorkersList))


@router.get("/workers/{worker_name}", response_model=ApiResponse[WorkerDetail])
async def get_worker(
    worker_name: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
    runtime_manager: WorkerRuntimeManager | None = Depends(_get_runtime_manager),
) -> ApiResponse[WorkerDetail]:
    payload = await get_worker_detail_payload_or_error(worker_name, redis, _normalize_runtime_manager(runtime_manager))
    return ok(worker_detail_response_from_payload(payload, WorkerDetail))


@router.post("/workers/{worker_name}/start", response_model=ApiResponse[WorkerDetail])
async def start_worker(
    worker_name: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
    runtime_manager: WorkerRuntimeManager | None = Depends(_get_runtime_manager),
) -> ApiResponse[WorkerDetail]:
    payload = await build_worker_start_detail_payload_or_error(
        worker_name,
        redis,
        _normalize_runtime_manager(runtime_manager),
    )
    return ok(worker_detail_response_from_payload(payload, WorkerDetail))


@router.post("/workers/{worker_name}/stop", response_model=ApiResponse[WorkerDetail])
async def stop_worker(
    worker_name: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
    runtime_manager: WorkerRuntimeManager | None = Depends(_get_runtime_manager),
) -> ApiResponse[WorkerDetail]:
    payload = await build_worker_stop_detail_payload_or_error(
        worker_name,
        redis,
        _normalize_runtime_manager(runtime_manager),
    )
    return ok(worker_detail_response_from_payload(payload, WorkerDetail))


@router.post("/workers/{worker_name}/scale", response_model=ApiResponse[WorkerDetail])
async def scale_worker(
    worker_name: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    body: WorkerScaleRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
    runtime_manager: WorkerRuntimeManager | None = Depends(_get_runtime_manager),
) -> ApiResponse[WorkerDetail]:
    payload = await build_worker_scale_detail_payload_or_error(
        worker_name,
        body.desired_scale,
        redis,
        _normalize_runtime_manager(runtime_manager),
    )
    return ok(worker_detail_response_from_payload(payload, WorkerDetail))


# === /api/v2/metrics =========================

@router.get("/metrics", response_model=ApiResponse[MetricsSnapshot])
async def get_metrics(
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[MetricsSnapshot]:
    payload = await build_metrics_snapshot(redis)
    return ok(metrics_snapshot_response_from_payload(payload, MetricsSnapshot))


@router.get("/metrics/queues", response_model=ApiResponse[QueueMetricsSnapshot])
async def get_queue_metrics(
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[QueueMetricsSnapshot]:
    payload = await build_queue_metrics_snapshot(redis)
    return ok(queue_metrics_snapshot_response_from_payload(payload, QueueMetricsSnapshot))


@router.get("/metrics/workers", response_model=ApiResponse[WorkerMetricsSnapshot])
async def get_worker_metrics(
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[WorkerMetricsSnapshot]:
    payload = await build_worker_metrics_snapshot(redis)
    return ok(worker_metrics_snapshot_response_from_payload(payload, WorkerMetricsSnapshot))


# === /api/v2/settings ========================

@router.get("/settings", response_model=ApiResponse[SettingsPayload])
async def get_settings(
) -> ApiResponse[SettingsPayload]:
    return ok(settings_payload_response_from_payload(SettingsPayload, await build_current_settings_payload()))


@router.get("/settings/schema", response_model=ApiResponse[dict[str, Any]])
async def get_settings_schema(
) -> ApiResponse[dict[str, object]]:
    return ok(build_settings_schema_payload())


@router.post("/settings/validate", response_model=ApiResponse[dict[str, Any]])
async def validate_settings(
    body: SettingsPayloadRequest,
) -> ApiResponse[dict[str, object]]:
    try:
        return ok(validate_settings_payload(body.settings))
    except ValueError as exc:
        raise build_validation_error(exc) from exc


@router.post("/settings/activate", response_model=ApiResponse[SettingsPayload])
async def activate_settings(
    body: ActivateSettingsRequest,
) -> ApiResponse[SettingsPayload]:
    try:
        payload = activate_settings_payload(body.settings, actor=body.actor, reason=body.reason)
    except ValueError as exc:
        raise build_validation_error(exc) from exc
    return ok(settings_payload_response_from_payload(SettingsPayload, payload))


@router.get("/settings/history", response_model=ApiResponse[dict[str, Any]])
async def get_settings_history(
    limit: int = Query(default=10, ge=1, le=100),
) -> ApiResponse[dict[str, object]]:
    return ok(build_settings_history_payload(limit=limit))


@router.post("/settings/rollback", response_model=ApiResponse[SettingsPayload])
async def rollback_settings(
    body: RollbackSettingsRequest,
) -> ApiResponse[SettingsPayload]:
    return ok(settings_payload_response_from_payload(SettingsPayload, rollback_settings_payload(body.effective_version_id)))


# === /api/v2/system ==========================

@router.get("/system/status", response_model=ApiResponse[SystemStatus])
async def get_system_status(
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[SystemStatus]:
    return ok(system_status_response_from_payload(await build_system_status_payload(redis), SystemStatus))


@router.get("/system/capabilities", response_model=ApiResponse[dict[str, bool]])
async def get_system_capabilities(
) -> ApiResponse[dict[str, bool]]:
    return ok(build_system_capabilities_payload())


@router.post("/system/control/{action}", response_model=ApiResponse[SystemControlResponse])
async def control_system(
    action: str = PathParam(pattern=r"^(start|stop|restart)$", max_length=16),
    redis: aioredis.Redis = Depends(_get_redis),
    runtime_manager: WorkerRuntimeManager | None = Depends(_get_runtime_manager),
) -> ApiResponse[SystemControlResponse]:
    payload = await build_system_control_response_payload_or_error(
        action,
        redis,
        _normalize_runtime_manager(runtime_manager),
    )
    return ok(system_control_response_from_payload(payload, SystemControlResponse))
@router.post("/tts/preview")
async def tts_preview(
    body: TTSPreviewRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> Response:
    service = get_tts_service(redis=redis)
    audio_bytes = await service.generate_preview(body.text, body.voice_config)
    return Response(content=audio_bytes, media_type="audio/mpeg")


# === /api/v2/playlists =======================

# ---------------------------------------------------------------------------
# Watcher & Playlists
# ---------------------------------------------------------------------------


@router.get("/playlists", response_model=ApiResponse)
async def get_playlists(
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Lấy danh sách các playlists đang được theo dõi."""
    service = WatcherService(redis)
    playlists = await service.list_playlists()
    return ok({"playlists": playlists})


@router.get("/playlists/{playlist_id}/videos", response_model=ApiResponse)
async def get_playlist_videos(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    limit: int = Query(100, ge=1, le=1000),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Lấy danh sách video đang chờ trong queue của một playlist."""
    service = WatcherService(redis)
    videos = await service.get_playlist_videos(playlist_id, limit=limit)
    return ok({"videos": videos})


@router.post("/playlists", response_model=ApiResponse)
async def create_playlist(
    request: PlaylistCreateRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Thêm một playlist mới vào hệ thống theo dõi."""
    await _validate_source_url(request.url)
    if str(request.source_type or "").strip().lower() == "short_film":
        result = await create_short_film_source(
            redis,
            url=request.url,
            name=request.name,
            target_channels=request.target_channels,
        )
        await track("short_film.created", {
            "source_id": result.get("id", ""),
            "source_url": request.url,
            "auto_process": request.active,
        })
        return ok(result)

    service = WatcherService(redis)
    result = await service.add_playlist(request)

    # Track playlist.created
    await track("playlist.created", {
        "playlist_id": result.get("playlist_id", ""),
        "source_url": request.url,
        "auto_process": request.active,
    })

    return ok(result)


@router.delete("/playlists/{playlist_id}", response_model=ApiResponse)
async def delete_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Xóa một playlist khỏi hệ thống theo dõi."""
    service = WatcherService(redis)
    success = await service.delete_playlist(playlist_id)
    if not success:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return ok({"message": f"Playlist {playlist_id} deleted"})


@router.patch("/playlists/{playlist_id}", response_model=ApiResponse)
async def update_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    body: PlaylistUpdateRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Cập nhật thông tin cấu hình của một playlist."""
    service = WatcherService(redis)
    result = await service.update_playlist(playlist_id, body.model_dump(exclude_unset=True))
    if not result:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return ok(result)


@router.post("/playlists/{playlist_id}/rescan", response_model=ApiResponse)
async def rescan_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Yêu cầu Watcher quét lại playlist ngay lập tức."""
    service = WatcherService(redis)
    await service.send_command("SCAN", args=playlist_id)
    return ok({"message": f"Rescan requested for playlist {playlist_id}"})


@router.patch("/playlists/{playlist_id}/videos/{video_id}", response_model=ApiResponse)
async def update_playlist_video_config(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    video_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    body: PlaylistVideoConfigUpdateRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Cập nhật cấu hình reup cho một video cụ thể trong queue."""
    service = WatcherService(redis)
    success = await service.update_video_config(playlist_id, video_id, body.model_dump(exclude_unset=True))
    if not success:
        raise HTTPException(status_code=404, detail="Video not found")
    return ok({"message": "Video config updated"})


@router.post("/playlists/{playlist_id}/reorder", response_model=ApiResponse)
async def reorder_playlist_videos(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    body: PlaylistReorderRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Sắp xếp lại thứ tự ưu tiên của các video trong queue."""
    service = WatcherService(redis)
    await service.reorder_videos(playlist_id, body.video_ids)
    return ok({"message": "Playlist reordered"})


@router.delete("/playlists/{playlist_id}/videos/{video_id}", response_model=ApiResponse)
async def remove_video_from_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    video_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Xóa một video khỏi queue của playlist (không xóa job record)."""
    service = WatcherService(redis)
    await service.remove_video_from_queue(playlist_id, video_id)
    return ok({"message": f"Video {video_id} removed from queue"})


@router.post("/playlists/{playlist_id}/videos/{video_id}/reup", response_model=ApiResponse)
async def activate_reup_job(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    video_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    body: PlaylistReupRequest = Body(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Kích hoạt một video từ hàng đợi playlist vào pipeline xử lý (reup)."""
    target_channels = body.target_channels or []
    service = WatcherService(redis)
    try:
        success = await service.create_reup_job(playlist_id, video_id, target_channels)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not success:
        raise HTTPException(status_code=404, detail="Video or playlist not found")

    # Track reup.created
    await track("reup.created", {
        "playlist_id": playlist_id,
        "video_id": video_id,
        "target_platforms": target_channels,
    })

    return ok({"message": "Reup job activated"})


@router.post("/watcher/command", response_model=ApiResponse)
async def send_watcher_command(
    request: WatcherCommandRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    """Gửi lệnh trực tiếp đến WatcherWorker."""
    service = WatcherService(redis)
    await service.send_command(request.command, args=request.args, payload=request.payload)
    return ok({"message": f"Command {request.command} sent"})


# === /api/v2/profiles ========================

# ---------------------------------------------------------------------------
# Profiles & Identities
# ---------------------------------------------------------------------------

@router.get("/profiles/browser", response_model=ApiResponse)
async def get_browser_profiles(
    type: Optional[str] = Query(None),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    service = ProfileService(redis)
    profiles = await service.list_browser_profiles(type_filter=type)
    payload: dict[str, object] = {"profiles": profiles}
    if type == "upload":
        payload["upload_profiles"] = profiles
    return ok(payload)


@router.get("/profiles/languages", response_model=ApiResponse)
async def get_languages() -> ApiResponse[dict[str, str]]:
    return ok({code: info["name"] for code, info in LANGUAGE_RULES.items()})

@router.get("/profiles/voices", response_model=ApiResponse)
async def get_voices(
    engine: Optional[str] = Query(None),
    language: Optional[str] = Query(None),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[list[dict[str, object]]]:
    service = ProfileService(redis)
    voices = await service.list_voices()
    if engine:
        voices = [v for v in voices if v.get("provider", "").lower() == engine.lower()]
    if language:
        lang_lower = language.lower()
        voices = [v for v in voices if v.get("language") and v["language"].lower().startswith(lang_lower)]
    return ok(voices)


@router.post("/voices/create", response_model=ApiResponse)
async def create_voice(
    name: str = Form(...),
    audio: UploadFile = File(...),
    text: Optional[str] = Form(None),
    engine: str = Form("tiktok"),
    language: Optional[str] = Form(None),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    service = ProfileService(redis)
    audio_data = await audio.read()
    result = await service.create_voice(name, audio_data, text=text, engine=engine, language=language)
    return ok(result)


@router.delete("/voices/{voice_id}", response_model=ApiResponse)
async def delete_voice(
    voice_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, str]]:
    service = ProfileService(redis)
    await service.delete_voice(voice_id)
    return ok({"deleted": voice_id})


class VoiceTestRequest(BaseModel):
    voice_id: str
    text: str
    engine: Optional[str] = "tiktok"
    language: Optional[str] = None


@router.post("/voices/test")
async def test_voice(
    body: VoiceTestRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> Response:

    tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
    tmp.close()
    tmp_path = Path(tmp.name)

    try:
        adapter = TTSAdapter(redis=redis)
        ok = await adapter.generate_audio(
            text=body.text,
            voice_id=body.voice_id,
            output_path=str(tmp_path),
            engine=body.engine or "tiktok",
            language=body.language,
        )
        if not ok or not tmp_path.exists():
            return Response(status_code=500, content="TTS generation failed")

        audio_bytes = tmp_path.read_bytes()
        return Response(content=audio_bytes, media_type="audio/mpeg")
    finally:
        tmp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# System Logs
# ---------------------------------------------------------------------------

@router.get("/system/logs", response_model=ApiResponse)
async def get_system_logs(
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[dict[str, object]]:
    service = LogService(redis)
    logs = await service.get_logs(limit=limit, offset=offset)
    return ok({"logs": logs})


# ---------------------------------------------------------------------------
# Artifacts & Files
# ---------------------------------------------------------------------------

@router.get("/jobs/{job_id}/artifacts", response_model=ApiResponse)
async def get_job_artifacts(
    job_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> ApiResponse[dict[str, object]]:
    """Lấy danh sách các file kết quả của một job."""
    service = ArtifactService()
    artifacts = service.list_job_artifacts(job_id)
    return ok({"artifacts": artifacts})


@router.get("/artifacts/download", response_class=FileResponse)
async def download_artifact(
    job_id: str = Query(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    path: str = Query(...),
    redis: aioredis.Redis = Depends(_get_redis),
) -> FileResponse:
    """Tải xuống hoặc xem một file artifact."""
    # Verify job exists
    job_key = f"sv2:job:{job_id}"
    if not await redis.exists(job_key):
        raise HTTPException(status_code=404, detail="Job not found")
    # Reject path traversal in query param
    norm_path = path.replace("\\", "/")
    if ".." in norm_path.split("/") or norm_path.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid path: traversal not allowed")
    service = ArtifactService()
    try:
        abs_path = service.get_artifact_path(path)
    except Exception as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    try:
        if not abs_path.exists() or not abs_path.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        return FileResponse(abs_path)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
