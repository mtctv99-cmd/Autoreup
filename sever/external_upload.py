"""Standalone v2 upload gateway and opt-in queue consumer."""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import secrets
import shutil
import signal

from sever.config.static import get_external_upload_runtime_config, get_redis_url


def queue_path(config: dict[str, str]) -> Path:
    path = Path(config["queue_dir"])
    suffix = ("autoreup_v2", "workspace", "external-upload-v2")
    if not path.is_absolute() or path.parts[-3:] != suffix or path.resolve().parts[-3:] != suffix:
        raise RuntimeError("Set SEVER_EXTERNAL_UPLOAD_QUEUE_DIR to an absolute autoreup_v2/workspace/external-upload-v2 directory")
    return path.resolve()


def upload_ready(target: dict, channel_id: str) -> bool:
    platform = str(target.get("platform") or "").lower()
    if platform == "youtube":
        from sever.upload_queue.oauth_tokens import upload_token_ready

        return upload_token_ready(str(target.get("browser_profile_id") or channel_id),
                                  str(target.get("channel_ucid") or ""))
    from sever.api.routes.external_upload import _is_channel_session_ready

    return platform in {"facebook", "tiktok"} and _is_channel_session_ready(target)


def create_app():
    config = get_external_upload_runtime_config()
    key = config["api_key"].encode()
    if not key:
        raise RuntimeError("SEVER_API_KEY is required")
    queue = queue_path(config)
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from sever.api.routes.external_upload import upload_router

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.upload_readiness = upload_ready
    app.state.upload_queue = queue
    app.state.upload_staging = queue.parent / "external-upload-staging-v2"

    @app.middleware("http")
    async def authenticate(request, call_next):
        supplied = request.headers.get("X-API-Key", "").encode()
        if not secrets.compare_digest(supplied, key):
            return JSONResponse({"detail": "Unauthorized"}, status_code=403 if supplied else 401)
        try:
            return await call_next(request)
        finally:
            temporary = getattr(request.state, "upload_tmp", None)
            if temporary:
                shutil.rmtree(temporary, ignore_errors=True)

    app.include_router(upload_router, prefix="/api/v2/external")
    return app


async def consume() -> None:
    config = get_external_upload_runtime_config()
    if config["enabled"] != "true":
        return
    queue = queue_path(config)
    from redis.asyncio import Redis
    from sever.upload_queue.worker import UploadQueueWorker

    async with Redis.from_url(get_redis_url(), decode_responses=True) as redis:
        worker = UploadQueueWorker(redis=redis, upload_queue_base=queue, external_only=True)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, lambda: loop.create_task(worker.stop()))
            except NotImplementedError:  # Windows event loops
                pass
        await worker.run()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("gateway", "consumer"))
    if parser.parse_args().role == "consumer":
        asyncio.run(consume())
    else:
        import uvicorn
        uvicorn.run(create_app(), host="127.0.0.1", port=18093, access_log=False)


if __name__ == "__main__":
    main()
