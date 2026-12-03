"""Singleton worker constraint enforcement.

Defends the invariant that worker types flagged ``singleton=True`` (notably
``publish``) only ever run as a single instance — even when callers request
larger scales via the API, when the Redis control hash carries a stale
``desired_scale > 1`` from before the constraint existed, or when an
external caller invokes ``ProcessWorkerManager.reconcile`` directly.
"""

from __future__ import annotations

import pytest

from sever.control.reconciler import WorkerControlReconciler
from sever.control.registry import (
    SingletonScaleViolation,
    enforce_singleton_scale,
    get_worker_type_definition,
    is_singleton_worker,
)
from sever.tests.test_blackboard import _FakeRedis


# ---------------------------------------------------------------------------
# Registry-level invariant
# ---------------------------------------------------------------------------


def test_publish_worker_is_marked_singleton() -> None:
    """The publish worker must be flagged singleton to prevent double-uploads."""
    defn = get_worker_type_definition("publish")
    assert defn is not None
    assert defn.singleton is True
    assert defn.supports_scale is False


def test_non_singleton_workers_remain_scalable() -> None:
    for worker_name in ("translate", "tts", "stt", "overlay_chunk", "audio_chunk"):
        defn = get_worker_type_definition(worker_name)
        assert defn is not None
        assert defn.singleton is False


def test_is_singleton_worker_handles_unknown_names() -> None:
    assert is_singleton_worker("publish") is True
    assert is_singleton_worker("translate") is False
    assert is_singleton_worker("nonexistent_worker") is False


# ---------------------------------------------------------------------------
# enforce_singleton_scale helper
# ---------------------------------------------------------------------------


def test_enforce_singleton_scale_allows_zero_or_one() -> None:
    enforce_singleton_scale("publish", 0)
    enforce_singleton_scale("publish", 1)


def test_enforce_singleton_scale_rejects_above_one() -> None:
    with pytest.raises(SingletonScaleViolation) as excinfo:
        enforce_singleton_scale("publish", 2)
    assert excinfo.value.worker_name == "publish"
    assert excinfo.value.desired_scale == 2


def test_enforce_singleton_scale_ignores_non_singleton_workers() -> None:
    # Non-singleton workers must accept any non-negative scale here; the
    # broader desired_scale validator runs elsewhere.
    enforce_singleton_scale("translate", 5)
    enforce_singleton_scale("tts", 10)


# ---------------------------------------------------------------------------
# Reconciler.write_control_state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_control_state_rejects_publish_scale_above_one() -> None:
    redis = _FakeRedis()
    reconciler = WorkerControlReconciler(redis)

    with pytest.raises(SingletonScaleViolation):
        await reconciler.write_control_state(
            "publish", desired_state="running", desired_scale=3
        )

    # The control hash must remain untouched after a rejected write.
    raw = await redis.hgetall("sv2:worker-control:publish")
    assert raw == {}


@pytest.mark.asyncio
async def test_write_control_state_accepts_publish_scale_one() -> None:
    redis = _FakeRedis()
    reconciler = WorkerControlReconciler(redis)

    state = await reconciler.write_control_state(
        "publish", desired_state="running", desired_scale=1
    )

    assert state.desired_scale == 1
    assert state.desired_state == "running"


# ---------------------------------------------------------------------------
# build_desired_scale_map clamps stale Redis state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_desired_scale_map_clamps_stale_singleton_above_one() -> None:
    """A control hash carrying desired_scale=4 (legacy) must be clamped to 1."""
    redis = _FakeRedis()
    await redis.hset(
        "sv2:worker-control:publish",
        mapping={
            "worker_name": "publish",
            "desired_state": "running",
            "desired_scale": "4",
            "updated_at": "legacy",
        },
    )
    reconciler = WorkerControlReconciler(redis)

    desired_map = await reconciler.build_desired_scale_map()

    assert desired_map["publish"] == 1


@pytest.mark.asyncio
async def test_build_desired_scale_map_keeps_non_singleton_scales_as_is() -> None:
    redis = _FakeRedis()
    await redis.hset(
        "sv2:worker-control:translate",
        mapping={
            "worker_name": "translate",
            "desired_state": "running",
            "desired_scale": "5",
            "updated_at": "now",
        },
    )
    reconciler = WorkerControlReconciler(redis)

    desired_map = await reconciler.build_desired_scale_map()

    assert desired_map["translate"] == 5


@pytest.mark.asyncio
async def test_build_desired_scale_map_honours_stopped_state_for_singleton() -> None:
    redis = _FakeRedis()
    await redis.hset(
        "sv2:worker-control:publish",
        mapping={
            "worker_name": "publish",
            "desired_state": "stopped",
            "desired_scale": "1",
            "updated_at": "now",
        },
    )
    reconciler = WorkerControlReconciler(redis)

    desired_map = await reconciler.build_desired_scale_map()

    assert desired_map["publish"] == 0


# ---------------------------------------------------------------------------
# ProcessWorkerManager.reconcile clamp (defence-in-depth)
# ---------------------------------------------------------------------------


