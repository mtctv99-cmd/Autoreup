from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional

from sever.api.services.upload_queue import _rename_entry_no_replace
from sever.services.upload_schedule import (
    _allowed_weekdays,
    _schedule_timezone,
    _slot_times,
    calculate_daily_quota,
    compact_channel_pending,
)

logger = logging.getLogger(__name__)

QUEUE_STATUSES = ("pending", "uploading", "done", "failed", "cancelled")


def find_manifest_dir(
    base_dir: str | Path,
    channel_id: str,
    job_id: str,
    artifact_kind: str = "",
) -> Path | None:
    """Return the existing manifest dir for this identity, in any queue status.

    Identity is (job_id, channel_id, artifact_kind), read from manifest.json —
    not from the folder name. A duplicate must be recognised even after the
    worker moved the entry to uploading/failed/done/cancelled.
    """
    channel_root = Path(base_dir) / channel_id
    for status in QUEUE_STATUSES:
        for manifest_path in sorted((channel_root / status).glob("*/manifest.json")):
            try:
                payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if str(payload.get("job_id") or "") != job_id:
                continue
            if str(payload.get("channel_id") or "") != str(channel_id):
                continue
            if str(payload.get("artifact_kind") or "") != artifact_kind:
                continue
            return manifest_path.parent
    return None


