from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from sever.core.keys import browser_controller_commands_key, browser_profile_key
from sever.services.browser_profile_sessions import browser_profile_devtools_port
from sever.tests.test_blackboard import _FakeRedis


class FakeProcess:
    def __init__(self, pid: int = 1234, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None):
        return self.returncode


def test_browser_controller_command_key() -> None:
    assert browser_controller_commands_key() == "sv2:browser-controller:commands"


def test_browser_controller_registered_as_control_worker() -> None:
    from sever.control.factory import build_worker_runtime
    from sever.control.registry import WORKER_TYPE_NAMES, get_worker_type_definition

    definition = get_worker_type_definition("browser_controller")

    assert "browser_controller" in WORKER_TYPE_NAMES
    assert definition is not None
    assert definition.category == "control"
    assert build_worker_runtime("browser_controller", _FakeRedis()).worker_name == "browser_controller"


def test_process_manager_launches_browser_with_profile_and_devtools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    launches: list[dict] = []
    process = FakeProcess(pid=4321)

    def fake_popen(args, **kwargs):
        launches.append({"args": args, "kwargs": kwargs})
        return process

    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", fake_popen)

    profile_path = tmp_path / "tt-main"
    (profile_path / "Default").mkdir(parents=True)
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    launched = manager.open_profile(
        profile_id="tt-main",
        profile_path=str(profile_path),
        open_url="https://www.tiktok.com/upload",
        devtools_port=45745,
    )

    assert launched.pid == 4321
    assert launches == [
        {
            "args": [
                "/usr/bin/chromium",
                f"--user-data-dir={tmp_path / 'tt-main'}",
                "--profile-directory=Default",
                "--no-profile-picker",
                "--remote-debugging-port=45745",
                "--remote-allow-origins=*",
                "--disable-dev-shm-usage",
                "--password-store=basic",
                "--no-first-run",
                "--new-window",
                "https://www.tiktok.com/upload",
            ],
            "kwargs": {"start_new_session": True},
        }
    ]


