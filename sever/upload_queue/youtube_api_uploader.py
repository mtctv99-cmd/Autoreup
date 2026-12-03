"""YouTube uploads through the Data API.

Replaces the Chrome/Studio automation for the ``youtube`` platform: the queue
calls this uploader and never opens a browser for YouTube.
"""
from __future__ import annotations

import logging
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sever.config.static import get_data_dir
from sever.upload_queue import youtube_resumable
from sever.upload_queue.oauth_tokens import (
    OAuthConfigError,
    client_credentials,
    load_token,
)

logger = logging.getLogger(__name__)

# YouTube refuses publishAt slots that are already (nearly) due; a slot inside
# this window is bounced back so the worker can shift it to the next free one.
MIN_SCHEDULE_LEAD = timedelta(minutes=15)


def _classify_api_failure(error: str, explicit_code: str | None = None) -> str:
    """Classify failures without treating generic permission errors as account bans."""
    if explicit_code in {
        "YOUTUBE_TARGET_BLOCKED", "YOUTUBE_QUOTA_HOLD", "YOUTUBE_VERIFY_UNKNOWN",
    }:
        return explicit_code
    lowered = (error or "").lower()
    if any(marker in lowered for marker in (
        "quotaexceeded",
        "uploadlimitexceeded",
        "ratelimitexceeded",
        "userratelimitexceeded",
        "resource_exhausted",
        "quota exceeded",
        "youtube quota hold",
    )):
        return "YOUTUBE_QUOTA_HOLD"
    if any(marker in lowered for marker in (
        "reason=channelsuspended",
        "reason=channelterminated",
        "reason=channelclosed",
        "reason=channeldisabled",
        "reason=accountsuspended",
        "reason=accountterminated",
        "reason=accountclosed",
        "reason=accountdisabled",
        "account suspended",
        "account terminated",
        "channel suspended",
        "channel terminated",
        "channel closed",
        "channel disabled",
    )):
        return "YOUTUBE_TARGET_BLOCKED"
    if "could not verify uploaded video and channel" in lowered:
        return "YOUTUBE_VERIFY_UNKNOWN"
    return "YOUTUBE_API_FAILED"


def _state_root() -> Path:
    raw = os.environ.get("SEVER_YT_UPLOAD_STATE_DIR", "").strip()
    return Path(raw) if raw else get_data_dir() / "yt_upload_state"


def _prepare_state_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Windows cannot express owner-only modes; the resumable uploader already
    # fails closed there, so only POSIX enforces the permission check.
    if os.name == "posix":
        mode = stat.S_IMODE(root.stat().st_mode)
        if mode & 0o077:
            raise RuntimeError(f"YouTube upload state dir must be owner-only: {root} ({oct(mode)})")
    return root


def _parse_schedule(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"unparsable scheduled_time {text!r}") from exc
    return parsed if parsed.tzinfo else parsed.astimezone()


