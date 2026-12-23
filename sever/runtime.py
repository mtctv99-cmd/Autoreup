from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import signal
import sys
from contextlib import suppress
from numbers import Real
from shutil import move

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
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, Real) or interval_seconds <= 0 or interval_seconds != interval_seconds:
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


async def _check_redis_connection(redis: aioredis.Redis, url: str) -> None:
    """Ping Redis at startup; exit with clear message on failure."""
    try:
        await redis.ping()
    except AttributeError:
        logger.debug("Redis ping not available (likely test mock) — skipping")
    except (aioredis.ConnectionError, OSError, Exception) as exc:
        safe_url = url.rsplit("://", 1)[0] + "://****@" + url.rsplit("@", 1)[-1] if "@" in url else url
        logger.critical("Redis not reachable at %s: %s", safe_url, exc)
        sys.exit(1)


async def run_supervisor(*, interval_seconds: float = 5.0, once: bool = False, redis_url: str | None = None) -> None:
    _validate_supervisor_interval(interval_seconds)
    resolved_url = redis_url or get_redis_url()
    redis, _blackboard, runtime_manager = await initialize_runtime(redis_url=resolved_url)
    await _check_redis_connection(redis, resolved_url)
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


def build_api_server(*, host: str = "0.0.0.0", port: int = 18001) -> uvicorn.Server:
    config = uvicorn.Config(
        "sever.api.app:app",
        host=host,
        port=port,
        reload=False,
        access_log=False,
        log_level="warning",
    )
    return uvicorn.Server(config)


async def run_api(*, host: str = "0.0.0.0", port: int = 18001) -> None:
    server = build_api_server(host=host, port=port)
    await server.serve()


async def run_worker(worker_name: str, redis_url: str | None = None) -> None:
    resolved_url = redis_url or get_redis_url()
    redis = aioredis.from_url(
        resolved_url,
        decode_responses=False,
        health_check_interval=30,
        retry_on_timeout=True,
        retry_on_error=[aioredis.ConnectionError, aioredis.TimeoutError],
    )
    await _check_redis_connection(redis, resolved_url)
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


async def run_stack(*, host: str = "0.0.0.0", port: int = 18001, interval_seconds: float = 5.0) -> None:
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


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that suppresses FileNotFoundError during rotation.

    Multiple processes sharing the same log directory (e.g. worker processes
    started by the supervisor) can race on log rotation — one process removes
    a backup file while another tries to rename it.  This handler silently
    recovers instead of crashing.
    """

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except FileNotFoundError:
            # Race with another process cleaning up backup files.
            # Re-open the log file and continue without rotating.
            self.mode = "a"
            self.stream = self._open()


def _setup_logging(log_dir: str = "logs") -> None:
    """Configure logging with both console and rotating file handler."""
    from sever.config.static import get_runtime_log_level
    log_level = get_runtime_log_level()

    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "sever_stack.log")

    file_handler = _SafeRotatingFileHandler(
        log_path, maxBytes=10_485_760, backupCount=5,
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname).1s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))

    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    console_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname).1s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S %z",
    ))

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run sever runtime components")
    parser.add_argument("mode", choices=("api", "supervisor", "stack", "worker"), nargs="?", default="stack")
    parser.add_argument("worker_name", nargs="?", help="Name of the worker to run (only for 'worker' mode)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18001)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    args, _ = parser.parse_known_args()
    log_dir = getattr(args, "log_dir", "logs")

    _setup_logging(log_dir)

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
