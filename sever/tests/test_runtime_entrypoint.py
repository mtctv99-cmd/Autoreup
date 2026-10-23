from __future__ import annotations

import pytest

from sever.config.static import get_redis_url, get_runtime_log_level
from sever.control.reconciler import (
    WorkerControlReconciler,
    build_worker_control_fields,
    parse_desired_scale,
    parse_desired_state,
)
from sever.runtime import SupervisorLoop, reconcile_from_control_state, run_stack, run_supervisor
from sever.tests.test_blackboard import _FakeRedis


def test_supervisor_loop_rejects_invalid_interval() -> None:
    with pytest.raises(ValueError, match="supervisor interval must be a finite value > 0"):
        SupervisorLoop(interval_seconds=float("nan"))


def test_supervisor_loop_rejects_bool_interval() -> None:
    with pytest.raises(ValueError, match="supervisor interval must be a finite value > 0"):
        SupervisorLoop(interval_seconds=True)  # type: ignore[arg-type]


def test_supervisor_loop_rejects_non_numeric_interval() -> None:
    with pytest.raises(ValueError, match="supervisor interval must be a finite value > 0"):
        SupervisorLoop(interval_seconds="5")  # type: ignore[arg-type]


class _RecordingRuntimeManager:
    def __init__(self) -> None:
        self.desired_map: dict[str, int] | None = None

    async def reconcile(self, worker_name: str, desired_scale: int):
        return {"worker_name": worker_name, "actual_scale": desired_scale, "desired_scale": desired_scale}

    async def reconcile_all(self, desired_map: dict[str, int]):
        self.desired_map = desired_map
        return [{"worker_name": key, "actual_scale": value, "desired_scale": value} for key, value in desired_map.items()]


@pytest.mark.asyncio
async def test_reconcile_from_control_state_seeds_missing_default_control_state() -> None:
    redis = _FakeRedis()
    await redis.hset("sv2:worker-control:stt", mapping={"desired_state": "running", "desired_scale": "2"})
    manager = _RecordingRuntimeManager()

    results = await reconcile_from_control_state(manager, redis)

    assert manager.desired_map is not None
    assert manager.desired_map["stt"] == 2
    assert manager.desired_map["translate"] == 10
    assert any(item["worker_name"] == "stt" and item["desired_scale"] == 2 for item in results)
    seeded = await redis.hgetall("sv2:worker-control:translate")
    assert seeded[b"desired_state"] == b"running"
    assert seeded[b"desired_scale"] == b"10"
    assert seeded[b"worker_name"] == b"translate"
    assert seeded[b"updated_at"]


@pytest.mark.asyncio
async def test_reconcile_from_control_state_rejects_invalid_desired_scale() -> None:
    redis = _FakeRedis()
    await redis.hset("sv2:worker-control:stt", mapping={"desired_scale": "invalid"})
    manager = _RecordingRuntimeManager()

    with pytest.raises(ValueError):
        await reconcile_from_control_state(manager, redis)

    assert manager.desired_map is None


def test_parse_desired_scale_rejects_float_values() -> None:
    with pytest.raises(ValueError, match="Invalid desired_scale for worker stt"):
        parse_desired_scale(1.5, worker_name="stt")


def test_parse_desired_scale_rejects_integral_float_values() -> None:
    with pytest.raises(ValueError, match="Invalid desired_scale for worker stt"):
        parse_desired_scale(1.0, worker_name="stt")


def test_parse_desired_scale_rejects_bytes_values() -> None:
    with pytest.raises(ValueError, match="Invalid desired_scale for worker stt"):
        parse_desired_scale(b"1", worker_name="stt")



@pytest.mark.asyncio
async def test_reconcile_from_control_state_rejects_float_desired_scale() -> None:
    redis = _FakeRedis()
    await redis.hset("sv2:worker-control:stt", mapping={"desired_scale": "1.5"})
    manager = _RecordingRuntimeManager()

    with pytest.raises(ValueError, match="Invalid desired_scale for worker stt"):
        await reconcile_from_control_state(manager, redis)

    assert manager.desired_map is None


