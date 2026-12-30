import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from sever import external_upload as runtime
from sever.api.routes import external_upload as routes
from sever.upload_queue import oauth_tokens as oauth, worker

API = "/api/v2/external"


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "autoreup_v2/workspace/external-upload-v2"
    monkeypatch.setenv("SEVER_EXTERNAL_UPLOAD_QUEUE_DIR", str(path))
    monkeypatch.setenv("SEVER_API_KEY", "local-test")
    monkeypatch.delenv("SEVER_EXTERNAL_UPLOAD_ENABLED", raising=False)
    return path


def test_isolated_startup(queue, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    subprocess.run([sys.executable, "-c", """
import sys
from sever.external_upload import create_app
from fastapi.testclient import TestClient
with TestClient(create_app()):
    assert 'sever.api.app' not in sys.modules
    assert 'sever.upload_queue.worker' not in sys.modules
"""], check=True)
    assert not queue.exists()
    monkeypatch.setenv("SEVER_API_KEY", "  ")
    with pytest.raises(RuntimeError, match="SEVER_API_KEY"):
        runtime.create_app()


@pytest.mark.parametrize("invalid", ["", "data/upload_queue", "autoreup_v2/workspace/external-upload-v2", None])
def test_no_fallback(queue, monkeypatch, invalid):
    monkeypatch.setenv("SEVER_EXTERNAL_UPLOAD_QUEUE_DIR", invalid if invalid is not None else str(Path.cwd() / "data/upload_queue"))
    monkeypatch.setenv("SEVER_EXTERNAL_UPLOAD_ENABLED", "true")
    with pytest.raises(RuntimeError, match="QUEUE_DIR"):
        runtime.create_app()
    with pytest.raises(RuntimeError, match="QUEUE_DIR"):
        asyncio.run(runtime.consume())


def test_consumer_disabled(queue, monkeypatch):
    monkeypatch.setattr(runtime, "get_redis_url", lambda: pytest.fail("Redis accessed"))
    asyncio.run(runtime.consume())
    assert not list(Path.cwd().iterdir())


def test_auth_and_surface(queue):
    with TestClient(runtime.create_app()) as client:
        assert client.post(API + "/upload").status_code == 401
        assert client.get(API + "/channels", headers={"X-API-Key": "bad"}).status_code == 403
        client.headers["X-API-Key"] = "local-test"
        for path in ("/docs", "/openapi.json", "/api/v2/jobs"):
            assert client.get(path).status_code == 404
        for action in ("retry", "cancel"):
            assert client.post(API + "/upload/test/" + action).status_code == 404


@pytest.fixture
def channel(queue, monkeypatch):
    config = dict(client_id="client", client_secret="test", encryption_key="k" * 32)
    monkeypatch.setattr(oauth, "get_youtube_oauth_config", lambda: config)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE youtube_oauth_tokens(profile_id TEXT, channel_id TEXT, refresh_token TEXT)")
    db.execute("INSERT INTO youtube_oauth_tokens VALUES ('profile','UC1',?)", (oauth._fernet().encrypt(b"test").decode(),))
    monkeypatch.setattr(oauth, "get_db", lambda: db)
    target = dict(platform="youtube", browser_profile_id="profile", channel_ucid="UC1", channel_name="Test")
    monkeypatch.setattr(routes.BrowserProfilesDB, "list", lambda **kw: [{"id": "profile"}])
    monkeypatch.setattr(routes, "get_upload_target", AsyncMock(return_value=target))
    monkeypatch.setattr(routes, "_is_channel_session_ready", lambda _: pytest.fail("cookie lookup"))
    with TestClient(runtime.create_app(), headers={"X-API-Key": "local-test"}) as client:
        yield client, config, db
    db.close()


def enqueue(client):
    return client.post(API + "/upload", data={"title": "Test", "channel_id": "profile", "publish_mode": "immediately"},
                       files={"video_file": ("test.mp4", b"test")})


@pytest.mark.parametrize("bad", ["client_id", "client_secret", "encryption_key", "wrong_key", "mismatch", "missing", "empty"])
def test_invalid_oauth(queue, channel, bad):
    client, config, db = channel
    if bad == "missing":
        db.execute("DELETE FROM youtube_oauth_tokens")
    elif bad == "empty":
        db.execute("UPDATE youtube_oauth_tokens SET refresh_token=?", (oauth._fernet().encrypt(b" ").decode(),))
    elif bad == "mismatch":
        db.execute("UPDATE youtube_oauth_tokens SET channel_id='UC2'")
    elif bad == "wrong_key":
        config["encryption_key"] = "z" * 32
    else:
        config[bad] = ""
    assert not client.get(API + "/channels").json()["channels"][0]["session_ready"]
    assert enqueue(client).status_code == 409
    assert not queue.exists()


def test_pending_and_status(queue, channel):
    client, config, db = channel
    assert client.get(API + "/channels").json()["channels"][0]["session_ready"]
    task = enqueue(client).json()["task_id"]
    manifest = json.loads((queue / "profile/pending" / task / "manifest.json").read_text(encoding="utf8"))
    assert manifest["channel_ucid"] == "UC1"
    assert Path(manifest["video_path"]).read_bytes() == b"test"
    assert not (Path.cwd() / "data/upload_queue").exists()
    status = API + "/upload/" + task
    assert client.get(status[:-1]).status_code == 404
    assert client.get(status).json()["status"] == "pending"
    assert client.get(status).json()["session_ready"]
    consumer = worker.UploadQueueWorker(redis=object(), blackboard=object(), upload_queue_base=queue, external_only=True)
    assert consumer._youtube_ready(manifest)
    config["client_id"] = ""
    assert not client.get(status).json()["session_ready"]
    assert not consumer._youtube_ready(manifest)


def test_recovery_backoff_and_drain(queue, monkeypatch):
    monkeypatch.setattr(worker, "_load_upload_holds", lambda: (set(), set()))
    historical = Path.cwd() / "data/upload_queue"
    for root in (queue, historical):
        entry = root / "profile/uploading/ext_0123456789ab"
        entry.mkdir(parents=True)
        (entry / "manifest.json").write_text(json.dumps(dict(channel_id="profile", job_id="ext_0123456789ab",
            uploading_started_at="2020-01-01T00:00:00Z", platform="youtube")))
    consumer = worker.UploadQueueWorker(redis=object(), blackboard=object(), upload_queue_base=queue, external_only=True, scan_interval_seconds=0)
    consumer._drain_requested = consumer._update_drain_ack = AsyncMock(side_effect=AssertionError)
    asyncio.run(consumer.process_once())
    asyncio.run(consumer.process_once())
    assert json.loads((queue / "profile/failed/ext_0123456789ab/manifest.json").read_text(encoding="utf8"))["no_auto_retry"] == "true"
    assert (historical / "profile/uploading/ext_0123456789ab/manifest.json").exists()
    manifest = {}
    consumer._mark_profile_busy_backoff(manifest)
    assert not consumer._next_attempt_due(manifest)
    async def stop_after_scan(**kwargs):
        await consumer.stop()
    consumer.process_once = stop_after_scan
    asyncio.run(consumer.run())


@pytest.mark.parametrize("partial", [{}, {"status": "uploading"}, {"status": "failed", "failed_at": "2020", "upload_result": {"error": "timeout"}}])
def test_interrupted_move_is_parked(queue, monkeypatch, partial):
    monkeypatch.setattr(worker, "_load_upload_holds", lambda: (set(), set()))
    entry = queue / "profile/failed/ext_0123456789ab"
    entry.mkdir(parents=True)
    manifest = dict(channel_id="profile", job_id=entry.name, platform="facebook", **partial)
    (entry / "manifest.json").write_text(json.dumps(manifest))
    other = queue / "profile/pending/legacy"
    other.mkdir(parents=True)
    (other / "manifest.json").write_text("{}")
    consumer = worker.UploadQueueWorker(redis=object(), blackboard=object(), upload_queue_base=queue, external_only=True)
    assert consumer._active_entry_dirs() == [entry]
    asyncio.run(consumer.process_once())
    assert json.loads((entry / "manifest.json").read_text(encoding="utf8"))["no_auto_retry"] == "true"
    assert not (queue / "profile/pending" / entry.name).exists()
