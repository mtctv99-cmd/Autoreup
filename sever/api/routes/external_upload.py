from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse

from sever.api.services.upload_queue import (
    find_upload_queue_entry,
    move_upload_queue_entry,
    delete_upload_queue_entry,
    read_upload_queue_entries,
)
from sever.data.db import BrowserProfilesDB
from sever.services.browser_profile_sessions import (
    _is_cookie_db_valid,
    tiktok_browser_profile_has_session,
)
from sever.services.publish_service import PublishService
from sever.workers.publish_bridge import get_upload_target

logger = logging.getLogger(__name__)

upload_router = APIRouter()

EXTERNAL_STAGING_DIR = Path("data/external_staging")


def _is_channel_session_ready(target: dict[str, Any]) -> bool:
    """Check if the given upload target currently has an active, valid login session."""
    platform = str(target.get("platform") or "").lower()
    profile_path = target.get("profile_path")
    if not profile_path:
        pid = target.get("browser_profile_id") or target.get("id")
        profile_path = f"data/browser_profiles/{pid}" if pid else ""

    pdir = Path(profile_path)
    if not pdir.exists():
        return False

    if platform == "tiktok":
        return tiktok_browser_profile_has_session(str(pdir))
    elif platform == "youtube":
        cookie_db = pdir / "Default" / "Cookies"
        backup_db = pdir / "Default" / "Cookies.last_valid.bak"
        return _is_cookie_db_valid(cookie_db, "youtube") or _is_cookie_db_valid(backup_db, "youtube")
    elif platform == "facebook":
        parent_id = target.get("parent_profile_id")
        if parent_id:
            parent_dir = Path(f"data/browser_profiles/{parent_id}")
            cookie_db = parent_dir / "Default" / "Cookies"
            backup_db = parent_dir / "Default" / "Cookies.last_valid.bak"
            return _is_cookie_db_valid(cookie_db, "facebook") or _is_cookie_db_valid(backup_db, "facebook")
        cookie_db = pdir / "Default" / "Cookies"
        return _is_cookie_db_valid(cookie_db, "facebook")
    return True


@upload_router.get("/channels", summary="Get all upload-ready channels")
async def list_external_channels(request: Request = None) -> dict[str, Any]:
    """Return a clean list of channels available for external upload dispatch."""
    raw_profiles = BrowserProfilesDB.list(type_filter="upload")
    channels = []

    for p in raw_profiles:
        cid = p["id"]
        target = await get_upload_target(cid)
        if not target or not target.get("platform"):
            continue

        platform = str(target.get("platform") or "").lower()
        upload_window = target.get("upload_window") or {}
        checker = getattr(request.app.state, "upload_readiness", None) if request else None
        session_ok = checker(target, cid) if checker else _is_channel_session_ready(target)

        channels.append({
            "id": cid,
            "name": target.get("channel_name") or p.get("name") or cid,
            "platform": platform,
            "session_ready": session_ok,
            "language": target.get("language") or "vi",
            "max_per_day": upload_window.get("max_per_day", 2),
            "schedule_times": upload_window.get("times", []),
            "timezone": upload_window.get("timezone", "Asia/Ho_Chi_Minh"),
            "tags": target.get("tags", []),
            "notes": target.get("notes", ""),
        })

    return {
        "ok": True,
        "count": len(channels),
        "channels": channels,
    }


