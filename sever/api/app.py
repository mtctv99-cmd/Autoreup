"""FastAPI application entry point for sever API.

Provides dependency injection for Redis and BlackboardClient,
includes all route modules, and manages startup/shutdown lifecycle.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import sys
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import redis.asyncio as aioredis
from collections import defaultdict
from datetime import datetime, timedelta

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from sever.control.runtime import WorkerRuntimeManager
from sever.core.blackboard import BlackboardClient
from sever.config.runtime_settings import ConfigClass
from sever.config.static import ensure_scratch_dir, get_redis_url, get_required_bool_env
from sever.config.activation import get_active_config
from sever.api.routes import jobs, metrics, api, workers, crud, short_films, external_upload, youtube_oauth, hunter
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
    ensure_scratch_dir()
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
        await startup_resume(redis, event_emitter=None)
        logger.info("sever startup resume complete")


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
        safe_url = url.rsplit("://", 1)[0] + "://****@" + url.rsplit("@", 1)[-1] if "@" in url else url
        logger.critical("Redis not reachable at %s: %s", safe_url, exc)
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


async def _bilibili_periodic_refresh_loop() -> None:
    """Periodic task to keep Bilibili sessions fresh using Web Cookie Refresh protocol."""
    await asyncio.sleep(20)
    while True:
        try:
            from sever.services.bilibili_service import BilibiliService
            service = BilibiliService()
            logger.info("bilibili_periodic_refresh: checking Bilibili accounts...")
            res = await service.refresh_all_accounts()
            logger.info("bilibili_periodic_refresh completed: %d accounts checked", len(res))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("bilibili_periodic_refresh error: %s", exc)
        try:
            await asyncio.sleep(6 * 3600)
        except asyncio.CancelledError:
            break


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application startup and shutdown."""
    global _redis_client, _blackboard, _runtime_manager

    redis_url = get_redis_url()
    safe_url = redis_url
    if "://" in redis_url and "@" in redis_url:
        safe_url = redis_url.rsplit("@", 1)[-1]
        safe_url = "redis://<redacted>@" + safe_url
    logger.info("sever API starting up — connecting to Redis at %s", safe_url)
    _redis_client, _blackboard, _runtime_manager = await initialize_runtime(redis_url=redis_url)
    logger.info("sever API startup complete")

    bili_refresh_task = asyncio.create_task(_bilibili_periodic_refresh_loop())

    yield

    bili_refresh_task.cancel()
    logger.info("sever API shutting down")
    await shutdown_runtime()
    logger.info("sever API shutdown complete")


from sever.version import APP_VERSION

app = FastAPI(title="sever API", version=APP_VERSION, lifespan=lifespan, redirect_slashes=False)

# ---------------------------------------------------------------------------
# Security middleware
# ---------------------------------------------------------------------------

# In-memory rate limiter (simple sliding window per IP)
_rate_limit_store: dict[str, list[float]] = {}
_RATE_LIMIT_REQUESTS = 1000
_RATE_LIMIT_WINDOW = 60  # seconds
_SKIP_RATE_LIMIT_PREFIXES = frozenset({"/assets", "/fonts", "/images", "/favicon"})

@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Simple in-memory rate limiter: 1000 requests/min per IP.
    
    Only applies to API paths (/api/, /ws/). Static assets and health checks are
    not counted so page loads (10+ asset requests) don't exhaust the budget.
    """
    if request.method == "OPTIONS":
        return await call_next(request)
    path = request.url.path
    for prefix in _SKIP_RATE_LIMIT_PREFIXES:
        if path.startswith(prefix):
            return await call_next(request)
    if not path.startswith("/api/") and not path.startswith("/ws/") and not path.startswith("/jobs") and not path.startswith("/workers") and not path.startswith("/metrics"):
        return await call_next(request)

    client_ip = request.client.host if request.client else "unknown"
    now = datetime.now().timestamp()
    window_start = now - _RATE_LIMIT_WINDOW

    hits = _rate_limit_store.setdefault(client_ip, [])
    # prune old entries
    valid_hits = [t for t in hits if t > window_start]
    if valid_hits:
        _rate_limit_store[client_ip] = valid_hits
    else:
        _rate_limit_store.pop(client_ip, None)

    if len(_rate_limit_store.get(client_ip, [])) >= _RATE_LIMIT_REQUESTS:
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Try again later."},
            headers={"Retry-After": str(_RATE_LIMIT_WINDOW)},
        )

    _rate_limit_store.setdefault(client_ip, []).append(now)
    return await call_next(request)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Add security headers to every response."""
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "0"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


app.include_router(jobs.router)
app.include_router(workers.router)
app.include_router(metrics.router)
app.include_router(api.router)
app.include_router(crud.router)
app.include_router(short_films.router)
app.include_router(external_upload.router)
app.include_router(youtube_oauth.router)
app.include_router(hunter.router)

# ---------------------------------------------------------------------------
# WebSocket endpoint — real-time worker status
# ---------------------------------------------------------------------------

@app.websocket("/ws/status")
async def ws_status(websocket: WebSocket):
    configured_key = get_sever_api_key()
    if configured_key:
        key = websocket.query_params.get("api_key")
        if not key or not secrets.compare_digest(key, configured_key):
            await websocket.close(code=4001)
            logger.warning("WebSocket /ws/status rejected: missing or invalid api_key")
            return
    await websocket.accept()
    from sever.api.services.workers import list_worker_summaries

    try:
        redis = await get_redis()
        while True:
            summaries = await list_worker_summaries(redis)
            data: list[dict[str, object]] = []
            for s in summaries:
                instances = s.get("instances", [])
                running = sum(
                    1 for i in (instances if isinstance(instances, list) else [])
                    if isinstance(i, dict) and i.get("runtime_status") == "running"
                )
                data.append({
                    "name": s.get("name", ""),
                    "status": s.get("desired_state", "stopped"),
                    "running": running,
                    "expected": s.get("desired_scale", 0),
                    "active_instances": s.get("actual_scale", 0),
                })
            await websocket.send_json({"workers": data})
            await asyncio.sleep(5)
    except WebSocketDisconnect:
        logger.debug("WebSocket /ws/status client disconnected")
    except Exception:
        logger.exception("WebSocket /ws/status error")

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
    if request.method == "OPTIONS":
        return await call_next(request)
    configured_key = get_sever_api_key()
    path = request.url.path
    if configured_key and path != "/api/youtube-oauth/callback" and not any(path.startswith(skip) for skip in _SKIP_AUTH_PATHS):
        # Warn if API key sent in query string (logged in URL, visible in browser history)
        if request.query_params.get("api_key"):
            logger.warning("API key passed in query string for %s — use X-API-Key header instead", path)
        request_key = request.headers.get("X-API-Key") or request.query_params.get("api_key")
        if request_key is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing API key"},
            )
        if not secrets.compare_digest(request_key, configured_key):
            return JSONResponse(
                status_code=403,
                content={"detail": "Invalid API key"},
            )
    response = await call_next(request)
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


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
