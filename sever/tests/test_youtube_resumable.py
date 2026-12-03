from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3

import pytest

from sever.upload_queue import youtube_resumable as module
from sever.upload_queue.youtube_resumable import CHUNK, INIT, UploadError, upload


@pytest.fixture(autouse=True)
def private_storage_on_windows(monkeypatch):
    if os.name != "posix":
        monkeypatch.setattr(module, "_private_state_files", lambda path: None)


class Google:
    def __init__(self, schedule):
        self.schedule = schedule
        self.calls = []
        self.offset = 0
        self.complete = False
        self.fail_chunk = False
        self.fail_init = False
        self.channel = "channel"
        self.status = "uploaded"
        self.processing = "succeeded"
        self.privacy = "private"

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if "oauth2.googleapis.com" in url:
            return 200, {}, b'{"access_token":"access"}'
        if "channels?" in url:
            return 200, {}, json.dumps({"items": [{"id": self.channel}]}).encode()
        if url == INIT:
            if self.fail_init:
                raise TimeoutError("lost initiation response")
            return 200, {"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc"}, b""
        if "upload_id=" in url:
            if headers["Content-Range"].startswith("bytes */"):
                if self.complete:
                    return 201, {}, b'{"id":"video"}'
                return 308, ({"Range": f"bytes=0-{self.offset - 1}"} if self.offset else {}), b""
            self.offset += len(body)
            self.complete = self.offset == int(headers["Content-Range"].split("/")[1])
            if self.fail_chunk:
                self.fail_chunk = False
                raise TimeoutError("lost chunk response")
            if self.complete:
                return 201, {}, b'{"id":"video"}'
            return 308, {"Range": f"bytes=0-{self.offset - 1}"}, b""
        if "videos?" in url:
            return 200, {}, json.dumps({"items": [{"id": "video", "snippet": {"channelId": self.channel},
                "status": {"uploadStatus": self.status, "privacyStatus": self.privacy, "publishAt": self.schedule},
                "processingDetails": {"processingStatus": self.processing}}]}).encode()
        raise AssertionError(url)


@pytest.fixture
def setup_upload(tmp_path):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"a" * (CHUNK + 17))
    schedule = datetime.now(timezone.utc) + timedelta(days=2)
    google = Google(schedule.isoformat().replace("+00:00", "Z"))
    def run(**changes):
        options = dict(client_id="client", client_secret="secret", refresh_token="refresh", channel_id="channel", title="title", publish_at=schedule, request=google, sleep=lambda seconds: None)
        options.update(changes)
        return upload(video, tmp_path / "upload.db", **options)
    return run, google, video


def test_platform_storage_fails_closed(monkeypatch, tmp_path):
    monkeypatch.undo()
    if os.name == "posix":
        pytest.skip("Windows-only behavior")
    with pytest.raises(UploadError, match="POSIX"):
        module._private_state_files(tmp_path / "state")


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions required")
def test_private_state_permissions_and_symlinks(tmp_path):
    tmp_path.chmod(0o700)
    state = tmp_path / "state"
    module._private_state_files(state)
    assert state.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "state.lock").stat().st_mode & 0o777 == 0o600
    state.chmod(0o644)
    with pytest.raises(UploadError, match="private"):
        module._private_state_files(state)
    state.unlink()
    state.symlink_to(tmp_path / "state.lock")
    with pytest.raises(UploadError, match="securely"):
        module._private_state_files(state)
    state.unlink()
    tmp_path.chmod(0o755)
    with pytest.raises(UploadError, match="directory"):
        module._private_state_files(state)


def test_lock_blocks_cooperating_upload(setup_upload):
    run, google, video = setup_upload
    lock = sqlite3.connect(str(video.parent / "upload.db") + ".lock", timeout=0)
    (video.parent / "upload.db.lock").chmod(0o600)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        with pytest.raises(UploadError, match="already in use"):
            run()
        assert not google.calls
    finally:
        lock.close()


def test_near_schedule_aborts_before_initiation(setup_upload):
    run, google, _ = setup_upload
    with pytest.raises(UploadError, match="safety buffer"):
        run(publish_at=datetime.now(timezone.utc) + timedelta(minutes=5))
    assert not google.calls


def test_schedule_buffer_checked_between_chunks(setup_upload, monkeypatch):
    run, google, _ = setup_upload
    original = google.__class__.__call__
    def request(self, method, url, headers, body):
        result = original(self, method, url, headers, body)
        if "upload_id=" in url and not headers["Content-Range"].startswith("bytes */"):
            monkeypatch.setattr(module, "SCHEDULE_BUFFER", timedelta(days=3))
        return result
    monkeypatch.setattr(google.__class__, "__call__", request)
    with pytest.raises(UploadError, match="safety buffer"):
        run()
    assert not google.complete
    assert google.offset == CHUNK


def test_same_size_modification_during_upload_aborts(setup_upload, monkeypatch):
    run, google, video = setup_upload
    original = google.__class__.__call__
    def request(self, method, url, headers, body):
        result = original(self, method, url, headers, body)
        if "upload_id=" in url and not headers["Content-Range"].startswith("bytes */"):
            video.write_bytes(b"b" * (CHUNK + 17))
        return result
    monkeypatch.setattr(google.__class__, "__call__", request)
    with pytest.raises(UploadError, match="changed during upload"):
        run()
    assert not google.complete
    with pytest.raises(UploadError, match="does not match"):
        run()