@upload_router.post("/upload", summary="Dispatch a video to the upload queue")
async def create_external_upload(
    channel_id: str = Form(..., description="Target channel ID from /channels"),
    title: str = Form(..., description="Video title"),
    description: Optional[str] = Form("", description="Video description (YouTube)"),
    caption: Optional[str] = Form("", description="Video caption/hashtag string (TikTok/FB)"),
    tags: Optional[str] = Form("", description="Comma-separated or JSON array of tags"),
    publish_mode: str = Form("schedule", description="'schedule' or 'immediately'"),
    scheduled_time: Optional[str] = Form(None, description="ISO 8601 schedule timestamp (optional)"),
    series_key: Optional[str] = Form("", description="Series identifier (e.g. series-drama-01)"),
    episode_number: Optional[int] = Form(None, description="Episode index (e.g. 1, 2, 3)"),
    video_file: Optional[UploadFile] = File(None, description="Uploaded video binary file"),
    video_path: Optional[str] = Form(None, description="Local server file path (if already on server)"),
    thumbnail_file: Optional[UploadFile] = File(None, description="Uploaded thumbnail image"),
    thumbnail_path: Optional[str] = Form(None, description="Local server thumbnail path"),
    request: Request = None,
) -> dict[str, Any]:
    """Submit a video for publishing to YouTube, TikTok, or Facebook."""
    # 1. Validate target channel
    target = await get_upload_target(channel_id)
    if not target or not target.get("platform"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Upload channel '{channel_id}' not found or has no valid platform target",
        )

    checker = getattr(request.app.state, "upload_readiness", None) if request else None
    if checker and (channel_id in {".", ".."} or Path(channel_id).name != channel_id):
        raise HTTPException(status_code=400, detail="Invalid channel ID")
    if checker and not checker(target, channel_id):
        raise HTTPException(status_code=409, detail="needs_auth")

    # 2. Resolve video source
    task_id = f"ext_{uuid.uuid4().hex[:12]}"
    staging = getattr(request.app.state, "upload_staging", EXTERNAL_STAGING_DIR) if request else EXTERNAL_STAGING_DIR
    task_dir = staging / task_id
    if checker:
        request.state.upload_tmp = task_dir
    task_dir.mkdir(parents=True, exist_ok=True)

    resolved_video_path: str = ""
    resolved_thumbnail_path: str = ""

    if video_file and video_file.filename:
        # Save streamed video file in 1MB chunks
        suffix = Path(video_file.filename).suffix or ".mp4"
        dest_video = task_dir / f"video{suffix}"
        with dest_video.open("wb") as buffer:
            while chunk := await video_file.read(1024 * 1024):
                buffer.write(chunk)
        resolved_video_path = str(dest_video.resolve())
    elif video_path and Path(video_path).exists():
        resolved_video_path = str(Path(video_path).resolve())
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either video_file upload or an existing server video_path must be provided",
        )

    # 3. Resolve thumbnail
    if thumbnail_file and thumbnail_file.filename:
        t_suffix = Path(thumbnail_file.filename).suffix or ".jpg"
        dest_thumb = task_dir / f"thumbnail{t_suffix}"
        with dest_thumb.open("wb") as buffer:
            while chunk := await thumbnail_file.read(512 * 1024):
                buffer.write(chunk)
        resolved_thumbnail_path = str(dest_thumb.resolve())
    elif thumbnail_path and Path(thumbnail_path).exists():
        resolved_thumbnail_path = str(Path(thumbnail_path).resolve())

    # 4. Parse tags
    parsed_tags: list[str] = []
    if tags:
        try:
            val = json.loads(tags)
            if isinstance(val, list):
                parsed_tags = [str(t).strip() for t in val if str(t).strip()]
        except Exception:
            parsed_tags = [t.strip() for t in tags.split(",") if t.strip()]

    # 5. Build publish manifest via PublishService
    platform = str(target.get("platform") or "").lower()
    upload_immediately = (publish_mode.lower() == "immediately")

    queue = getattr(request.app.state, "upload_queue", None) if request else None
    ps = PublishService(upload_queue_base=str(queue)) if queue else PublishService()
    try:
        manifest_dir = ps.write_manifest(
            job_id=task_id,
            video_path=resolved_video_path,
            channel_id=channel_id,
            channel_name=target.get("channel_name") or channel_id,
            platform=platform,
            profile_path=target.get("profile_path") or f"data/browser_profiles/{channel_id}",
            title=title.strip(),
            description=(description or "").strip(),
            tags=parsed_tags or target.get("tags", []),
            privacy=target.get("privacy", "public"),
            scheduled_time=scheduled_time if (scheduled_time and not upload_immediately) else None,
            upload_window=target.get("upload_window"),
            upload_immediately=upload_immediately,
            series_key=series_key or "",
            episode_number=episode_number,
            thumbnail_path=resolved_thumbnail_path or "",
            caption=(caption or title).strip(),
            hashtags=parsed_tags,
            tiktok_mode=target.get("tiktok_mode", ""),
            facebook_mode=target.get("facebook_mode", "placeholder"),
            page_target=target.get("page_target", ""),
            parent_profile_id=target.get("parent_profile_id", ""),
            browser_profile_id=target.get("browser_profile_id") or channel_id,
            facebook_role=target.get("facebook_role", ""),
            page_id=target.get("page_id", ""),
            page_name=target.get("page_name", ""),
            page_url=target.get("page_url", ""),
            language=target.get("language") or "vi",
            channel_ucid=(target.get("channel_ucid") or "") if checker else "",
        )
    except Exception as exc:
        logger.exception("Failed to enqueue external upload: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to enqueue upload into pipeline: {exc}",
        )

    # Read the created manifest to return scheduled time
    created_manifest = {}
    try:
        manifest_file = Path(manifest_dir) / "manifest.json"
        if manifest_file.exists():
            created_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except Exception:
        pass

    actual_scheduled = created_manifest.get("scheduled_time") or scheduled_time

    return {
        "ok": True,
        "task_id": task_id,
        "status": "pending",
        "channel_id": channel_id,
        "channel_name": target.get("channel_name") or channel_id,
        "platform": platform,
        "title": title,
        "publish_mode": "immediately" if upload_immediately else "schedule",
        "scheduled_time": actual_scheduled,
        "message": "Video accepted and placed into the upload queue successfully.",
    }


