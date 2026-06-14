"""FastAPI application entry point for sever API.

Provides dependency injection for Redis and BlackboardClient,
includes all route modules, and manages startup/shutdown lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from sever.control.runtime import WorkerRuntimeManager
from sever.core.blackboard import BlackboardClient
from sever.config.runtime_settings import ConfigClass
from sever.config.static import get_redis_url, get_required_bool_env
from sever.config.activation import get_active_config
from sever.api.routes import jobs, metrics, api, workers, crud, short_films
from sever.config.static import get_sever_api_key
from sever.services.admin_config import AdminConfigService, backfill_sqlite_from_active_settings
from sever.api.services.profiles import ProfileService
from sever.startup.resume import startup_resume
from sever.startup.sanitize import startup_sanitize
from sever.control.process_manager import adopt_orphan_workers

logger = logging.getLogger(__name__)


def _is_startup_sanitize_enabled() -> bool:
    return get_required_bool_env("SEVER_STARTUP_SANITIZE", True)


def _is_startup_resume_enabled() -> bool:
    return get_required_bool_env("SEVER_STARTUP_RESUME", True)


async def _run_startup_steps(
    redis: aioredis.Redis,
    *,
    startup_sanitize_enabled: bool,
    startup_resume_enabled: bool,
) -> None:
    active_settings = get_active_config(ConfigClass.BUSINESS_PROFILE)
    if isinstance(active_settings, dict):
        backfill_sqlite_from_active_settings(active_settings)
    await AdminConfigService(redis).hydrate_redis_projection()

    # Seed browser profiles from SQLite into Redis (idempotent)
    profile_service = ProfileService(redis)
    seeded = await profile_service.seed_browser_profiles()
    if seeded:
        logger.info("sever startup: seeded %d browser profiles from SQLite", seeded)

    if startup_sanitize_enabled:
        sanitize_result = await startup_sanitize(redis)
        logger.info("sever startup sanitize complete: %s", sanitize_result)

    if startup_resume_enabled:
        resume_result = await startup_resume(redis, event_emitter=None)
        logger.info("sever startup resume complete: %s", resume_result)


# Module-level singletons — initialised in lifespan, used by dependency functions.
_redis_client: aioredis.Redis | None = None
_blackboard: BlackboardClient | None = None
_runtime_manager: WorkerRuntimeManager | None = None


async def _check_redis(redis: aioredis.Redis, url: str) -> None:
    """Ping Redis at startup; warn on failure."""
    try:
        await redis.ping()
    except AttributeError:
        logger.debug("Redis ping not available (likely test mock) — skipping")
    except (aioredis.ConnectionError, OSError, Exception) as exc:
        logger.critical("Redis not reachable at %s: %s", url, exc)
        sys.exit(1)


async def initialize_runtime(
    *,
    redis_url: str | None = None,
    startup_sanitize_enabled: bool | None = None,
    startup_resume_enabled: bool | None = None,
) -> tuple[aioredis.Redis, BlackboardClient, WorkerRuntimeManager]:
    """Create the shared sever runtime and apply startup hygiene."""
    resolved_redis_url = redis_url or get_redis_url()
    resolved_startup_sanitize = (
        _is_startup_sanitize_enabled()
        if startup_sanitize_enabled is None
        else startup_sanitize_enabled
    )
    resolved_startup_resume = (
        _is_startup_resume_enabled()
        if startup_resume_enabled is None
        else startup_resume_enabled
    )

    redis = aioredis.from_url(
        resolved_redis_url,
        decode_responses=False,
        health_check_interval=30,
        retry_on_timeout=True,
        retry_on_error=[aioredis.ConnectionError, aioredis.TimeoutError],
    )
    await _check_redis(redis, resolved_redis_url)
    blackboard = BlackboardClient(redis)
    runtime_manager = WorkerRuntimeManager(redis, redis_url=resolved_redis_url)

    adopted = await asyncio.to_thread(adopt_orphan_workers)
    if adopted:
        logger.warning("startup: adopted and killed %d orphan worker process(es)", adopted)

    await _run_startup_steps(
        redis,
        startup_sanitize_enabled=resolved_startup_sanitize,
        startup_resume_enabled=resolved_startup_resume,
    )

    return redis, blackboard, runtime_manager


async def shutdown_runtime() -> None:
    """Shutdown the shared sever runtime singletons."""
    global _redis_client, _blackboard, _runtime_manager

    if _runtime_manager is not None:
        await _runtime_manager.shutdown()
        _runtime_manager = None
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
    _blackboard = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application startup and shutdown."""
    global _redis_client, _blackboard, _runtime_manager

    redis_url = get_redis_url()
    logger.info("sever API starting up — connecting to Redis at %s", redis_url)
    _redis_client, _blackboard, _runtime_manager = await initialize_runtime(redis_url=redis_url)
    logger.info("sever API startup complete")

    yield

    logger.info("sever API shutting down")
    await shutdown_runtime()
    logger.info("sever API shutdown complete")


app = FastAPI(title="sever API", lifespan=lifespan)

app.include_router(jobs.router)
app.include_router(workers.router)
app.include_router(metrics.router)
app.include_router(api.router)
app.include_router(crud.router)
app.include_router(short_films.router)

# ---------------------------------------------------------------------------
# API Key authentication middleware
# ---------------------------------------------------------------------------

_SKIP_AUTH_PATHS = frozenset({"/docs", "/health", "/openapi.json", "/api/v2/health"})


@app.middleware("http")
async def api_key_auth_middleware(request: Request, call_next):
    """Enforce API key authentication.

    Requires SEVER_API_KEY at startup (raises ConfigError if unset).
    Skips auth for /docs, /health, /openapi.json.
    Reads key from X-API-Key header or api_key query parameter.
    Returns 401 if both are absent, 403 if neither matches.
    """
    configured_key = get_sever_api_key()
    path = request.url.path
    if configured_key and not any(path.startswith(skip) for skip in _SKIP_AUTH_PATHS):
        request_key = request.headers.get("X-API-Key") or request.query_params.get("api_key")
        if request_key is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing API key"},
            )
        if request_key != configured_key:
            return JSONResponse(
                status_code=403,
                content={"detail": "Invalid API key"},
            )
    response = await call_next(request)
    return response


# ---------------------------------------------------------------------------
# Dependency injection helpers
# ---------------------------------------------------------------------------


async def get_redis() -> aioredis.Redis:
    """FastAPI dependency — returns the shared Redis client."""
    if _redis_client is None:
        # Fallback for tests / direct invocation outside lifespan.
        return aioredis.from_url(get_redis_url(), decode_responses=False)
    return _redis_client


async def get_blackboard() -> BlackboardClient:
    """FastAPI dependency — returns the shared BlackboardClient."""
    if _blackboard is None:
        redis = await get_redis()
        return BlackboardClient(redis)
    return _blackboard


def get_runtime_manager() -> WorkerRuntimeManager | None:
    return _runtime_manager
