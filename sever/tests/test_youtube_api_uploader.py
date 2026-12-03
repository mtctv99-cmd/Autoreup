from __future__ import annotations

import logging
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sever.upload_queue import youtube_api_uploader
from sever.upload_queue.oauth_tokens import ChannelToken
from sever.upload_queue.youtube_api_uploader import YouTubeApiUploader
from sever.upload_queue.youtube_resumable import UploadError


def _uploader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> YouTubeApiUploader:
    monkeypatch.setattr(youtube_api_uploader, "_state_root", lambda: tmp_path / "state")
    monkeypatch.setattr(youtube_api_uploader, "client_credentials", lambda: ("cid", "secret"))
    return YouTubeApiUploader(str(tmp_path / "profile-3655"), logging.getLogger("test"), job_id="job1")


def _video(tmp_path: Path) -> str:
    path = tmp_path / "video.mp4"
    path.write_bytes(b"video-bytes")
    return str(path)


def test_youtube_platform_uses_api_uploader() -> None:
    from sever.upload_queue.worker import UPLOADERS

    assert UPLOADERS["youtube"] is YouTubeApiUploader


def test_shared_channel_uses_channel_level_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two queue profiles on one channel share a single consent."""
    seen: list[tuple[str, str]] = []

    def fake_load(profile_id: str, channel_ucid: str = "") -> ChannelToken:
        seen.append((profile_id, channel_ucid))
        return ChannelToken("a24cb036", "UC9l7kbkMt4bEFo8oa4cFupA", "refresh-token")

    monkeypatch.setattr(youtube_api_uploader, "load_token", fake_load)
    monkeypatch.setattr(
        youtube_api_uploader.youtube_resumable, "upload", lambda *a, **k: {"id": "vid9"}
    )

    result = _uploader(tmp_path, monkeypatch).upload(
        _video(tmp_path),
        {"channel_id": "545d2f1e", "channel_ucid": "UC9l7kbkMt4bEFo8oa4cFupA", "title": "T"},
    )

    assert result["ok"] is True
    assert seen == [("545d2f1e", "UC9l7kbkMt4bEFo8oa4cFupA")]


def test_missing_token_fails_without_touching_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": None)
    monkeypatch.setattr(
        youtube_api_uploader.youtube_resumable,
        "upload",
        lambda *a, **k: pytest.fail("must not reach Google without a token"),
    )

    result = _uploader(tmp_path, monkeypatch).upload(_video(tmp_path), {"channel_id": "3655bff1", "title": "T"})

    assert result["ok"] is False
    assert result["error_code"] == "YOUTUBE_OAUTH_MISSING"
    assert "youtube_oauth_missing" in result["error"]


def test_channel_mismatch_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": ChannelToken("3655bff1", "UC_other", "refresh")
    )

    result = _uploader(tmp_path, monkeypatch).upload(
        _video(tmp_path), {"channel_id": "3655bff1", "channel_ucid": "UC_expected", "title": "T"}
    )

    assert result["ok"] is False
    assert result["error_code"] == "YOUTUBE_CHANNEL_MISMATCH"


def test_scheduled_upload_maps_publish_at_and_returns_video_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": ChannelToken("3655bff1", "UC_pkAc", "refresh-token")
    )
    scheduled = (datetime.now().astimezone() + timedelta(hours=5)).replace(tzinfo=None)

    def fake_upload(video_path, state_path, **kwargs):
        calls.append({"video_path": video_path, "state_path": state_path, **kwargs})
        return {"id": "abc123"}

    monkeypatch.setattr(youtube_api_uploader.youtube_resumable, "upload", fake_upload)

    result = _uploader(tmp_path, monkeypatch).upload(
        _video(tmp_path),
        {
            "channel_id": "3655bff1",
            "channel_ucid": "UC_pkAc",
            "title": "Tập 12",
            "description": "desc",
            "tags": ["a", "b"],
            "scheduled_time": scheduled.isoformat(),
        },
    )

    assert result["ok"] is True
    assert result["status"] == "scheduled"
    assert result["url"] == "https://youtu.be/abc123"
    assert calls[0]["publish_at"].tzinfo is not None
    assert calls[0]["privacy_status"] == "private"
    assert calls[0]["tags"] == ["a", "b"]
    assert Path(str(calls[0]["state_path"])).parent == tmp_path / "state"


@pytest.mark.parametrize("privacy", ["public", "unlisted", "private"])
def test_immediate_upload_keeps_requested_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, privacy: str
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": ChannelToken("3655bff1", "UC_pkAc", "refresh-token")
    )
    monkeypatch.setattr(
        youtube_api_uploader.youtube_resumable,
        "upload",
        lambda video_path, state_path, **kwargs: calls.append(kwargs) or {"id": "vid1"},
    )

    result = _uploader(tmp_path, monkeypatch).upload(
        _video(tmp_path), {"channel_id": "3655bff1", "title": "T", "privacy": privacy}
    )

    assert result["ok"] is True
    assert result["status"] == "published"
    assert calls[0]["publish_at"] is None
    assert calls[0]["privacy_status"] == privacy


def test_schedule_inside_publish_buffer_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": ChannelToken("3655bff1", "UC_pkAc", "refresh-token")
    )
    soon = datetime.now(timezone.utc) + timedelta(minutes=5)

    result = _uploader(tmp_path, monkeypatch).upload(
        _video(tmp_path), {"channel_id": "3655bff1", "title": "T", "scheduled_time": soon.isoformat()}
    )

    assert result["ok"] is False
    assert result["error_code"] == "YOUTUBE_SCHEDULE_INVALID"


def test_resumable_ambiguity_is_reported_verbatim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": ChannelToken("3655bff1", "UC_pkAc", "refresh-token")
    )

    def boom(*args, **kwargs):
        raise UploadError("Session creation outcome unknown; reconcile manually")

    monkeypatch.setattr(youtube_api_uploader.youtube_resumable, "upload", boom)

    result = _uploader(tmp_path, monkeypatch).upload(_video(tmp_path), {"channel_id": "3655bff1", "title": "T"})

    assert result["ok"] is False
    assert "reconcile manually" in result["error"]


@pytest.mark.skipif(__import__("os").name != "posix", reason="owner-only modes are POSIX-only")
def test_state_dir_must_be_owner_only(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o755)
    loose.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    with pytest.raises(RuntimeError, match="owner-only"):
        youtube_api_uploader._prepare_state_dir(loose)


def test_upload_sets_thumbnail_best_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        youtube_api_uploader, "load_token", lambda profile_id, channel_ucid="": ChannelToken("3655bff1", "UC_pkAc", "refresh-token")
    )
    monkeypatch.setattr(
        youtube_api_uploader.youtube_resumable,
        "upload",
        lambda *args, **kwargs: {"id": "vid123"},
    )
    thumb = tmp_path / "ai_thumbnail.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0jpeg")
    called: list[tuple[str, str]] = []

    def fake_thumb(video_id: str, path: str, **kwargs) -> dict:
        called.append((video_id, str(path)))
        raise UploadError("channel not verified for custom thumbnails")

    monkeypatch.setattr(youtube_api_uploader.youtube_resumable, "upload_thumbnail", fake_thumb)
    result = _uploader(tmp_path, monkeypatch).upload(
        _video(tmp_path),
        {"channel_id": "3655bff1", "title": "T", "thumbnail_path": str(thumb)},
    )
    assert result["ok"] is True
    assert result["video_id"] == "vid123"
    assert called == [("vid123", str(thumb))]


def test_youtube_resumable_upload_thumbnail(tmp_path: Path) -> None:
    thumb = tmp_path / "ai_thumbnail.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0jpeg")
    reqs: list[tuple[str, str, dict, bytes]] = []

    def fake_req(method, url, headers=None, body=None):
        reqs.append((method, url, dict(headers or {}), body))
        if "oauth2.googleapis.com/token" in url:
            return 200, {}, b'{"access_token":"tok123"}'
        return 200, {}, b'{"items":[{"default":{"url":"https://i.ytimg.com/x.jpg"}}]}'

    res = youtube_api_uploader.youtube_resumable.upload_thumbnail(
        "vid999",
        thumb,
        client_id="cid",
        client_secret="csec",
        refresh_token="rtok",
        request=fake_req,
    )
    assert res["items"][0]["default"]["url"] == "https://i.ytimg.com/x.jpg"
    assert len(reqs) == 2
    assert "thumbnails/set?videoId=vid999&uploadType=media" in reqs[1][1]
    assert reqs[1][2]["Content-Type"] == "image/jpeg"
    assert reqs[1][2]["Authorization"] == "Bearer tok123"