def test_process_manager_reconcile_clamps_singleton_to_one() -> None:
    from sever.control.process_manager import ProcessWorkerManager

    started: list[str] = []
    stopped: list[str] = []

    pm = ProcessWorkerManager.__new__(ProcessWorkerManager)
    pm._workers = {}
    pm._terminal_processes = []
    pm._terminal_identifiers = set()
    pm._reap_dead = lambda name: None
    pm._kill_terminating = lambda name: None
    pm._external_worker_processes = lambda name: []
    pm.start_worker = lambda name: started.append(name) or pm._workers.setdefault(name, []).append(object())
    pm.stop_one = lambda name: bool(stopped.append(name) or pm._workers.get(name, []).pop()) if pm._workers.get(name) else False

    result = pm.reconcile("publish", desired_scale=4)

    assert result["actual_scale"] == 1
    assert result["desired_scale"] == 1
    assert started == ["publish"]
    assert stopped == []


def test_process_manager_reconcile_does_not_clamp_non_singleton() -> None:
    from sever.control.process_manager import ProcessWorkerManager

    started: list[str] = []

    pm = ProcessWorkerManager.__new__(ProcessWorkerManager)
    pm._workers = {}
    pm._terminal_processes = []
    pm._terminal_identifiers = set()
    pm._reap_dead = lambda name: None
    pm._kill_terminating = lambda name: None
    pm._external_worker_processes = lambda name: []
    pm.start_worker = lambda name: started.append(name) or pm._workers.setdefault(name, []).append(object())
    pm.stop_one = lambda name: False

    result = pm.reconcile("translate", desired_scale=3)

    assert result["actual_scale"] == 3
    assert result["desired_scale"] == 3
    assert started == ["translate"] * 3


def test_process_manager_reconcile_prefers_stopping_external_worker_first() -> None:
    from sever.control.process_manager import ProcessWorkerManager

    stopped_external: list[str] = []
    stopped_managed: list[str] = []

    pm = ProcessWorkerManager.__new__(ProcessWorkerManager)
    pm._workers = {"publish": [object()]}  # 1 managed
    pm._terminal_processes = []
    pm._terminal_identifiers = set()
    pm._reap_dead = lambda name: None
    pm._kill_terminating = lambda name: None
    pm._actual_worker_process_count = lambda name: 2  # 1 managed + 1 external = 2
    pm._stop_external_worker = lambda name: bool(stopped_external.append(name) or True)
    pm.stop_one = lambda name: bool(stopped_managed.append(name) or True)

    pm.reconcile("publish", desired_scale=1)

    assert stopped_external == ["publish"]
    assert stopped_managed == []


def test_process_manager_external_worker_processes_ignores_grep_and_bash(monkeypatch) -> None:
    from unittest.mock import MagicMock
    import psutil
    from sever.control.process_manager import ProcessWorkerManager

    fake_procs = [
        MagicMock(pid=101, info={"cmdline": ["/bin/bash", "-c", "grep -rn worker recovery"], "status": psutil.STATUS_RUNNING}),
        MagicMock(pid=102, info={"cmdline": ["grep", "-m", "sever.runtime", "worker", "recovery"], "status": psutil.STATUS_RUNNING}),
        MagicMock(pid=103, info={"cmdline": ["/usr/bin/python3", "-m", "sever.runtime", "worker", "recovery"], "status": psutil.STATUS_RUNNING}),
        MagicMock(pid=104, info={"cmdline": ["/usr/bin/python3", "-m", "sever.runtime", "worker", "tts"], "status": psutil.STATUS_RUNNING}),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: fake_procs)

    pm = ProcessWorkerManager.__new__(ProcessWorkerManager)
    import os
    pm._project_root = os.getcwd()
    for proc in fake_procs:
        proc.info["cwd"] = os.getcwd()
    matches = pm._external_worker_processes("recovery")
    pids = [m.pid for m in matches]

    assert pids == [103]


# ---------------------------------------------------------------------------
# API service surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_worker_scale_detail_payload_or_error_returns_400_for_singleton_above_one() -> None:
    from sever.api.services.system import build_worker_scale_detail_payload_or_error
    from fastapi import HTTPException

    redis = _FakeRedis()
    with pytest.raises(HTTPException) as excinfo:
        await build_worker_scale_detail_payload_or_error(
            "publish", desired_scale=3, redis=redis, runtime_manager=None
        )
    assert excinfo.value.status_code == 400
    assert "singleton" in excinfo.value.detail.lower()


def test_worker_start_target_clamps_singleton_to_one_with_stale_hash() -> None:
    from sever.api.services.system import worker_start_target

    desired_state, desired_scale = worker_start_target(
        {"desired_scale": "5"}, worker_name="publish"
    )
    assert desired_state == "running"
    assert desired_scale == 1


def test_worker_start_target_keeps_non_singleton_scale() -> None:
    from sever.api.services.system import worker_start_target

    desired_state, desired_scale = worker_start_target(
        {"desired_scale": "5"}, worker_name="translate"
    )
    assert desired_state == "running"
    assert desired_scale == 5


def test_worker_start_target_backward_compat_no_worker_name() -> None:
    """Pre-existing tests call worker_start_target without worker_name."""
    from sever.api.services.system import worker_start_target

    assert worker_start_target({}) == ("running", 1)
    assert worker_start_target({"desired_scale": "3"}) == ("running", 3)