def write_manifest_file(job_dir: Path, manifest: dict[str, Any]) -> None:
    """Write manifest.json via temp+NOREPLACE rename; raise FileExistsError on race."""
    fd, temp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".json", dir=str(job_dir))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
        target = job_dir / "manifest.json"
        try:
            _rename_entry_no_replace(temp_path, target)
        except OSError as exc:
            # POSIX without renameat2: hard link is still create-only/atomic.
            if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
            os.link(temp_path, target)
            temp_path.unlink()
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _count_audio_streams(video_path: Path | str) -> int:
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=index",
            "-of", "csv=p=0",
            str(video_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        lines = [line.strip() for line in res.stdout.strip().splitlines() if line.strip()]
        return len(lines)
    except Exception:
        return 1


def _copy_or_remux_video_for_platform(src: Path | str, dst: Path | str, platform: str) -> None:
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.exists():
        shutil.copy2(src_path, dst_path)
        return
    audio_count = _count_audio_streams(src_path)
    if audio_count >= 2:
        # Stream 0: Video
        # Stream 1 (a:0): Mixed audio (-20dB original + TTS) -> TikTok, Facebook
        # Stream 2 (a:1): Clean TTS (original muted 100%) -> YouTube
        audio_idx = 1 if platform.lower() == "youtube" else 0
        cmd = [
            "ffmpeg", "-y",
            "-i", str(src_path),
            "-map", "0:v:0",
            "-map", f"0:a:{audio_idx}",
            "-c", "copy",
            str(dst_path),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=120)
            if res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 0:
                return
        except Exception:
            pass
    shutil.copy2(src_path, dst_path)


class PublishService:
    """Service for publishing rendered videos to the drop folder system."""

    def __init__(self, upload_queue_base: str = "data/upload_queue"):
        self.base_dir = Path(upload_queue_base)

    def write_manifest(
        self,
        job_id: str,
        video_path: str,
        channel_id: str,
        platform: str,
        title: str,
        description: str = "",
        tags: List[str] = None,
        scheduled_time: Optional[str] = None,
        artifact_kind: str = "",
        source_url: str = "",
        thumbnail_path: str = "",
        cleanup_paths: list[str] | None = None,
        privacy: str = "public",
        caption: str = "",
        hashtags: List[str] = None,
        profile_path: str = "",
        channel_name: str = "",
        tiktok_mode: str = "",
        facebook_mode: str = "placeholder",
        page_target: str = "",
        parent_profile_id: str = "",
        browser_profile_id: str = "",
        facebook_role: str = "",
        page_id: str = "",
        page_name: str = "",
        page_url: str = "",
        upload_window: dict | None = None,
        upload_immediately: bool = False,
        series_key: str = "",
        episode_number: int | None = None,
        now: datetime | None = None,
        language: str = "",
        channel_ucid: str = "",
    ) -> str:
        """Create a manifest and video in the pending folder for a specific channel."""
        upload_window = upload_window or {}
        if scheduled_time is None and not upload_immediately:
            scheduled_time = self._next_scheduled_time(
                channel_id,
                upload_window,
                now or datetime.now(tz=timezone.utc),
                series_key=series_key,
                episode_number=episode_number,
                platform=platform,
                title=title,
            )

        target_name = f"{job_id}_{artifact_kind}" if artifact_kind else job_id
        existing = find_manifest_dir(self.base_dir, channel_id, job_id, artifact_kind)
        if existing is not None:
            logger.info(
                "publish_service: manifest for job %s channel %s kind=%r already exists in %s, skipping duplicate",
                job_id, channel_id, artifact_kind, existing,
            )
            return str(existing)

        channel_dir = self.base_dir / channel_id / "pending"
        job_dir = channel_dir / target_name
        job_dir.mkdir(parents=True, exist_ok=True)

        try:
            video_ext = Path(video_path).suffix or ".mp4"
            dest_video_path = job_dir / f"video{video_ext}"
            _copy_or_remux_video_for_platform(video_path, dest_video_path, platform=platform)
            manifest_thumbnail_path = thumbnail_path
            manifest_cleanup_paths = list(cleanup_paths or [])
            if thumbnail_path and Path(thumbnail_path).exists():
                thumbnail_ext = Path(thumbnail_path).suffix or ".jpg"
                dest_thumbnail_path = job_dir / f"thumbnail{thumbnail_ext}"
                shutil.copy2(thumbnail_path, dest_thumbnail_path)
                manifest_thumbnail_path = str(dest_thumbnail_path.absolute())
                manifest_cleanup_paths.append(str(dest_thumbnail_path.absolute()))

            manifest = {
                "job_id": job_id,
                "video_path": str(dest_video_path.absolute()),
                "source_video_path": str(Path(video_path).resolve()),
                "channel_id": channel_id,
                "channel_name": channel_name,
                "platform": platform,
                "profile_path": profile_path,
                "title": title,
                "description": description,
                "tags": tags or [],
                "privacy": privacy,
                "scheduled_time": scheduled_time,
                "cloud_schedule": True if str(platform).lower() in ("youtube", "facebook", "tiktok") else False,
                "upload_window": upload_window,
                "upload_immediately": upload_immediately,
                "series_key": series_key,
                "episode_number": episode_number,
                "created_at": datetime.now(tz=timezone.utc).isoformat(),
                "source_url": source_url,
                "thumbnail_path": manifest_thumbnail_path,
                "cleanup_paths": manifest_cleanup_paths,
                "caption": caption,
                "hashtags": hashtags or [],
                "tiktok_mode": tiktok_mode,
                "facebook_mode": facebook_mode,
                "page_target": page_target,
                "parent_profile_id": parent_profile_id,
                "browser_profile_id": browser_profile_id,
                **({"channel_ucid": channel_ucid} if channel_ucid else {}),
                "facebook_role": facebook_role,
                "page_id": page_id,
                "page_name": page_name,
                "page_url": page_url,
                "status": "pending",
                "artifact_kind": artifact_kind,
                "language": language or "vi",
            }

            try:
                write_manifest_file(job_dir, manifest)
            except FileExistsError:
                # A concurrent writer won the same (job_id, channel_id, kind).
                existing = find_manifest_dir(self.base_dir, channel_id, job_id, artifact_kind)
                if existing is None:
                    raise
                if existing != job_dir:
                    shutil.rmtree(job_dir, ignore_errors=True)
                logger.info(
                    "publish_service: lost race for job %s channel %s kind=%r, reusing %s",
                    job_id, channel_id, artifact_kind, existing,
                )
                return str(existing)
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise

        logger.info("publish_service: wrote manifest for job %s to channel %s", job_id, channel_id)
        try:
            compact_channel_pending(self.base_dir, channel_id, now_utc=now)
        except Exception as exc:
            logger.debug("publish_service: auto-compact failed for channel %s: %s", channel_id, exc)
        return str(job_dir)

    def _next_scheduled_time(
        self,
        channel_id: str,
        upload_window: dict,
        now: datetime,
        series_key: str = "",
        episode_number: int | None = None,
        platform: str = "",
        title: str = "",
    ) -> str | None:
        slot_times = _slot_times(upload_window)
        if not slot_times:
            return None
        max_per_day = calculate_daily_quota(upload_window, platform=platform)
        tz = _schedule_timezone(upload_window)
        local_now = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=timezone.utc).astimezone(tz)

        # If this is part of an ordered series, find the latest scheduled slot of earlier episodes
        min_candidate_time = local_now
        if (episode_number is None or episode_number == 0) and series_key:
            from sever.services.upload_schedule import extract_episode_from_title
            episode_number = extract_episode_from_title(title)
        if series_key and episode_number is not None and episode_number > 1:
            earlier_slot = self._latest_earlier_episode_slot(channel_id, series_key, episode_number, tz)
            if earlier_slot and earlier_slot >= min_candidate_time:
                min_candidate_time = earlier_slot

        scheduled_slots = self._scheduled_slots(channel_id, tz, not_before=min_candidate_time)
        scheduled_counts: dict[str, int] = {}
        for scheduled_at in scheduled_slots:
            day = scheduled_at.date().isoformat()
            scheduled_counts[day] = scheduled_counts.get(day, 0) + 1
        allowed = _allowed_weekdays(upload_window)
        for day_offset in range(30):
            day = local_now.date() + timedelta(days=day_offset)
            if day.weekday() not in allowed:
                continue
            if scheduled_counts.get(day.isoformat(), 0) >= max_per_day:
                continue
            for slot in slot_times:
                candidate = datetime.combine(day, slot, tzinfo=tz)
                if candidate <= min_candidate_time or candidate in scheduled_slots:
                    continue
                if scheduled_counts.get(day.isoformat(), 0) >= max_per_day:
                    break
                chosen = candidate.isoformat()
                if series_key and episode_number is not None:
                    chosen = self._realign_series_slots(channel_id, series_key, chosen, episode_number)
                return chosen
        return None

    def _realign_series_slots(
        self,
        channel_id: str,
        series_key: str,
        assigned_slot_iso: str,
        episode_number: int,
    ) -> str:
        """Ensure all pending episodes of this series on this channel have
        scheduled_time strictly sorted by episode_number.

        If an earlier episode arrives after a later episode was already scheduled,
        the earlier slot is reassigned to the earlier episode, shifting the later
        episode to the later slot.
        """
        if not series_key or episode_number is None:
            return assigned_slot_iso

        pending_items = []
        for manifest_path in self.base_dir.glob(f"{channel_id}/pending/*/manifest.json"):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if str(manifest.get("series_key") or "") != series_key:
                continue
            try:
                ep = int(manifest.get("episode_number")) if manifest.get("episode_number") is not None else None
            except (ValueError, TypeError):
                ep = None
            if ep is None or ep == 0:
                from sever.services.upload_schedule import extract_episode_from_title
                ep = extract_episode_from_title(manifest.get("title") or "")
            if ep is None:
                continue
            sched = manifest.get("scheduled_time")
            if sched:
                pending_items.append((ep, sched, manifest_path, manifest))

        if not pending_items:
            return assigned_slot_iso

        all_items = [(episode_number, assigned_slot_iso, None, None)]
        all_items.extend(pending_items)

        def _slot_instant(item: tuple) -> datetime:
            instant = _parse_slot_instant(item[1])
            # Unparseable slots sort last — never silently misorder episodes.
            return instant if instant is not None else datetime.max.replace(tzinfo=timezone.utc)

        sorted_by_ep = sorted(all_items, key=lambda x: x[0])
        # NB: sort by parsed instant, NOT by ISO string — string order breaks
        # when offsets mix ("17:00+00:00" < "23:00+07:00" as strings, but the
        # latter instant is earlier).
        sorted_by_sched = sorted(all_items, key=_slot_instant)

        if [x[0] for x in sorted_by_ep] == [x[0] for x in sorted_by_sched]:
            return assigned_slot_iso

        slots = [x[1] for x in sorted_by_sched]
        assigned_result = assigned_slot_iso

        for i, (ep_num, old_sched, path, manifest) in enumerate(sorted_by_ep):
            new_sched = slots[i]
            if path is None:
                assigned_result = new_sched
            else:
                if old_sched != new_sched and manifest is not None:
                    manifest["scheduled_time"] = new_sched
                    try:
                        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                        logger.info(
                            "publish_service: realigned series schedule chan=%s series=%s ep=%s: %s -> %s",
                            channel_id, series_key, ep_num, old_sched, new_sched
                        )
                    except OSError:
                        pass

        return assigned_result

    def _latest_earlier_episode_slot(
        self,
        channel_id: str,
        series_key: str,
        episode_number: int,
        tz: timezone,
    ) -> datetime | None:
        latest: datetime | None = None
        for status in ("pending", "uploading", "done"):
            for manifest_path in self.base_dir.glob(f"{channel_id}/{status}/*/manifest.json"):
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if str(manifest.get("series_key") or "") != series_key:
                    continue
                ep = manifest.get("episode_number")
                try:
                    ep_num = int(ep) if ep is not None else None
                except (ValueError, TypeError):
                    ep_num = None
                if ep_num is None or ep_num == 0:
                    from sever.services.upload_schedule import extract_episode_from_title
                    ep_num = extract_episode_from_title(manifest.get("title") or "")
                if ep_num is None or ep_num >= episode_number:
                    continue
                timestamp = (
                    manifest.get("scheduled_time")
                    or manifest.get("uploaded_at")
                    or manifest.get("uploading_started_at")
                )
                if not timestamp:
                    continue
                try:
                    dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                local_dt = dt.astimezone(tz)
                if latest is None or local_dt > latest:
                    latest = local_dt
        return latest

    def _scheduled_slots(
        self,
        channel_id: str,
        tz: timezone,
        not_before: datetime | None = None,
    ) -> set[datetime]:
        slots: set[datetime] = set()
        # failed/ counts too: a failed entry keeps its slot, and a new video
        # must not be stacked onto it (the failed entry will retry into a
        # nearby slot). Manually-parked entries (retry_exhausted) are shelved
        # for good — their stale slots stay available.
        # Slots older than the search start are pruned: candidates are always
        # > not_before, so history can never match and would only bloat the
        # set over time. not_before defaults to wall-clock now.
        if not_before is None:
            not_before = datetime.now(tz=tz)
        elif not_before.tzinfo is None:
            not_before = not_before.replace(tzinfo=timezone.utc)
        cutoff = not_before.astimezone(tz).date()
        for status in ("pending", "uploading", "done", "failed"):
            for manifest_path in self.base_dir.glob(f"{channel_id}/{status}/*/manifest.json"):
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if status == "failed" and str(manifest.get("retry_exhausted") or "").lower() == "true":
                    continue
                scheduled_time = (
                    manifest.get("scheduled_time")
                    or manifest.get("uploaded_at")
                    or manifest.get("uploading_started_at")
                )
                if not scheduled_time:
                    continue
                try:
                    scheduled_at = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if scheduled_at.tzinfo is None:
                    scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
                if scheduled_at.astimezone(tz).date() < cutoff:
                    continue
                slots.add(scheduled_at.astimezone(tz))
        return slots


def _parse_slot_instant(value: object) -> datetime | None:
    """Parse an ISO slot string to a UTC instant; None when unparseable."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