@upload_router.get("/upload/{task_id}", summary="Get status of an upload task")
async def get_external_upload_status(task_id: str, request: Request = None) -> dict[str, Any]:
    """Query the current progress/result of an uploaded video task."""
    queue = getattr(request.app.state, "upload_queue", None) if request else None
    entries = read_upload_queue_entries(base_dir=queue) if queue else read_upload_queue_entries()
    matched = None
    for e in entries:
        if e.get("job_id") == task_id or e.get("id") == task_id or (not queue and (e.get("job_id") or "").startswith(task_id)):
            matched = e
            break

    if not matched:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Upload task '{task_id}' not found in the upload queue",
        )

    readiness = {}
    if queue:
        cid = str(matched.get("channel_id") or "")
        target = await get_upload_target(cid)
        readiness["session_ready"] = bool(target and request.app.state.upload_readiness(target, cid))
    q_status = matched.get("queue_status") or matched.get("status") or "pending"

    return {
        "ok": True,
        "task_id": task_id,
        **readiness,
        "status": q_status,
        "platform": matched.get("platform"),
        "channel_id": matched.get("channel_id"),
        "channel_name": matched.get("channel_name"),
        "title": matched.get("title"),
        "scheduled_time": matched.get("scheduled_time"),
        "created_at": matched.get("created_at"),
        "uploaded_video_url": matched.get("uploaded_video_url") or matched.get("url"),
        "last_error": matched.get("last_error") or matched.get("error"),
        "retry_count": matched.get("retry_count", 0),
    }


router = APIRouter(prefix="/api/v2/external", tags=["External Upload Gateway"])
router.include_router(upload_router)


@router.post("/upload/{task_id}/retry", summary="Retry a failed upload task")
async def retry_external_upload(task_id: str) -> dict[str, Any]:
    """Move a failed task back to pending."""
    entries = read_upload_queue_entries()
    matched = None
    for e in entries:
        if e.get("job_id") == task_id or e.get("id") == task_id or (e.get("job_id") or "").startswith(task_id):
            matched = e
            break

    if not matched:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Task '{task_id}' not found")

    cid = matched.get("channel_id")
    job = matched.get("job_id") or task_id
    res = move_upload_queue_entry(str(cid), str(job), "pending")
    return {"ok": True, "task_id": task_id, "status": "pending", "result": res}


@router.delete("/upload/{task_id}", summary="Cancel or remove an upload task")
async def cancel_external_upload(task_id: str) -> dict[str, Any]:
    """Cancel and delete an upload task from the queue."""
    entries = read_upload_queue_entries()
    matched = None
    for e in entries:
        if e.get("job_id") == task_id or e.get("id") == task_id or (e.get("job_id") or "").startswith(task_id):
            matched = e
            break

    if not matched:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Task '{task_id}' not found")

    cid = matched.get("channel_id")
    job = matched.get("job_id") or task_id
    res = delete_upload_queue_entry(str(cid), str(job))
    return {"ok": True, "task_id": task_id, "status": "deleted", "result": res}