@pytest.mark.parametrize("status", ["failed", "terminated", "unknown"])
def test_processing_failure_must_be_rejected(setup_upload, status):
    run, google, _ = setup_upload
    google.processing = status
    with pytest.raises(UploadError, match="processing not verified"):
        run()
    google.processing = "succeeded"
    assert run()["id"] == "video"
    assert sum(url == INIT for _, url, _, _ in google.calls) == 1


@pytest.mark.parametrize("status", [None, "processing"])
def test_slow_transcode_is_accepted_after_polling(setup_upload, status):
    run, google, _ = setup_upload
    google.processing = status
    result = run()
    assert result["id"] == "video"
    assert result["processing_pending"] is True
    assert sum("videos?part=" in url for _, url, _, _ in google.calls) == module.PROCESSING_POLLS + 1


@pytest.mark.parametrize("url", ["https://www.googleapis.com/upload/youtube/v3/videos-evil?upload_id=x",
                                  "https://www.googleapis.com:bad/upload/youtube/v3/videos",
                                  "https://evil.example/upload/youtube/v3/videos"])
def test_session_url_rejects_invalid_hosts_and_paths(url):
    with pytest.raises(UploadError, match="Invalid resumable"):
        module._session_url(url)


def test_upload_resume_after_lost_chunk_response(setup_upload):
    run, google, _ = setup_upload
    google.fail_chunk = True
    with pytest.raises(TimeoutError):
        run()
    assert run()["id"] == "video"
    assert sum(url == INIT for _, url, _, _ in google.calls) == 1
    chunks = [h["Content-Range"] for _, url, h, _ in google.calls if "upload_id=" in url and not h["Content-Range"].startswith("bytes */")]
    assert chunks == [f"bytes 0-{CHUNK - 1}/{CHUNK + 17}", f"bytes {CHUNK}-{CHUNK + 16}/{CHUNK + 17}"]
    assert run()["id"] == "video"
    assert sum(url == INIT for _, url, _, _ in google.calls) == 1


def test_initiating_state_restarts_instead_of_parking(setup_upload):
    run, google, _ = setup_upload
    google.fail_init = True
    with pytest.raises(UploadError, match="Session creation outcome unknown"):
        run()
    # Still failing: the state must be dropped, not turned into a permanent
    # "reconcile manually" park, so the retry simply tries to initiate again.
    with pytest.raises(UploadError, match="Session creation outcome unknown"):
        run()
    google.fail_init = False
    assert run()["id"] == "video"
    assert sum(url == INIT for _, url, _, _ in google.calls) == 3


def test_channel_schedule_and_file_validation(setup_upload):
    run, google, video = setup_upload
    google.channel = "wrong"
    with pytest.raises(UploadError, match="channel"):
        run()
    assert not any(url == INIT for _, url, _, _ in google.calls)
    google.channel = "channel"
    with pytest.raises(UploadError, match="future"):
        run(publish_at=datetime.now(timezone.utc) - timedelta(days=1))
    run()
    video.write_bytes(b"changed")
    with pytest.raises(UploadError, match="does not match"):
        run()


def test_verify_failure_does_not_recreate(setup_upload):
    run, google, _ = setup_upload
    google.status = "rejected"
    with pytest.raises(UploadError, match="rejected"):
        run()
    google.status = "uploaded"
    assert run()["id"] == "video"
    assert sum(url == INIT for _, url, _, _ in google.calls) == 1


def test_public_immediate_verification_and_resume(setup_upload):
    run, google, _ = setup_upload
    google.privacy = "private"
    with pytest.raises(UploadError, match="privacy"):
        run(publish_at=None)
    metadata = json.loads(next(body for _, url, _, body in google.calls if url == INIT))
    assert metadata["status"] == {"privacyStatus": "public"}
    google.privacy = "public"
    google.processing = "processing"
    assert run(publish_at=None)["processing_pending"] is True
    google.processing = "succeeded"
    assert run(publish_at=None)["id"] == "video"
    with pytest.raises(UploadError, match="does not match"):
        run()
    assert sum(url == INIT for _, url, _, _ in google.calls) == 1


def test_public_initiating_state_restarts_instead_of_parking(setup_upload):
    run, google, _ = setup_upload
    google.privacy = "public"
    google.fail_init = True
    with pytest.raises(UploadError, match="Session creation outcome unknown"):
        run(publish_at=None)
    google.fail_init = False
    assert run(publish_at=None)["id"] == "video"
    # Two initiations: the failed one left no session URL and no bytes, so a
    # fresh session is safe and no duplicate video can exist.
    assert sum(url == INIT for _, url, _, _ in google.calls) == 2


def test_lost_final_response_recovers_video_id(setup_upload):
    run, google, video = setup_upload
    video.write_bytes(b"small")
    google.fail_chunk = True
    with pytest.raises(TimeoutError):
        run()
    assert run()["id"] == "video"
    assert sum(url == INIT for _, url, _, _ in google.calls) == 1


def test_upload_quota_429_counts_as_exhausted() -> None:
    body = (
        b'{"error":{"code":429,"message":"Quota exceeded for quota metric '
        b"\'Video Uploads\' and limit \'Video Uploads per day\'\"}}"
    )
    assert module._quota_exhausted(body) is True
    assert module._quota_exhausted(b'{"error":{"code":500}}') is False
