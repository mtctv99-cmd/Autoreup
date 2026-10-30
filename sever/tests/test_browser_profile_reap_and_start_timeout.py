"""B1/B2/B3: reap the live owner before touching locks, never kill directly,
and raise on browser start timeout instead of launching a second Chrome."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

import sever.upload_queue.base_agent as base_agent
from sever.services.browser_broker import Liveness
from sever.tests.test_blackboard import _FakeRedis
from sever.upload_queue.base_agent import _pid_owns_profile, prepare_browser_profile_dir
from sever.upload_queue.worker import BrowserStartTimeout, UploadQueueWorker


class _Clock:
    def __init__(self, start: float) -> None:
        self._now = start

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def time(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._now


def _fake_proc(cmdline: list[str], *, name: str = "chrome", create_time: float = 1.0):
    class FakeProc:
        def __init__(self) -> None:
            self.info = {"pid": 424242, "cmdline": cmdline, "name": name, "create_time": create_time}

        def name(self) -> str:
            return name

        def cmdline(self) -> list[str]:
            return cmdline

        def create_time(self) -> float:
            return create_time

    return FakeProc()


def _profile(tmp_path: Path) -> Path:
    profile = tmp_path / "data" / "browser_profiles" / "tt-main"
    (profile / "Default").mkdir(parents=True)
    (profile / "SingletonLock").write_text("lock")
    return profile


# --- B1: ownership from real paths, not raw cmdline strings -------------------

def test_pid_owns_profile_resolves_relative_flag_against_owner_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Prod's orphan ran ``--user-data-dir=data/browser_profiles/<id>`` while
    callers hold an absolute path; the raw string compare missed it. Ownership
    is now decided by realpath, including the owner's own cwd."""
    profile = _profile(tmp_path)
    relative_cmd = ["chrome", "--user-data-dir=data/browser_profiles/tt-main"]
    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(relative_cmd))
    monkeypatch.setattr(base_agent, "_process_cwd", lambda pid: str(tmp_path))

    assert _pid_owns_profile(424242, profile) is True

    # Same cmdline but a different cwd -> different profile.
    monkeypatch.setattr(base_agent, "_process_cwd", lambda pid: str(tmp_path / "elsewhere"))
    assert _pid_owns_profile(424242, profile) is False


class _SyncRedis:
    """Sync redis stub: reserved_by value + optional live owner lease."""

    def __init__(self, reserved_by: bytes | None, *, lease: bytes | None = None) -> None:
        self._reserved_by = reserved_by
        self._lease = lease

    def get(self, key: str):
        if key.endswith(":owner_lease"):
            return self._lease
        if key.endswith(":reserved_by"):
            return self._reserved_by
        return None


def _headless_cmdline(profile: Path) -> list[str]:
    return ["chrome", "--headless=new", f"--user-data-dir={profile}"]


def test_prepare_reaps_live_owner_before_removing_locks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Only a headless browser under OUR reservation is reaped, and only before
    any Singleton* file is removed."""
    profile = _profile(tmp_path)
    lock = profile / "SingletonLock"
    events: list[tuple[str, bool]] = []

    def fake_stop(pid: int, **kwargs) -> Liveness:
        events.append(("stop", lock.exists()))
        assert pid == 424242
        return Liveness.DEAD

    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(_headless_cmdline(profile)))
    monkeypatch.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkeypatch.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkeypatch.setattr("sever.services.browser_broker.stop_process", fake_stop)
    monkeypatch.setattr(
        "sever.services.browser_profile_sessions._profile_browser_in_use", lambda profile_id: False
    )

    prepare_browser_profile_dir(
        profile,
        logging.getLogger("test"),
        redis_client=_SyncRedis(b"my-job:abc"),
        owner_hint="my-job",
    )

    assert events == [("stop", True)], "owner must be stopped while the lock is still in place"
    assert not lock.exists()


def test_prepare_never_reaps_headed_browser_even_with_own_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A headed Chrome is a user's manual login session: never killed."""
    profile = _profile(tmp_path)
    stopped: list[int] = []

    headed = ["chrome", f"--user-data-dir={profile}"]  # no --headless
    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(headed))
    monkeypatch.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkeypatch.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "sever.services.browser_broker.stop_process", lambda pid, **kw: stopped.append(pid) or Liveness.DEAD
    )

    with pytest.raises(RuntimeError, match="busy"):
        prepare_browser_profile_dir(
            profile,
            logging.getLogger("test"),
            redis_client=_SyncRedis(b"my-job:abc"),
            owner_hint="my-job",
        )

    assert stopped == []
    assert (profile / "SingletonLock").exists()


