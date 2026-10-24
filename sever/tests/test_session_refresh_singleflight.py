"""Regression: two controller processes must never run the session sweep twice.

Prod trace (2026-10-24): the controller restarted at 18:36 and 19:03, and each
start fired a full refresh; the Facebook profile was refreshed at 19:04, 19:06
and 19:08 — three fresh Chromium logins from the server IP, which Facebook
reported to the owner's phone as login requests.

The loop reads the marker and writes it only after the sweep finishes, so two
loops starting together both see "never ran" and both sweep. The fix needs a
single-flight claim taken *before* the sweep.
"""

import asyncio

from sever.browser_controller.worker import BrowserControllerWorker


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str, *args, **kwargs):
        if kwargs.get("nx") and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key: str):
        return 1 if self.store.pop(key, None) is not None else 0


def test_two_controllers_run_only_one_refresh_sweep(monkeypatch) -> None:
    import sever.browser_controller.worker as bcw

    monkeypatch.setenv("SEVER_SESSION_REFRESH_ENABLED", "true")

    calls: list[int] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_refresh():
        calls.append(1)
        if len(calls) >= 2:
            entered.set()
        await release.wait()
        return {}

    monkeypatch.setattr(
        "sever.services.browser_profile_sessions.refresh_all_browser_profiles",
        fake_refresh,
    )

    real_asyncio = asyncio

    class _FastAsyncio:
        def __getattr__(self, name):
            return getattr(real_asyncio, name)

        @staticmethod
        async def sleep(_delay):
            await real_asyncio.sleep(0)

    monkeypatch.setattr(bcw, "asyncio", _FastAsyncio())

    async def scenario():
        redis = _FakeRedis()
        first = BrowserControllerWorker(redis=redis, worker_id="c1")
        second = BrowserControllerWorker(redis=redis, worker_id="c2")
        first._running = True
        second._running = True
        tasks = [
            asyncio.create_task(first._periodic_session_refresh_loop()),
            asyncio.create_task(second._periodic_session_refresh_loop()),
        ]
        both_entered = False
        try:
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            both_entered = True
        except asyncio.TimeoutError:
            both_entered = False
        finally:
            first._running = False
            second._running = False
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return both_entered, len(calls)

    both_entered, sweep_count = asyncio.run(scenario())

    assert both_entered is False, "a second controller started a concurrent sweep"
    assert sweep_count == 1, f"expected one sweep, got {sweep_count}"


def test_refresh_loop_does_nothing_when_disabled(monkeypatch) -> None:
    """The scheduled refresh is off by default: it is a fresh server login."""
    import sever.browser_controller.worker as bcw

    monkeypatch.delenv("SEVER_SESSION_REFRESH_ENABLED", raising=False)
    calls: list[int] = []

    async def fake_refresh():
        calls.append(1)
        return {}

    monkeypatch.setattr(
        "sever.services.browser_profile_sessions.refresh_all_browser_profiles",
        fake_refresh,
    )
    worker = bcw.BrowserControllerWorker(redis=_FakeRedis(), worker_id="c1")
    worker._running = True
    asyncio.run(asyncio.wait_for(worker._periodic_session_refresh_loop(), timeout=2))
    assert calls == []