@pytest.mark.asyncio
async def test_reconcile_from_control_state_honors_stopped_state_as_zero_scale() -> None:
    redis = _FakeRedis()
    await redis.hset("sv2:worker-control:stt", mapping={"desired_state": "stopped", "desired_scale": "2"})
    manager = _RecordingRuntimeManager()

    results = await reconcile_from_control_state(manager, redis)

    assert manager.desired_map is not None
    assert manager.desired_map["stt"] == 0
    assert any(item["worker_name"] == "stt" and item["desired_scale"] == 0 for item in results)


@pytest.mark.asyncio
async def test_reconcile_once_honors_stopped_state_as_zero_scale() -> None:
    redis = _FakeRedis()
    await redis.hset("sv2:worker-control:stt", mapping={"desired_state": "stopped", "desired_scale": "2"})
    manager = _RecordingRuntimeManager()

    result = await WorkerControlReconciler(redis, manager).reconcile_once("stt")

    assert result["actual_scale"] == 0
    assert result["desired_scale"] == 0


@pytest.mark.asyncio
async def test_write_control_state_rejects_blank_desired_state() -> None:
    redis = _FakeRedis()
    reconciler = WorkerControlReconciler(redis)

    with pytest.raises(ValueError, match="Invalid desired_state for worker stt"):
        await reconciler.write_control_state("stt", desired_state="   ", desired_scale=1)

    assert await redis.hgetall("sv2:worker-control:stt") == {}


def test_parse_desired_state_rejects_non_string_values() -> None:
    with pytest.raises(ValueError, match="Invalid desired_state for worker stt"):
        parse_desired_state(1, worker_name="stt")


def test_build_worker_control_fields_rejects_non_string_desired_state() -> None:
    with pytest.raises(ValueError, match="Invalid desired_state for worker stt"):
        build_worker_control_fields(
            "stt",
            desired_state=1,  # type: ignore[arg-type]
            desired_scale=1,
            updated_at="now",
        )


def test_parse_desired_state_uses_validated_default() -> None:
    with pytest.raises(ValueError, match="Invalid desired_state for worker stt"):
        parse_desired_state(None, worker_name="stt", default="invalid")


@pytest.mark.asyncio
async def test_reconcile_from_control_state_rejects_negative_desired_scale() -> None:
    redis = _FakeRedis()
    await redis.hset("sv2:worker-control:stt", mapping={"desired_scale": "-1"})
    manager = _RecordingRuntimeManager()

    with pytest.raises(ValueError, match="Invalid desired_scale for worker stt"):
        await reconcile_from_control_state(manager, redis)

    assert manager.desired_map is None


@pytest.mark.asyncio
async def test_run_supervisor_rejects_non_finite_interval_before_initializing_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected_initialize_runtime(**kwargs):
        raise AssertionError("runtime should not initialize for invalid supervisor interval")

    monkeypatch.setattr("sever.runtime.initialize_runtime", _unexpected_initialize_runtime)

    with pytest.raises(ValueError, match="supervisor interval must be a finite value > 0"):
        await run_supervisor(interval_seconds=float("nan"), once=True)


@pytest.mark.asyncio
async def test_run_supervisor_rejects_non_positive_interval_before_initializing_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected_initialize_runtime(**kwargs):
        raise AssertionError("runtime should not initialize for invalid supervisor interval")

    monkeypatch.setattr("sever.runtime.initialize_runtime", _unexpected_initialize_runtime)

    with pytest.raises(ValueError, match="supervisor interval must be a finite value > 0"):
        await run_supervisor(interval_seconds=0, once=True)


