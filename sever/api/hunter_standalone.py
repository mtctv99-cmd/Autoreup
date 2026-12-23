"""Standalone Hunter bridge API used by the Vite dev server proxy.

The main sever_v2 API also mounts the same router (see app.py); this tiny app
lets the web Hunter tab run without restarting the processing stack.
"""
from __future__ import annotations

import secrets

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from sever.api.routes import hunter
from sever.config.static import get_sever_api_key

app = FastAPI(title="Autoreup Hunter Web Bridge")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def hunter_auth(request: Request, call_next):
    if request.method == "OPTIONS":
        return await call_next(request)
    key = get_sever_api_key()
    if key and request.url.path != "/api/v2/hunter/health":
        provided = request.headers.get("X-API-Key") or request.query_params.get("api_key")
        if provided is None:
            return JSONResponse(status_code=401, content={"detail": "Missing API key"})
        if not secrets.compare_digest(provided, key):
            return JSONResponse(status_code=403, content={"detail": "Invalid API key"})
    return await call_next(request)


app.include_router(hunter.router)
