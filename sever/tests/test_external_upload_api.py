from __future__ import annotations

import io
import json
import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from sever.api.app import app


@pytest.fixture
def client():
    return TestClient(app)


def test_list_external_channels(client, monkeypatch):
    monkeypatch.setattr(
        "sever.data.db.BrowserProfilesDB.list",
        lambda type_filter=None: [
            {
                "id": "chan-yt",
                "name": "Channel YT",
                "platform": "youtube",
                "type": "upload",
                "config": {"language": "vi", "max_per_day": 2},
            }
        ],
    )
    async def fake_target(cid):
        return {
            "id": "chan-yt",
            "channel_name": "Channel YT",
            "platform": "youtube",
            "profile_path": "data/browser_profiles/chan-yt",
            "upload_window": {"max_per_day": 2, "times": ["10:00", "18:00"]},
        }
    monkeypatch.setattr("sever.api.routes.external_upload.get_upload_target", fake_target)
    monkeypatch.setattr("sever.api.routes.external_upload._is_channel_session_ready", lambda target: True)

    resp = client.get("/api/v2/external/channels")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["count"] == 1
    assert data["channels"][0]["id"] == "chan-yt"
    assert data["channels"][0]["session_ready"] is True
    assert data["channels"][0]["max_per_day"] == 2


def test_create_external_upload_with_file(client, tmp_path, monkeypatch):
    async def fake_target(cid):
        return {
            "id": "chan-yt",
            "channel_name": "Channel YT",
            "platform": "youtube",
            "profile_path": str(tmp_path / "profile"),
            "upload_window": {"max_per_day": 2, "times": ["10:00", "18:00"]},
        }
    monkeypatch.setattr("sever.api.routes.external_upload.get_upload_target", fake_target)
    monkeypatch.setattr("sever.api.routes.external_upload.EXTERNAL_STAGING_DIR", tmp_path / "staging")

    created_manifests = []
    def fake_write_manifest(self, **kwargs):
        created_manifests.append(kwargs)
        job_dir = tmp_path / "queue" / kwargs["channel_id"] / "pending" / kwargs["job_id"]
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "manifest.json").write_text(json.dumps({"scheduled_time": "2026-09-21T10:00:00+07:00"}))
        return str(job_dir)

    monkeypatch.setattr("sever.services.publish_service.PublishService.write_manifest", fake_write_manifest)

    # Fake mp4 file binary
    fake_video = io.BytesIO(b"\x00\x00\x00\x20ftypisom" + b"A" * 1024)

    resp = client.post(
        "/api/v2/external/upload",
        data={
            "channel_id": "chan-yt",
            "title": "Test External Drama Episode 1",
            "publish_mode": "schedule",
            "tags": "drama, action, vi",
            "series_key": "series-test",
            "episode_number": 1,
        },
        files={
            "video_file": ("test_video.mp4", fake_video, "video/mp4"),
        },
    )

    assert resp.status_code == 200
    res_data = resp.json()
    assert res_data["ok"] is True
    assert res_data["task_id"].startswith("ext_")
    assert res_data["title"] == "Test External Drama Episode 1"
    assert res_data["platform"] == "youtube"
    assert len(created_manifests) == 1
    assert created_manifests[0]["series_key"] == "series-test"
    assert created_manifests[0]["episode_number"] == 1


def test_get_external_upload_status(client, monkeypatch):
    monkeypatch.setattr(
        "sever.api.routes.external_upload.read_upload_queue_entries",
        lambda: [
            {
                "job_id": "ext_123456",
                "queue_status": "done",
                "platform": "youtube",
                "channel_id": "chan-yt",
                "channel_name": "Channel YT",
                "title": "Uploaded Drama Episode",
                "uploaded_video_url": "https://youtu.be/sample123",
                "scheduled_time": "2026-09-21T10:00:00",
                "created_at": "2026-09-20T10:00:00",
            }
        ],
    )

    resp = client.get("/api/v2/external/upload/ext_123456")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["status"] == "done"
    assert data["uploaded_video_url"] == "https://youtu.be/sample123"


def test_get_external_upload_not_found(client, monkeypatch):
    monkeypatch.setattr("sever.api.routes.external_upload.read_upload_queue_entries", lambda: [])
    resp = client.get("/api/v2/external/upload/ext_nonexistent")
    assert resp.status_code == 404