@pytest.mark.asyncio
async def test_run_stack_rejects_non_positive_interval_before_starting_api(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _unexpected_run_api(**kwargs):
        raise AssertionError("api should not start for invalid supervisor interval")

    monkeypatch.setattr("sever.runtime.run_api", _unexpected_run_api)

    with pytest.raises(ValueError, match="supervisor interval must be a finite value > 0"):
        await run_stack(interval_seconds=0)


@pytest.mark.asyncio
async def test_run_supervisor_uses_shared_redis_url_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    async def _fake_initialize_runtime(*, redis_url: str | None = None, **kwargs):
        calls["redis_url"] = redis_url

        class _RuntimeManager:
            async def reconcile_all(self, desired_map):
                calls["desired_map"] = desired_map
                return []

            async def shutdown(self) -> None:
                calls["runtime_shutdown"] = True

        class _Redis(_FakeRedis):
            async def aclose(self) -> None:
                calls["redis_closed"] = True

        return _Redis(), object(), _RuntimeManager()

    monkeypatch.setenv("REDIS_URL", "redis://shared-authority:6380/4")
    monkeypatch.setattr("sever.runtime.initialize_runtime", _fake_initialize_runtime)

    await run_supervisor(once=True)

    assert calls["redis_url"] == "redis://shared-authority:6380/4"
    assert calls["runtime_shutdown"] is True
    assert calls["redis_closed"] is True


def test_get_redis_url_includes_redis_db_when_url_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    monkeypatch.setenv("REDIS_HOST", "redis.local")
    monkeypatch.setenv("REDIS_PORT", "6380")
    monkeypatch.setenv("REDIS_DB", "2")

    assert get_redis_url() == "redis://redis.local:6380/2"


def test_get_runtime_log_level_reads_current_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    assert get_runtime_log_level() == "DEBUG"


def test_get_runtime_log_level_defaults_to_info(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    assert get_runtime_log_level() == "INFO"


def test_runtime_supervisor_defaults_are_declared_entrypoint_defaults_not_config_authority() -> None:
    import inspect

    assert inspect.signature(SupervisorLoop).parameters["interval_seconds"].default == 5.0
    assert inspect.signature(run_supervisor).parameters["interval_seconds"].default == 5.0
    assert inspect.signature(run_stack).parameters["interval_seconds"].default == 5.0
    assert inspect.signature(run_supervisor).parameters["redis_url"].default is None


@pytest.mark.asyncio
async def test_run_api_disables_noisy_uvicorn_access_log(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever import runtime as runtime_module

    captured: dict[str, object] = {}

    class _Config:
        def __init__(self, app, **kwargs):
            captured["app"] = app
            captured.update(kwargs)

    class _Server:
        def __init__(self, config):
            captured["server_config"] = config

        async def serve(self) -> None:
            captured["served"] = True

    monkeypatch.setattr(runtime_module.uvicorn, "Config", _Config)
    monkeypatch.setattr(runtime_module.uvicorn, "Server", _Server)

    await runtime_module.run_api(host="127.0.0.1", port=9000)

    assert captured["access_log"] is False
    assert captured["log_level"] == "warning"
    assert captured["served"] is True


def test_main_uses_shared_log_level_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever import runtime as runtime_module

    captured: dict[str, object] = {}

    class _Args:
        mode = "api"
        host = "127.0.0.1"
        port = 8001
        interval = 5.0
        once = False
        log_dir = "logs"

    class _Parser:
        def add_argument(self, *args, **kwargs) -> None:
            return None

        def parse_args(self) -> _Args:
            return _Args()

        def parse_known_args(self) -> tuple[_Args, list[str]]:
            return _Args(), []

    monkeypatch.setattr(runtime_module.argparse, "ArgumentParser", lambda **kwargs: _Parser())
    monkeypatch.setattr(runtime_module, "get_runtime_log_level", lambda: "WARNING")
    monkeypatch.setattr(runtime_module, "_setup_logging", lambda log_dir, **kwargs: captured.update({"log_dir": log_dir, **kwargs}))
    monkeypatch.setattr(runtime_module.asyncio, "run", lambda coroutine: captured.setdefault("coroutine_type", type(coroutine).__name__))
    monkeypatch.setattr(runtime_module, "run_api", lambda **kwargs: object())

    runtime_module.main()

    assert captured["log_dir"] == "logs"
    assert captured["coroutine_type"] == "object"
    if hasattr(runtime_module.run_api, "close"):
        runtime_module.run_api.close()