def test_process_manager_launches_browser_with_dev_shm_disabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Regression: on /dev/shm-exhausted hosts Chrome headed died at startup.

    The controller must pass --disable-dev-shm-usage (as the headless
    playwright path in browser_profile_sessions already does).
    """
    from sever.browser_controller.worker import BrowserProfileProcessManager

    launches: list[dict] = []
    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", lambda args, **kwargs: launches.append({"args": args, "kwargs": kwargs}) or FakeProcess(pid=1))

    profile_path = tmp_path / "tt-shm"
    (profile_path / "Default").mkdir(parents=True)
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    manager.open_profile("tt-shm", str(profile_path), "about:blank", 45747)

    assert "--disable-dev-shm-usage" in launches[0]["args"]


def test_process_manager_refuses_missing_profile_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    launches: list[dict] = []
    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", lambda args, **kwargs: launches.append({"args": args, "kwargs": kwargs}))

    missing = tmp_path / "missing-profile"
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()

    manager.open_profile("tt-main", str(missing), "https://www.tiktok.com/upload", 45745)

    assert missing.exists()
    assert (missing / "Default").exists() is False
    assert len(launches) == 1


def test_process_manager_sets_password_store_for_stable_cookie_storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    launches: list[dict] = []
    process = FakeProcess(pid=4321)
    profile_path = tmp_path / "tt-main"
    (profile_path / "Default").mkdir(parents=True)

    def fake_popen(args, **kwargs):
        launches.append({"args": args, "kwargs": kwargs})
        return process

    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", fake_popen)

    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    manager.open_profile("tt-main", str(profile_path), "https://www.tiktok.com/upload", 45745)

    assert "--password-store=basic" in launches[0]["args"]


def test_process_manager_reuses_alive_profile_process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    launches = 0
    process = FakeProcess(pid=4321)

    def fake_popen(args, **kwargs):
        nonlocal launches
        launches += 1
        return process

    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", fake_popen)

    profile_path = tmp_path / "tt-main"
    (profile_path / "Default").mkdir(parents=True)
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    first = manager.open_profile("tt-main", str(profile_path), "https://www.tiktok.com/upload", 45745)
    second = manager.open_profile("tt-main", str(profile_path), "https://www.tiktok.com/upload", 45745)

    assert first is second
    assert launches == 1


def test_process_manager_closes_one_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    processes = [FakeProcess(pid=4321), FakeProcess(pid=9876)]

    def fake_popen(args, **kwargs):
        return processes.pop(0)

    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", fake_popen)

    tt_path = tmp_path / "tt-main"
    fb_path = tmp_path / "fb-main"
    (tt_path / "Default").mkdir(parents=True)
    (fb_path / "Default").mkdir(parents=True)
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    first = manager.open_profile("tt-main", str(tt_path), "https://www.tiktok.com/upload", 45745)
    second = manager.open_profile("fb-main", str(fb_path), "https://www.facebook.com", 45746)

    assert manager.close_profile("tt-main") is True
    assert first.terminated is True
    assert second.terminated is False
    assert manager.close_profile("missing") is False


def test_process_manager_kills_profile_process_group_when_terminate_times_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from sever.browser_controller.worker import BrowserProfileProcessManager

    class StuckProcess(FakeProcess):
        def wait(self, timeout: float | None = None):
            raise subprocess.TimeoutExpired(cmd="chrome", timeout=timeout or 0)

    process = StuckProcess(pid=4321)
    killed_groups: list[tuple[int, int]] = []

    monkeypatch.setattr("sever.browser_controller.worker.shutil.which", lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    monkeypatch.setattr("sever.browser_controller.worker.subprocess.Popen", lambda args, **kwargs: process)
    monkeypatch.setattr(
        "sever.browser_controller.worker.os",
        SimpleNamespace(getpgid=lambda pid: pid + 100, killpg=lambda pgid, sig: killed_groups.append((pgid, sig))),
        raising=False,
    )

    profile_path = tmp_path / "fb-main"
    (profile_path / "Default").mkdir(parents=True)
    manager = BrowserProfileProcessManager()
    manager._browser_profiles_root = lambda: tmp_path.resolve()
    manager.open_profile("fb-main", str(profile_path), "https://www.facebook.com", 45746)

    assert manager.close_profile("fb-main") is True
    assert process.terminated is True
    assert killed_groups == [(4421, 9)]


@pytest.mark.asyncio
async def test_browser_controller_reserve_release_and_close_actions(tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    closed: list[str] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            return FakeProcess(pid=4321)

        def close_profile(self, profile_id):
            closed.append(profile_id)
            return True

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")

    await worker.handle_command({"action": "reserve", "profile_id": "fb-main", "reserved_by": "upload-job-1", "profile_path": str(tmp_path / "fb-main")})
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_state"] == b"reserved"
    assert state[b"browser_reserved_by"] == b"upload-job-1"
    assert state[b"profile_path"] == str(tmp_path / "fb-main").encode()

    await worker.handle_command({"action": "release", "profile_id": "fb-main", "reserved_by": "upload-job-1"})
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_state"] == b"closed"
    assert state[b"browser_reserved_by"] == b""

    await worker.handle_command({"action": "close", "profile_id": "fb-main"})
    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert closed == ["fb-main"]
    assert state[b"browser_state"] == b"closed"


@pytest.mark.asyncio
async def test_browser_controller_rejects_duplicate_reserve(tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()

    class Manager:
        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")

    await worker.handle_command({"action": "reserve", "profile_id": "fb-main", "reserved_by": "upload-job-1", "profile_path": str(tmp_path / "fb-main")})
    await worker.handle_command({"action": "reserve", "profile_id": "fb-main", "reserved_by": "upload-job-2", "profile_path": str(tmp_path / "fb-main")})

    state = await redis.hgetall(browser_profile_key("fb-main"))
    assert state[b"browser_state"] == b"reserved"
    assert state[b"browser_reserved_by"] == b"upload-job-1"
    assert state[b"browser_reserve_error"] == b"profile busy"


@pytest.mark.asyncio
async def test_browser_controller_open_rejects_when_uploader_holds_reservation_key(tmp_path: Path) -> None:
    """_handle_open must refuse to launch when the upload lane holds
    ``sv2:profiles:browser:{id}:reserved_by`` — two Chromes on one
    user-data-dir corrupt the cookie DB."""
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    opened: list[str] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            opened.append(profile_id)
            return FakeProcess(pid=4321)

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")
    await redis.set(f"{browser_profile_key('tt-main')}:reserved_by", "job-1:abcd1234", nx=False)

    await worker.handle_command(
        {
            "command_id": "cmd-1",
            "action": "open",
            "profile_id": "tt-main",
            "platform": "tiktok",
            "profile_path": str(tmp_path / "tt-main"),
            "open_url": "https://www.tiktok.com/upload",
            "devtools_port": 45745,
        }
    )

    assert opened == []  # nothing launched
    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert state[b"browser_state"] == b"busy"
    assert b"job-1:abcd1234" in state[b"browser_reserve_error"]


@pytest.mark.asyncio
async def test_browser_controller_open_rejects_when_hash_reports_reserved(tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    opened: list[str] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            opened.append(profile_id)
            return FakeProcess(pid=4321)

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")
    await redis.hset(browser_profile_key("tt-main"), mapping={"browser_reserved_by": "other-job", "browser_state": "reserved"})

    await worker.handle_command(
        {
            "command_id": "cmd-2",
            "action": "open",
            "profile_id": "tt-main",
            "platform": "tiktok",
            "profile_path": str(tmp_path / "tt-main"),
            "open_url": "https://www.tiktok.com/upload",
            "devtools_port": 45745,
        }
    )

    assert opened == []
    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert state[b"browser_state"] == b"busy"


@pytest.mark.asyncio
async def test_browser_controller_open_proceeds_when_profile_free(tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    opened: list[str] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            opened.append(profile_id)
            return FakeProcess(pid=4321)

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")

    await worker.handle_command(
        {
            "command_id": "cmd-3",
            "action": "open",
            "profile_id": "tt-main",
            "platform": "tiktok",
            "profile_path": str(tmp_path / "tt-main"),
            "open_url": "https://www.tiktok.com/upload",
            "devtools_port": 45745,
        }
    )

    assert opened == ["tt-main"]
    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert state[b"browser_state"] == b"running"


@pytest.mark.asyncio
async def test_browser_controller_open_command_writes_running_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    opened = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            opened.append((profile_id, profile_path, open_url, devtools_port))
            return FakeProcess(pid=4321)

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")
    command = {
        "command_id": "cmd-1",
        "action": "open",
        "profile_id": "tt-main",
        "platform": "tiktok",
        "profile_path": str(tmp_path / "tt-main"),
        "open_url": "https://www.tiktok.com/upload",
        "devtools_port": 45745,
    }

    await worker.handle_command(command)

    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert opened == [("tt-main", str(tmp_path / "tt-main"), "https://www.tiktok.com/upload", 45745)]
    assert state[b"browser_state"] == b"running"
    assert state[b"browser_pid"] == b"4321"
    assert state[b"browser_managed_by"] == b"browser_controller-test"
    assert state[b"browser_command_id"] == b"cmd-1"
    assert state[b"session_sync_state"] in {b"pending", b"synced", b"failed"}


@pytest.mark.asyncio
async def test_browser_controller_open_command_syncs_tiktok_session_to_linked_tts_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    updated_accounts: list[tuple[int, dict]] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            return FakeProcess(pid=4321)

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    monkeypatch.setattr(
        "sever.browser_controller.worker.read_tiktok_session_from_browser_profile",
        lambda profile_path, **kwargs: "sid-from-controller",
    )
    monkeypatch.setattr(
        "sever.browser_controller.worker.TikTokAccountDB.get",
        lambda account_id: {
            "id": account_id,
            "name": "TikTok Main",
            "data": {"browser_profile_id": "tt-main"},
            "status": "alive",
            "group_name": "tts_pool",
        },
    )
    monkeypatch.setattr(
        "sever.browser_controller.worker.TikTokAccountDB.update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
    )

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")
    await worker.handle_command(
        {
            "command_id": "cmd-1",
            "action": "open",
            "profile_id": "tt-main",
            "platform": "tiktok",
            "profile_path": str(tmp_path / "tt-main"),
            "open_url": "https://www.tiktok.com/upload",
            "devtools_port": browser_profile_devtools_port("tt-main"),
            "tts_profile_id": 42,
        }
    )

    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert state[b"session_sync_state"] == b"synced"
    assert updated_accounts == [(42, {"browser_profile_id": "tt-main", "sessionid": "sid-from-controller"})]


@pytest.mark.asyncio
async def test_browser_controller_polls_pending_tiktok_session_after_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    reads = iter([None, "sid-after-login"])
    sleeps = []
    updated_accounts: list[tuple[int, dict]] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            return FakeProcess(pid=4321)

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(
        "sever.browser_controller.worker.read_tiktok_session_from_browser_profile",
        lambda profile_path, **kwargs: next(reads),
    )
    monkeypatch.setattr("sever.browser_controller.worker.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(
        "sever.browser_controller.worker.TikTokAccountDB.get",
        lambda account_id: {
            "id": account_id,
            "name": "TikTok Main",
            "data": {"browser_profile_id": "tt-main"},
            "status": "alive",
            "group_name": "tts_pool",
        },
    )
    monkeypatch.setattr(
        "sever.browser_controller.worker.TikTokAccountDB.update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
    )

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")
    command = {
        "command_id": "cmd-1",
        "action": "open",
        "profile_id": "tt-main",
        "platform": "tiktok",
        "profile_path": str(tmp_path / "tt-main"),
        "open_url": "https://www.tiktok.com/upload",
        "devtools_port": browser_profile_devtools_port("tt-main"),
        "tts_profile_id": 42,
    }

    await worker.poll_tiktok_session_sync(command, attempts=2, interval_seconds=5)

    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert sleeps == [5]
    assert state[b"session_sync_state"] == b"synced"
    assert updated_accounts == [(42, {"browser_profile_id": "tt-main", "sessionid": "sid-after-login"})]


@pytest.mark.asyncio
async def test_browser_controller_open_command_records_failed_launch(tmp_path: Path) -> None:
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            raise RuntimeError("Không tìm thấy Chrome/Chromium")

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")

    await worker.handle_command(
        {
            "command_id": "cmd-1",
            "action": "open",
            "profile_id": "tt-main",
            "platform": "tiktok",
            "profile_path": str(tmp_path / "tt-main"),
            "open_url": "https://www.tiktok.com/upload",
            "devtools_port": 45745,
        }
    )

    state = await redis.hgetall(browser_profile_key("tt-main"))
    assert state[b"browser_state"] == b"failed"
    assert "Không tìm thấy Chrome/Chromium".encode() in state[b"browser_error"]


@pytest.mark.asyncio
async def test_browser_open_route_enqueues_controller_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever.api.routes import crud

    queued: list[dict] = []

    class Service:
        def get_browser_profile_record(self, profile_id):
            return {
                "id": profile_id,
                "name": "TikTok Main",
                "platform": "tiktok",
                "type": "upload",
                "config": {"profile_path": str(tmp_path / profile_id), "tts_profile_id": 42},
            }

    async def fake_enqueue(command):
        queued.append(command)

    monkeypatch.setattr(crud, "_admin_config_service", lambda: Service())
    monkeypatch.setattr(crud, "enqueue_browser_controller_command", fake_enqueue)
    monkeypatch.setattr(crud, "sync_tiktok_session_from_browser_profile", lambda profile: False)

    opened = await crud.open_browser_profile("tt-main")

    assert opened["success"] is True
    assert opened["data"]["browser_controller_requested"] is True
    assert queued[0]["action"] == "open"
    assert queued[0]["profile_id"] == "tt-main"
    assert queued[0]["open_url"] == "https://www.tiktok.com/upload"
    assert queued[0]["tts_profile_id"] == 42
    assert queued[0]["requested_by"] == "api"


@pytest.mark.asyncio
async def test_browser_controller_reserve_sets_ttl_on_reservation_key(tmp_path: Path) -> None:
    """P2: the reservation key must carry a TTL — a crashed controller must
    not brick a profile with an immortal lock."""
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()

    class Manager:
        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="bc-test")
    await worker.handle_command({"action": "reserve", "profile_id": "fb-main", "reserved_by": "upload-job-1", "profile_path": str(tmp_path / "fb-main")})

    reservation_key = f"{browser_profile_key('fb-main')}:reserved_by"
    assert await redis.get(reservation_key) == b"upload-job-1"
    assert await redis.ttl(reservation_key) > 0, "reservation key must have a TTL"


@pytest.mark.asyncio
async def test_browser_controller_release_refuses_foreign_reservation(tmp_path: Path) -> None:
    """P2: release must not delete a reservation key owned by another job."""
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()

    class Manager:
        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="bc-test")
    reservation_key = f"{browser_profile_key('fb-main')}:reserved_by"
    await redis.set(reservation_key, "upload-job-9:feedc0de", nx=False)
    await redis.hset(browser_profile_key("fb-main"), mapping={"browser_reserved_by": "upload-job-9"})

    # Wrong owner asks for release — key must survive
    await worker.handle_command({"action": "release", "profile_id": "fb-main", "reserved_by": "upload-job-1"})
    assert await redis.get(reservation_key) == b"upload-job-9:feedc0de"

    # Right owner releases — key cleared
    await worker.handle_command({"action": "release", "profile_id": "fb-main", "reserved_by": "upload-job-9"})
    assert await redis.get(reservation_key) is None


@pytest.mark.asyncio
async def test_page_id_commands_target_parent_profile(tmp_path: Path) -> None:
    """A Facebook page shares the login dir; controller must key by parent."""
    from sever.browser_controller.worker import BrowserControllerWorker

    redis = _FakeRedis()
    opened: list[str] = []
    closed: list[str] = []

    class Manager:
        def open_profile(self, profile_id, profile_path, open_url, devtools_port):
            opened.append(profile_id)
            return FakeProcess(pid=4321)

        def close_profile(self, profile_id):
            closed.append(profile_id)
            return True

        def close_all(self):
            pass

        def tracked_profiles(self):
            return []

    worker = BrowserControllerWorker(redis=redis, manager=Manager(), worker_id="browser_controller-test")
    await redis.hset(
        browser_profile_key("fb-page"),
        mapping={"profile_path": str(tmp_path / "fb-login")},
    )

    await worker.handle_command(
        {
            "command_id": "cmd-page",
            "action": "open",
            "profile_id": "fb-page",
            "platform": "facebook",
            "profile_path": str(tmp_path / "fb-login"),
            "open_url": "https://www.facebook.com/news.page",
            "devtools_port": 47539,
        }
    )
    assert opened == ["fb-login"]

    await worker.handle_command({"action": "close", "profile_id": "fb-page"})
    assert closed == ["fb-login"]


def test_ensure_display_env_replaces_dead_display(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.browser_controller.worker import _ensure_display_env

    fake_env = {"DISPLAY": ":10.0", "XAUTHORITY": "/tmp/xauth"}
    fake_path = SimpleNamespace(exists=lambda p: p in {"/tmp/.X11-unix/X1", "/tmp/xauth"}, expanduser=lambda p: p)
    monkeypatch.setattr("os.environ", fake_env)
    monkeypatch.setattr("os.path", fake_path)
    _ensure_display_env()
    assert fake_env["DISPLAY"] == ":1"


@pytest.mark.parametrize("display", [None, "", "  "])
def test_ensure_display_env_discovers_missing_display(monkeypatch, display):
    from sever.browser_controller.worker import _ensure_display_env
    fake_env = {"XAUTHORITY": "/tmp/xauth"}
    if display is not None:
        fake_env["DISPLAY"] = display
    monkeypatch.setattr("os.environ", fake_env)
    monkeypatch.setattr("os.path", SimpleNamespace(exists=lambda p: p == "/tmp/.X11-unix/X1"))
    _ensure_display_env()
    assert fake_env["DISPLAY"] == ":1"