def test_prepare_never_reaps_when_owner_lease_is_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live broker lease means the browser controller owns the profile."""
    profile = _profile(tmp_path)
    stopped: list[int] = []

    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(_headless_cmdline(profile)))
    monkeypatch.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkeypatch.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "sever.services.browser_broker.stop_process", lambda pid, **kw: stopped.append(pid) or Liveness.DEAD
    )

    with pytest.raises(RuntimeError, match="busy"):
        prepare_browser_profile_dir(
            profile,
            logging.getLogger("test"),
            redis_client=_SyncRedis(b"my-job:abc", lease=b"token-123"),
            owner_hint="my-job",
        )

    assert stopped == []


def test_prepare_never_reaps_without_own_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No reservation (or unreadable one) proves nothing: never kill."""
    profile = _profile(tmp_path)
    stopped: list[int] = []

    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(_headless_cmdline(profile)))
    monkeypatch.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkeypatch.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "sever.services.browser_broker.stop_process", lambda pid, **kw: stopped.append(pid) or Liveness.DEAD
    )

    with pytest.raises(RuntimeError, match="busy"):
        prepare_browser_profile_dir(profile, logging.getLogger("test"))

    assert stopped == []


def test_prepare_never_reaps_when_foreign_reservation_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = _profile(tmp_path)
    stopped: list[int] = []

    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(_headless_cmdline(profile)))
    monkeypatch.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkeypatch.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "sever.services.browser_broker.stop_process", lambda pid, **kw: stopped.append(pid) or Liveness.DEAD
    )

    with pytest.raises(RuntimeError, match="busy"):
        prepare_browser_profile_dir(
            profile,
            logging.getLogger("test"),
            redis_client=_SyncRedis(b"other-job:abc"),
            owner_hint="my-job",
        )

    assert stopped == []
    assert (profile / "SingletonLock").exists()


def test_prepare_raises_when_owner_cannot_be_stopped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    profile = _profile(tmp_path)
    monkeypatch.setattr("psutil.Process", lambda pid: _fake_proc(_headless_cmdline(profile)))
    monkeypatch.setattr(base_agent, "_singleton_lock_pid", lambda path: 424242)
    monkeypatch.setattr(base_agent, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "sever.services.browser_broker.stop_process", lambda pid, **kw: Liveness.UNKNOWN
    )

    with pytest.raises(RuntimeError, match="busy"):
        prepare_browser_profile_dir(
            profile,
            logging.getLogger("test"),
            redis_client=_SyncRedis(b"my-job:abc"),
            owner_hint="my-job",
        )

    assert (profile / "SingletonLock").exists()


# --- B2: no direct kill on the upload path -----------------------------------

def test_base_agent_has_no_direct_process_kill() -> None:
    source = Path(base_agent.__file__).read_text(encoding="utf-8")
    assert ".kill()" not in source
    assert ".terminate()" not in source


# --- B3: start timeout raises, cleans up, never launches a second Chrome -----