class YouTubeApiUploader:
    """Uploader with the same ``upload(video_path, metadata)`` contract as the queue."""

    platform = "youtube"

    def __init__(
        self,
        profile_path: str = "",
        log: logging.Logger | None = None,
        job_id: str | None = None,
        **_ignored: Any,
    ) -> None:
        self.profile_path = str(profile_path or "")
        self.logger = log or logger
        self.job_id = str(job_id or "")

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        profile_id = (
            str(metadata.get("browser_profile_id") or "").strip()
            or str(metadata.get("channel_id") or "").strip()
            or Path(self.profile_path).name
        )
        title = str(metadata.get("title") or "").strip()
        if not title:
            return self._fail("YouTube upload requires a title", "YOUTUBE_TITLE_MISSING")
        try:
            expected_channel = str(metadata.get("channel_ucid") or "").strip()
            token = load_token(profile_id, expected_channel)
            if token is None:
                return self._fail(
                    f"youtube_oauth_missing: profile {profile_id} is not connected to the YouTube API",
                    "YOUTUBE_OAUTH_MISSING",
                )
            if expected_channel and expected_channel != token.channel_id:
                return self._fail(
                    f"YouTube API token belongs to channel {token.channel_id}, "
                    f"profile expects {expected_channel}; reconnect the channel",
                    "YOUTUBE_CHANNEL_MISMATCH",
                )
            try:
                publish_at, privacy_status = self._schedule(metadata, now)
            except ValueError as exc:
                return self._fail(str(exc), "YOUTUBE_SCHEDULE_INVALID")
            client_id, client_secret = client_credentials()
            state_dir = _prepare_state_dir(_state_root())
            # One job fans out to every channel, and the video file name is the
            # same for all of them, so the profile id must be part of the state
            # name or two channels share (and reject) one upload session.
            state_path = state_dir / f"{profile_id}-{self.job_id or 'job'}-{Path(video_path).stem}.sqlite"
            resource = youtube_resumable.upload(
                video_path,
                state_path,
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=token.refresh_token,
                channel_id=token.channel_id,
                title=title,
                description=str(metadata.get("description") or ""),
                publish_at=publish_at,
                privacy_status=privacy_status,
                tags=[str(tag) for tag in (metadata.get("tags") or []) if str(tag).strip()],
            )
        except (OAuthConfigError, youtube_resumable.UploadError, OSError, RuntimeError) as exc:
            error = str(exc)
            error_code = _classify_api_failure(error, getattr(exc, "error_code", None))
            self.logger.error("YouTube API upload failed for job %s: %s", self.job_id, error)
            return self._fail(error, error_code)
        video_id = str(resource.get("id") or "")
        if not video_id:
            return self._fail("YouTube upload returned no video id; reconcile manually", "YOUTUBE_API_FAILED")
        thumb_path = str(metadata.get("thumbnail_path") or "").strip()
        if thumb_path and Path(thumb_path).is_file():
            try:
                youtube_resumable.upload_thumbnail(
                    video_id,
                    thumb_path,
                    client_id=client_id,
                    client_secret=client_secret,
                    refresh_token=token.refresh_token,
                )
                self.logger.info("YouTube API thumbnail set ok job=%s video=%s", self.job_id, video_id)
            except Exception as thumb_exc:
                # Never fail a completed video upload if custom thumbnails are disabled on the channel.
                self.logger.warning("YouTube API thumbnail skipped job=%s video=%s: %s", self.job_id, video_id, thumb_exc)
        self.logger.info(
            "YouTube API upload ok job=%s video=%s privacy=%s scheduled=%s",
            self.job_id,
            video_id,
            "schedule" if publish_at else privacy_status,
            bool(publish_at),
        )
        result = {
            "ok": True,
            "platform": "youtube",
            "status": "scheduled" if publish_at else "published",
            "url": f"https://youtu.be/{video_id}",
            "video_id": video_id,
            "privacy": "schedule" if publish_at else privacy_status,
            "scheduled_time": metadata.get("scheduled_time") if publish_at else None,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if resource.get("processing_pending"):
            # Accepted and scheduled; YouTube is still transcoding it.
            result["processing_pending"] = True
            self.logger.warning(
                "YouTube still processing video %s after %ss; upload accepted",
                video_id,
                youtube_resumable.PROCESSING_POLLS * youtube_resumable.PROCESSING_POLL_SECONDS,
            )
        return result

    def _schedule(self, metadata: dict[str, Any], now: datetime) -> tuple[datetime | None, str]:
        scheduled = _parse_schedule(metadata.get("scheduled_time"))
        if scheduled is not None:
            if scheduled <= now + MIN_SCHEDULE_LEAD:
                raise ValueError(
                    "scheduled_time is inside the 15-minute publish buffer; pick the next free slot"
                )
            return scheduled.astimezone(timezone.utc), "private"
        privacy = str(metadata.get("privacy") or "public").strip().lower()
        if privacy in {"schedule", ""}:
            privacy = "public"
        if privacy not in {"public", "unlisted", "private"}:
            raise ValueError(f"unsupported YouTube privacy {privacy!r}")
        return None, privacy

    def _fail(self, error: str, error_code: str) -> dict[str, Any]:
        return {
            "ok": False,
            "platform": "youtube",
            "status": "failed",
            "error": error,
            "error_code": error_code,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
