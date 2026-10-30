from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

QUEUE_STATUSES = ("pending", "uploading", "done", "failed", "cancelled")

def _load_profile_names() -> dict[str, str]:
    try:
        from sever.data.db import BrowserProfilesDB
        profiles = BrowserProfilesDB.list() or []
        return {
            str(p.get("id", "")): str(p.get("name", "") or p.get("id", ""))
            for p in profiles
        }
    except Exception:
        logger.debug("upload_queue: failed to load profile names")
        return {}

def _resolve_channel_name(manifest: dict[str, Any]) -> str:
    """Resolve a human-readable channel name from the manifest.

    Priority:
    1. Manifest's own ``channel_name`` (user-supplied)
    2. Browser profile name looked up by ``browser_profile_id``
    3. Browser profile name looked up by ``channel_id`` as profile id
    4. ``channel_id`` as-is
    """
    raw = str(manifest.get("channel_name") or "").strip()
    if raw and raw != str(manifest.get("channel_id", "")):
        return raw

    profile_id = str(manifest.get("browser_profile_id") or "").strip()
    if not profile_id:
        profile_id = str(manifest.get("channel_id") or "").strip()

    names = _load_profile_names()
    if profile_id in names:
        return names[profile_id]

    # Fallback: channel_id with first 8 chars
    return str(manifest.get("channel_id") or profile_id or "unknown")[:12]


def _manifest_dirs(base_dir: Path) -> list[tuple[str, Path]]:
    dirs: list[tuple[str, Path]] = []
    for channel_dir in sorted(base_dir.iterdir() if base_dir.exists() else []):
        if not channel_dir.is_dir():
            continue
        for status in QUEUE_STATUSES:
            status_dir = channel_dir / status
            if not status_dir.is_dir():
                continue
            for job_dir in sorted(status_dir.iterdir()):
                if (job_dir / "manifest.json").is_file():
                    dirs.append((status, job_dir))
    return dirs


def _read_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _uploaded_video_url(manifest: dict[str, Any]) -> str:
    result = manifest.get("upload_result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            result = {}
    if not isinstance(result, dict):
        return ""
    url = str(result.get("url") or "").strip()
    if not url:
        return ""
    platform = str(manifest.get("platform") or "").lower()
    if platform == "facebook" and "reels_composer" in url:
        return ""
    return url


def _channel_url(manifest: dict[str, Any]) -> str:
    platform = str(manifest.get("platform") or "").lower()
    if platform == "facebook":
        return str(manifest.get("page_url") or "").strip()
    if platform == "tiktok":
        return "https://www.tiktok.com/tiktokstudio/content"
    if platform == "youtube":
        return "https://studio.youtube.com/channel/UC/videos/upload"
    return ""


def read_upload_queue_entries(base_dir: str | Path = "data/upload_queue") -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for status, job_dir in _manifest_dirs(Path(base_dir)):
        manifest = _read_manifest(job_dir / "manifest.json")
        entries.append(
            {
                **manifest,
                "queue_status": status,
                "queue_dir": str(job_dir),
                "uploaded_video_url": _uploaded_video_url(manifest),
                "channel_url": str(manifest.get("channel_url") or _channel_url(manifest)),
                "channel_name": _resolve_channel_name(manifest),
            }
        )
    # Sort entries by most recent activity descending:
    # 1. uploaded_at (if already uploaded)
    # 2. uploading_started_at / failed_at (if upload attempted)
    # 3. scheduled_time (if scheduled)
    # 4. created_at (when entered queue)
    def _sort_key(e: dict[str, Any]) -> str:
        return str(
            e.get("uploaded_at")
            or e.get("uploading_started_at")
            or e.get("failed_at")
            or e.get("scheduled_time")
            or e.get("created_at")
            or ""
        )

    entries.sort(key=_sort_key, reverse=True)
    return entries


def read_upload_queue_stats(base_dir: str | Path = "data/upload_queue") -> dict[str, dict[str, int]]:
    totals = {status: 0 for status in QUEUE_STATUSES}
    for status, _ in _manifest_dirs(Path(base_dir)):
        totals[status] += 1
    return {"totals": totals}


def find_upload_queue_entry(channel_id: str, job_id: str, base_dir: str | Path = "data/upload_queue") -> dict[str, Any] | None:
    for entry in read_upload_queue_entries(base_dir):
        if entry.get("channel_id") == channel_id and entry.get("job_id") == job_id:
            return entry
    return None


def _rename_entry_no_replace(source: Path, target: Path) -> None:
    """Atomically move a queue directory without replacing a concurrent entry."""
    if sys.platform == "win32":
        os.rename(source, target)  # Windows rename refuses an existing target.
        return
    if sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "Atomic no-replace queue moves require Linux or Windows")
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOTSUP, "renameat2 is required for safe queue moves")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    # AT_FDCWD = -100; RENAME_NOREPLACE = 1. Fail closed on unsupported filesystems.
    if renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def move_upload_queue_entry(channel_id: str, job_id: str, target_status: str, base_dir: str | Path = "data/upload_queue") -> dict[str, Any]:
    if target_status not in QUEUE_STATUSES:
        raise ValueError(f"Unknown upload queue status: {target_status}")
    entry = find_upload_queue_entry(channel_id, job_id, base_dir)
    if entry is None:
        raise FileNotFoundError(f"Upload queue entry not found: {channel_id}/{job_id}")
    if entry.get("queue_status") == "uploading":
        raise ValueError(f"Cannot move active entry currently uploading: {channel_id}/{job_id}")
    if entry.get("queue_status") == target_status:
        return entry
    source_dir = Path(str(entry["queue_dir"]))
    target_dir = Path(base_dir) / channel_id / target_status / source_dir.name
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    _rename_entry_no_replace(source_dir, target_dir)
    if target_status == "pending":
        # Manual retry: drop the worker's profile-busy backoff so the
        # operator's click is not silently swallowed for up to an hour.
        manifest_path = target_dir / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if "next_attempt_at" in manifest or "profile_busy_count" in manifest:
                manifest.pop("next_attempt_at", None)
                manifest.pop("profile_busy_count", None)
                manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, json.JSONDecodeError):
            pass
    return {**entry, "queue_status": target_status, "queue_dir": str(target_dir)}


def delete_upload_queue_entry(channel_id: str, job_id: str, base_dir: str | Path = "data/upload_queue") -> dict[str, Any]:
    entry = find_upload_queue_entry(channel_id, job_id, base_dir)
    if entry is None:
        raise FileNotFoundError(f"Upload queue entry not found: {channel_id}/{job_id}")
    if entry.get("queue_status") == "uploading":
        raise ValueError(f"Cannot delete active entry currently uploading: {channel_id}/{job_id}")
    shutil.rmtree(Path(str(entry["queue_dir"])))
    return entry
