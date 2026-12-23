"""YouTube resumable uploads with persistent state for the upload queue.

Use one state DB per upload in an owner-only POSIX directory. The session URL is
a bearer credential. Never delete, rename, copy, or replace live state or lock
files. Other state paths or hosts are not coordinated. Ambiguous initiation,
expired sessions, and uncertain completion require manual reconciliation.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Prefer IPv4; an unroutable IPv6 address can throttle upload chunks for minutes.
_ORIG_GETADDRINFO = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family in (0, socket.AF_UNSPEC, socket.AF_INET6):
        try:
            return _ORIG_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)
        except socket.gaierror:
            if family == socket.AF_INET:
                raise
    return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3/"
INIT = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK = 8 * 1024 * 1024  # 8 MiB: Google requires a multiple of 256 KiB; 256 KiB made 6 GB uploads ~25k requests
# YouTube transcodes after the upload is accepted; poll briefly, then accept a
# still-running transcode instead of failing an upload that already succeeded.
PROCESSING_POLLS = 6
PROCESSING_POLL_SECONDS = 10
# ponytail: 15-minute margin cannot bound a stalled request; use a controlled
# private-first publish workflow if a hard scheduling guarantee is required.
SCHEDULE_BUFFER = timedelta(minutes=15)


class UploadError(RuntimeError):
    def __init__(self, message: str, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(method, url, headers=None, body=None):
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=60) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _quota_exhausted(body) -> bool:
    """True when Google refuses the call for quota reasons.

    An exhausted project answers 403 ``quotaExceeded`` for read calls but 429
    ``Quota exceeded for quota metric 'Video Uploads'`` for uploads.
    """
    try:
        text = body or b""
        return any(marker in text for marker in (
            b"quotaExceeded",
            b"Quota exceeded",
            b"RESOURCE_EXHAUSTED",
        ))
    except TypeError:
        return False


def _safe_api_reason(body) -> str | None:
    try:
        data = json.loads(body)
        reasons = [item.get("reason") for item in data.get("error", {}).get("errors", []) if isinstance(item, dict)]
    except (ValueError, TypeError, AttributeError):
        return None
    known = {
        "uploadLimitExceeded", "quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded",
        "forbidden", "youtubeSignupRequired",
        "channelSuspended", "channelTerminated", "channelClosed", "channelDisabled",
        "accountSuspended", "accountTerminated", "accountClosed", "accountDisabled",
        "badRequest", "invalidMetadata", "invalidTitle", "invalidDescription",
        "invalidTags", "invalidScheduledPublishingTime", "insufficientPermissions",
        "authError", "backendError", "serviceUnavailable",
    }
    return next((r for r in reasons if r in known), None)


def _api_error_code(reason: str | None, body) -> str | None:
    if _quota_exhausted(body) or reason in {"uploadLimitExceeded", "quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded"}:
        return "YOUTUBE_QUOTA_HOLD"
    if reason in {"channelSuspended", "channelTerminated", "channelClosed", "channelDisabled", "accountSuspended", "accountTerminated", "accountClosed", "accountDisabled"}:
        return "YOUTUBE_TARGET_BLOCKED"
    return None


def _init_error(code, body):
    reason = _safe_api_reason(body)
    error_code = _api_error_code(reason, body)
    if error_code == "YOUTUBE_TARGET_BLOCKED":
        return f"YouTube target blocked (reason={reason}); operator action required"
    if error_code == "YOUTUBE_QUOTA_HOLD":
        detail = reason or "quotaExceeded"
        return f"YouTube quota hold (reason={detail}, HTTP {code})"
    detail = f", reason={reason}" if reason else ""
    return f"Session creation outcome unknown (HTTP {code}{detail}); reconcile manually"


def _json(data):
    try:
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (ValueError, TypeError) as exc:
        raise UploadError("Invalid response from Google") from exc


def _header(headers, name):
    return next((v for k, v in headers.items() if k.lower() == name.lower()), None)


def _session_url(url):
    if not isinstance(url, str):
        raise UploadError("Missing resumable session URL; reconcile manually")
    try:
        parsed = urllib.parse.urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname == "www.googleapis.com"
                 and parsed.port in (None, 443) and not parsed.username and not parsed.password
                 and not parsed.fragment and parsed.path == "/upload/youtube/v3/videos")
    except ValueError:
        valid = False
    if not valid:
        raise UploadError("Invalid resumable session URL; reconcile manually")
    return url


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _private_state_files(path):
    # ponytail: Windows ACLs are not checked; add native ACL validation before use there.
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise UploadError("Private state storage requires POSIX permissions")
    directory = path.parent.stat()
    if directory.st_uid != os.geteuid() or stat.S_IMODE(directory.st_mode) & 0o077:
        raise UploadError("State directory must be owner-only")
    for file in (path, Path(str(path) + ".lock")):
        try:
            fd = os.open(file, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
                    raise UploadError("State files must be private owner-only regular files")
            finally:
                os.close(fd)
        except OSError as exc:
            raise UploadError("Cannot securely open state file") from exc


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def upload(video_path, state_path, *, client_id, client_secret, refresh_token,
           channel_id, title, description="", publish_at, privacy_status=None,
           tags=None, request=_request, sleep=None):
    """Upload or resume one file; return YouTube's verified video resource.

    ``publish_at`` must be None for immediate upload or an aware future
    datetime for scheduled upload. ``privacy_status`` applies only to immediate
    uploads (public/unlisted/private). Keep
    arguments and file unchanged across retries. Supply OAuth credentials with
    youtube.upload and youtube.readonly scopes. Never share state between uploads.
    Transport callable accepts (method, url, headers, body), returns (status,
    headers, bytes). Network exceptions propagate; retry with the same state DB.
    """
    path = Path(video_path).resolve(strict=True)
    sleep = time.sleep if sleep is None else sleep
    state_path = Path(os.path.abspath(state_path))
    if not path.is_file() or path.stat().st_size == 0:
        raise UploadError("Video must be a nonempty regular file")
    if not all((client_id, client_secret, refresh_token, channel_id, title)):
        raise UploadError("Missing required credentials, channel, or title")
    if publish_at is not None and (not isinstance(publish_at, datetime) or publish_at.utcoffset() is None):
        raise UploadError("publish_at must be None or a timezone-aware datetime")
    if privacy_status is not None and privacy_status not in {"public", "unlisted", "private"}:
        raise UploadError("privacy_status must be public, unlisted, or private")
    if publish_at is not None and privacy_status not in (None, "private"):
        raise UploadError("privacy_status cannot be combined with publish_at")
    expected_privacy = "private" if publish_at is not None else (privacy_status or "public")
    schedule = publish_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if publish_at is not None else None
    signature = _signature(path.stat())
    size = signature[2]
    digest = _file_hash(path)

    def check_file():
        try:
            unchanged = _signature(path.stat()) == signature
        except OSError:
            unchanged = False
        if not unchanged:
            raise UploadError("Video changed during upload; reconcile manually")

    check_file()
    identity = {"size": size, "sha256": digest,
                "channel_id": channel_id, "title": title, "description": description,
                "publish_at": schedule, "privacy": expected_privacy, "tags": list(tags or [])}

    _private_state_files(state_path)
    # Separate SQLite lock DB serializes cooperating processes on this filesystem.
    lock = sqlite3.connect(str(state_path) + ".lock", timeout=0)
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise UploadError("Upload state is already in use") from exc
        with sqlite3.connect(str(state_path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS upload (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)")
            row = db.execute("SELECT data FROM upload WHERE id = 1").fetchone()
            state = json.loads(row[0]) if row else None

            def save():
                db.execute("INSERT OR REPLACE INTO upload (id, data) VALUES (1, ?)", (json.dumps(state),))
                db.commit()

            if state:
                stored_identity = dict(state.get("identity") or {})
                stored_identity.pop("path", None)  # old states keyed by volatile queue path
                if stored_identity != identity:
                    raise UploadError("Upload state does not match file or metadata; reconcile manually")
                if "path" in (state.get("identity") or {}):
                    state["identity"] = identity
                    save()

            def check_schedule():
                if publish_at is not None and publish_at.astimezone(timezone.utc) <= datetime.now(timezone.utc) + SCHEDULE_BUFFER:
                    raise UploadError("publish_at must be in the future with 15-minute safety buffer; reconcile manually")

            if not state or state["phase"] != "complete":
                check_schedule()

            init_attempts = 0
            if state and state["phase"] == "initiating":
                init_attempts = int(state.get("init_attempts") or 0) + 1
                if init_attempts > 3:
                    raise UploadError("Session creation outcome unknown after 3 attempts; reconcile manually")
                # No bytes were PUT before Location was stored; a lost response
                # can only leave an empty orphan session, so re-init is safe.
                state = None
            form = urllib.parse.urlencode({"client_id": client_id, "client_secret": client_secret,
                                          "refresh_token": refresh_token, "grant_type": "refresh_token"}).encode()
            code, _, body = request("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, form)
            token = _json(body).get("access_token") if code == 200 else None
            if not isinstance(token, str) or not token:
                raise UploadError("OAuth token refresh failed")
            auth = {"Authorization": "Bearer " + token}
            code, _, body = request("GET", API + "channels?part=id&mine=true", auth, None)
            channels = _json(body).get("items", []) if code == 200 else []
            if len(channels) != 1 or channels[0].get("id") != channel_id:
                raise UploadError("Authorized channel does not match expected channel")

            if not state:
                check_schedule()
                check_file()
                state = {"identity": identity, "phase": "initiating", "offset": 0, "init_attempts": init_attempts}
                save()  # Must precede POST: even a lost response may have created a session.
                snippet = {"title": title, "description": description}
                if tags:
                    snippet["tags"] = list(tags)
                metadata = {"snippet": snippet,
                            "status": ({"privacyStatus": "private", "publishAt": schedule} if schedule is not None
                                       else {"privacyStatus": expected_privacy})}
                headers = {**auth, "Content-Type": "application/json; charset=UTF-8",
                           "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/*"}
                try:
                    code, headers, init_body = request("POST", INIT, headers, json.dumps(metadata).encode())
                except (OSError, TimeoutError) as exc:
                    raise UploadError("Session creation outcome unknown; reconcile manually") from exc
                if code not in (200, 201):
                    reason = _safe_api_reason(init_body)
                    raise UploadError(_init_error(code, init_body), error_code=_api_error_code(reason, init_body))
                state["session_url"] = _session_url(_header(headers, "Location"))
                state["phase"] = "uploading"
                save()

            if state["phase"] == "uploading":
                url = _session_url(state["session_url"])

                def accept(code, headers, body):
                    if code in (200, 201):
                        video_id = _json(body).get("id")
                        if not isinstance(video_id, str) or not video_id:
                            raise UploadError("Upload completion missing video ID; retry to probe session")
                        state.update(phase="complete", video_id=video_id, offset=size)
                    elif code == 308:
                        value = _header(headers, "Range")
                        match = re.fullmatch(r"bytes=0-(\d+)", value) if value else None
                        if value and not match:
                            raise UploadError("Invalid upload progress response")
                        offset = int(match.group(1)) + 1 if match else 0
                        if offset > size:
                            raise UploadError("Invalid upload progress offset")
                        state["offset"] = offset
                    elif code in (403, 429):
                        reason = _safe_api_reason(body)
                        error_code = _api_error_code(reason, body)
                        if error_code:
                            raise UploadError(_init_error(code, body), error_code=error_code)
                        raise UploadError(f"Upload session returned HTTP {code}; reconcile before restarting")
                    else:
                        raise UploadError(f"Upload session returned HTTP {code}; reconcile before restarting")
                    save()

                code, headers, body = request("PUT", url, {**auth, "Content-Length": "0", "Content-Range": f"bytes */{size}"}, b"")
                accept(code, headers, body)
                with path.open("rb") as source:
                    while state["phase"] == "uploading":
                        check_schedule()
                        check_file()
                        offset = state["offset"]
                        if offset >= size:
                            raise UploadError("Server has all bytes but did not confirm completion; retry probe")
                        source.seek(offset)
                        chunk = source.read(min(CHUNK, size - offset))
                        if len(chunk) != min(CHUNK, size - offset):
                            raise UploadError("Video changed during upload")
                        check_file()
                        check_schedule()
                        end = offset + len(chunk) - 1
                        code, headers, body = request("PUT", url, {**auth, "Content-Type": "video/*", "Content-Length": str(len(chunk)), "Content-Range": f"bytes {offset}-{end}/{size}"}, chunk)
                        accept(code, headers, body)
                        check_file()
                        if state["phase"] == "uploading" and state["offset"] <= offset:
                            raise UploadError("Upload made no progress; retry to probe session")

            video_id = state["video_id"]
            query = urllib.parse.urlencode({"part": "snippet,status,processingDetails", "id": video_id})
            pending_statuses = {None, "processing"}
            for poll in range(PROCESSING_POLLS + 1):
                code, _, body = request("GET", API + "videos?" + query, auth, None)
                items = _json(body).get("items", []) if code == 200 else []
                if len(items) != 1 or items[0].get("id") != video_id or items[0].get("snippet", {}).get("channelId") != channel_id:
                    raise UploadError("Could not verify uploaded video and channel")
                processing = items[0].get("processingDetails", {}).get("processingStatus")
                if processing not in pending_statuses or poll == PROCESSING_POLLS:
                    break
                # YouTube transcodes asynchronously; the upload and its metadata
                # are already accepted, so a slow transcode is not a failure.
                sleep(PROCESSING_POLL_SECONDS)
            if processing not in pending_statuses and processing != "succeeded":
                raise UploadError("YouTube processing not verified as succeeded: " + str(processing))
            status = items[0].get("status", {})
            if status.get("uploadStatus") not in {"uploaded", "processed"}:
                raise UploadError("YouTube reports unexpected upload status: " + str(status.get("uploadStatus")))
            if publish_at is None:
                if status.get("privacyStatus") != expected_privacy:
                    raise UploadError("Video privacy does not match requested upload")
            else:
                try:
                    actual = datetime.fromisoformat(status.get("publishAt", "").replace("Z", "+00:00"))
                except (ValueError, AttributeError) as exc:
                    raise UploadError("Could not verify scheduled publish time") from exc
                if status.get("privacyStatus") != "private" or actual.utcoffset() is None or actual != publish_at:
                    raise UploadError("Video privacy or scheduled publish time does not match")
            check_file()
            check_schedule()
            verified = items[0]
            if processing != "succeeded":
                verified["processing_pending"] = True
            return verified
    finally:
        lock.close()


def upload_thumbnail(
    video_id: str,
    thumbnail_path: str | Path,
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    request=_request,
) -> dict:
    """Set a custom JPEG/PNG thumbnail on an already-uploaded YouTube video."""
    path = Path(thumbnail_path).resolve(strict=True)
    data = path.read_bytes()
    if not data or len(data) > 2 * 1024 * 1024:
        raise UploadError("Thumbnail must be non-empty and <= 2 MiB")
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    form = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode()
    code, _, body = request("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, form)
    token = _json(body).get("access_token") if code == 200 else None
    if not isinstance(token, str) or not token:
        raise UploadError("OAuth token refresh failed for thumbnail")
    url = (
        "https://www.googleapis.com/upload/youtube/v3/thumbnails/set?"
        + urllib.parse.urlencode({"videoId": video_id, "uploadType": "media"})
    )
    code, _, resp_body = request(
        "POST",
        url,
        {"Authorization": f"Bearer {token}", "Content-Type": mime, "Content-Length": str(len(data))},
        data,
    )
    if code not in (200, 201):
        reason = _safe_api_reason(resp_body)
        raise UploadError(f"Thumbnail upload failed (HTTP {code}, reason={reason})")
    return _json(resp_body)
