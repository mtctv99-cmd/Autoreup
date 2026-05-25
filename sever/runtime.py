from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import signal
from contextlib import suppress
from numbers import Real

import redis.asyncio as aioredis
import uvicorn

from sever.api.app import initialize_runtime, shutdown_runtime
from sever.config.static import (
    get_redis_url,
    get_runtime_log_level,
    get_worker_signal_handlers_raw,
)
from sever.control.factory import build_worker_runtime
from sever.control.reconciler import WorkerControlReconciler

logger = logging.getLogger(__name__)


def _validate_supervisor_interval(interval_seconds: float) -> None:
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, Real)
        or not math.isfinite(interval_seconds)
        or interval_seconds <= 0
    ):
        raise ValueError("supervisor interval must be a finite value > 0")


class SupervisorLoop:
    def __init__(self, interval_seconds: float = 5.0) -> None:
        _validate_supervisor_interval(interval_seconds)
        self._interval_seconds = interval_seconds
        self._running = False

    async def run(self) -> None:
        self._running = True
        try:
            while self._running:
                await asyncio.sleep(self._interval_seconds)
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        self._running = False


async def reconcile_from_control_state(runtime_manager, redis) -> list[dict[str, int | str]]:
    return await WorkerControlReconciler(redis, runtime_manager).reconcile_all_control_state()


async def run_supervisor(*, interval_seconds: float = 5.0, once: bool = False, redis_url: str | None = None) -> None:
    _validate_supervisor_interval(interval_seconds)
    resolved_url = redis_url or get_redis_url()
    redis, _blackboard, runtime_manager = await initialize_runtime(redis_url=resolved_url)
    loop = SupervisorLoop(interval_seconds=interval_seconds)
    loop_task: asyncio.Task | None = None
    try:
        if once:
            results = await reconcile_from_control_state(runtime_manager, redis)
            logger.info("sever supervisor reconcile once: %s", results)
            return

        loop_task = asyncio.create_task(loop.run(), name="sv2-supervisor-loop")
        while True:
            results = await reconcile_from_control_state(runtime_manager, redis)
            logger.debug("sever supervisor reconcile tick: %s", results)
            await asyncio.sleep(interval_seconds)
    finally:
        await loop.stop()
        if loop_task is not None:
            loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await loop_task
        await runtime_manager.shutdown()
        await redis.aclose()


def build_api_server(*, host: str = "0.0.0.0", port: int = 8001) -> uvicorn.Server:
    config = uvicorn.Config(
        "sever.api.app:app",
        host=host,
        port=port,
        reload=False,
        access_log=False,
        log_level="warning",
    )
    return uvicorn.Server(config)


async def run_api(*, host: str = "0.0.0.0", port: int = 8001) -> None:
    server = build_api_server(host=host, port=port)
    await server.serve()


async def run_worker(worker_name: str, redis_url: str | None = None) -> None:
    resolved_url = redis_url or get_redis_url()
    redis = aioredis.from_url(resolved_url, decode_responses=False)
    from sever.core.blackboard import BlackboardClient
    blackboard = BlackboardClient(redis)
    worker_runtime = build_worker_runtime(worker_name, redis)
    logger.info("Starting single worker: %s (pid=%d)", worker_name, os.getpid())
    try:
        await worker_runtime.start()
    except asyncio.CancelledError:
        pass
    finally:
        await worker_runtime.stop()
        await redis.aclose()


async def run_stack(*, host: str = "0.0.0.0", port: int = 8001, interval_seconds: float = 5.0) -> None:
    _validate_supervisor_interval(interval_seconds)
    previous_worker_signal_setting = get_worker_signal_handlers_raw()
    os.environ["SEVER_WORKER_INSTALL_SIGNAL_HANDLERS"] = "false"
    server = build_api_server(host=host, port=port)
    supervisor_task = asyncio.create_task(
        run_supervisor(interval_seconds=interval_seconds),
        name="sv2-supervisor",
    )
    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        logger.info("sever stack shutdown requested")
        server.should_exit = True
        supervisor_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, _request_shutdown)

    try:
        await server.serve()
    finally:
        supervisor_task.cancel()
        with suppress(asyncio.CancelledError):
            await supervisor_task
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        if previous_worker_signal_setting is None:
            os.environ.pop("SEVER_WORKER_INSTALL_SIGNAL_HANDLERS", None)
        else:
            os.environ["SEVER_WORKER_INSTALL_SIGNAL_HANDLERS"] = previous_worker_signal_setting


def main() -> None:
    parser = argparse.ArgumentParser(description="Run sever runtime components")
    parser.add_argument("mode", choices=("api", "supervisor", "stack", "worker"), nargs="?", default="stack")
    parser.add_argument("worker_name", nargs="?", help="Name of the worker to run (only for 'worker' mode)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=get_runtime_log_level(),
        format="%(asctime)s %(levelname).1s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.mode == "api":
        asyncio.run(run_api(host=args.host, port=args.port))
    elif args.mode == "supervisor":
        asyncio.run(run_supervisor(interval_seconds=args.interval, once=args.once))
    elif args.mode == "worker":
        if not args.worker_name:
            parser.error("'worker' mode requires worker_name")
        asyncio.run(run_worker(args.worker_name))
    else:
        asyncio.run(run_stack(host=args.host, port=args.port, interval_seconds=args.interval))


if __name__ == "__main__":
    main()