@pytest.mark.asyncio
async def test_ensure_browser_open_timeout_raises_and_closes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis = _FakeRedis()
    clock = _Clock(30.0)
    events: list[str] = []

    async def fake_sleep(seconds: float) -> None:
        clock.advance(seconds)

    async def fake_close(self, profile_id: str, *, keep_alive: bool = False) -> None:
        events.append(f"close:{profile_id}:{keep_alive}")

    def fake_reap(path, log) -> bool:
        events.append("reap")
        return True

    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: False)
    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(UploadQueueWorker, "_close_browser_profile", fake_close)
    monkeypatch.setattr("sever.upload_queue.base_agent.reap_profile_owner", fake_reap)
    monkeypatch.setattr(
        "sever.upload_queue.base_agent.cleanup_browser_profile_locks", lambda path: None
    )
    worker = UploadQueueWorker(redis=redis, upload_queue_base=tmp_path / "uq")

    with pytest.raises(BrowserStartTimeout) as excinfo:
        await worker._ensure_browser_open(
            "fb-main", str(tmp_path / "fb-main"), 40435, "https://www.facebook.com", platform="facebook"
        )

    # Reap BEFORE releasing the reservation, so nobody can grab the profile in
    # between; the error is honest (not disguised as "profile busy").
    assert events == ["reap", "close:fb-main:False"]
    assert "did not start" in str(excinfo.value)
    assert "profile busy" not in str(excinfo.value).lower()
    commands = await redis.lrange("sv2:browser-controller:commands", 0, -1)
    assert len(commands) == 1, "exactly one open command, no relaunch"


@pytest.mark.asyncio
async def test_process_entry_start_timeout_never_runs_uploader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """B3: the uploader (which would launch its own Chrome) must never run
    after a start timeout; the entry goes to failed with an A2 backoff and the
    reservation is really released."""
    import sever.upload_queue.worker as worker_module

    redis = _FakeRedis()
    base = tmp_path / "upload_queue"
    entry_dir = base / "channel-1" / "pending" / "job-1_final"
    entry_dir.mkdir(parents=True)
    (entry_dir / "video.mp4").write_bytes(b"video")
    (entry_dir / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-1",
                "channel_id": "channel-1",
                "platform": "facebook",
                "browser_profile_id": "fb-main",
                "parent_profile_id": "fb-main",
                "profile_path": str(tmp_path / "profiles" / "fb-main"),
                "video_path": str(entry_dir / "video.mp4"),
            }
        ),
        encoding="utf-8",
    )
    uploads: list[dict] = []

    async def fake_upload(manifest: dict) -> dict:
        uploads.append(manifest)
        return {"ok": True}

    clock = _Clock(30.0)

    async def fake_sleep(seconds: float) -> None:
        clock.advance(seconds)

    monkeypatch.setattr("sever.upload_queue.worker._check_port", lambda port: False)
    monkeypatch.setattr("sever.upload_queue.worker.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(
        worker_module, "_resolve_facebook_profile_path", lambda parent_id: str(tmp_path / "profiles" / parent_id)
    )
    monkeypatch.setattr(
        worker_module, "browser_profile_devtools_port", lambda profile_id: 40435
    )
    monkeypatch.setattr(
        "sever.upload_queue.base_agent.reap_profile_owner", lambda path, log: True
    )
    monkeypatch.setattr(
        "sever.upload_queue.base_agent.cleanup_browser_profile_locks", lambda path: None
    )
    worker = UploadQueueWorker(redis=redis, upload_queue_base=base, uploader=fake_upload)

    processed = await worker.process_once()

    assert processed == 1
    assert uploads == [], "a second Chrome must not be launched after the timeout"
    # `_close_browser_profile` was NOT mocked: the reservation is really gone.
    assert await redis.get(f"sv2:profiles:browser:fb-main:reserved_by") is None
    failed_dir = base / "channel-1" / "failed" / "job-1_final"
    failed = json.loads((failed_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "did not start on port" in str(failed.get("last_error") or "").lower()
    assert "profile busy" not in str(failed.get("last_error") or "").lower()
    assert failed.get("next_attempt_at"), "timeout must back off, not retry immediately"
