"""Hunter approval bridge for the web UI.

Hunter itself stays in its OpenClaw workspace/cron and shares sever.db; these
routes only expose pending cards and run the same channel_manager.py commands
that Telegram approval uses.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from sever.config.static import get_hunter_workspace

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from sever.api.schemas import ApiResponse, ok
from sever.data.db import get_db

router = APIRouter(prefix="/api/v2/hunter", tags=["Hunter"])

_BVID_RE = re.compile(r"^BV[0-9A-Za-z]+$")
_SHEET_RE = re.compile(r"^[0-9A-Za-z_-]+\.jpg$")


def _workspace() -> Path:
    return Path(get_hunter_workspace())


def _validate_bvid(bvid: str) -> str:
    value = (bvid or "").strip()
    if not _BVID_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail="Invalid bvid")
    return value


_BILI_COOKIE_CANDIDATES = (
    "/media/reup/Data_sv4/SVRV/sever_v2/data/cookies/bilibili/acc_4_netscape.txt",
    "/media/reup/Data_sv4/SVRV/sever_v2/data/cookies/bilibili/acc_2_netscape.txt",
)
_BILI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_COVER_TTL = 7 * 24 * 3600
_COVER_FAIL_TTL = 600
_COOKIE_LOCK = threading.Lock()
_COOKIE_HEADER: str | None = None
_COVER_LOCK = threading.Lock()


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """Force IPv4; some Bilibili CDN hosts stall for 20s+ on IPv6."""

    def connect(self) -> None:
        last_exc: OSError | None = None
        sock = None
        for af, socktype, proto, _, sa in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            try:
                sock = socket.socket(af, socktype, proto)
                if self.timeout is not None:
                    sock.settimeout(self.timeout)
                sock.connect(sa)
                break
            except OSError as exc:
                last_exc = exc
                if sock is not None:
                    sock.close()
                    sock = None
        if sock is None:
            raise last_exc or OSError("IPv4 connect failed")
        self.sock = sock
        if self._tunnel_host:
            self._tunnel()
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(self.sock, server_hostname=self.host)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # type: ignore[override]
        return self.do_open(_IPv4HTTPSConnection, req)


def _bili_cookie_header() -> str:
    global _COOKIE_HEADER
    if _COOKIE_HEADER is not None:
        return _COOKIE_HEADER
    with _COOKIE_LOCK:
        if _COOKIE_HEADER is not None:
            return _COOKIE_HEADER
        parts: list[str] = []
        for path in _BILI_COOKIE_CANDIDATES:
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        if line.startswith("#HttpOnly_"):
                            line = line[len("#HttpOnly_"):]
                        elif line.startswith("#"):
                            continue
                        cols = line.split("\t")
                        if len(cols) >= 7 and cols[5] and cols[6]:
                            parts.append(f"{cols[5]}={cols[6]}")
            except OSError:
                continue
            if parts:
                break
        _COOKIE_HEADER = "; ".join(parts)
        return _COOKIE_HEADER


def _cover_cache_path() -> Path:
    return _workspace() / "hunter_thumbs" / "covers.json"


def _load_cover_cache_locked() -> dict[str, Any]:
    try:
        data = json.loads(_cover_cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cover_cache_locked(cache: dict[str, Any]) -> None:
    path = _cover_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _fetch_cover_url(bvid: str) -> str:
    cookie = _bili_cookie_header()
    headers = {
        "User-Agent": _BILI_UA,
        "Referer": "https://www.bilibili.com/",
        "Cookie": cookie,
    }
    try:
        req = urllib.request.Request(
            f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
            headers=headers,
        )
        opener = urllib.request.build_opener(_IPv4HTTPSHandler())
        with opener.open(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        pic = str(((data.get("data") or {}).get("pic") or "")).strip()
        if pic.startswith("//"):
            pic = "https:" + pic
        elif pic.startswith("http://"):
            pic = "https://" + pic[len("http://"):]
        return pic if pic.startswith("https://") else ""
    except Exception:
        return ""


def _covers_sync(bvids: list[str]) -> dict[str, str | None]:
    now = time.time()
    result: dict[str, str | None] = {}
    need: list[str] = []
    with _COVER_LOCK:
        cache = _load_cover_cache_locked()
        for bvid in bvids:
            rec = cache.get(bvid)
            if isinstance(rec, dict):
                url = str(rec.get("url") or "")
                ttl = _COVER_TTL if url else _COVER_FAIL_TTL
                if now - float(rec.get("ts") or 0) < ttl:
                    result[bvid] = url or None
                    continue
            need.append(bvid)
    if need:
        workers = min(8, len(need))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            fetched = dict(zip(need, pool.map(_fetch_cover_url, need)))
        with _COVER_LOCK:
            cache = _load_cover_cache_locked()
            for bvid, url in fetched.items():
                cache[bvid] = {"url": url or "", "ts": now}
            _save_cover_cache_locked(cache)
        for bvid, url in fetched.items():
            result[bvid] = url or None
    return result


def _report_summary(bvid: str) -> dict[str, Any] | None:
    report_path = _workspace() / "playlist_filter_reports" / f"{bvid}.json"
    if not report_path.is_file():
        return None
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {
        "total_episodes": data.get("total_episodes"),
        "accepted_episodes": data.get("accepted_episodes") or [],
        "excluded_episodes": data.get("excluded_episodes") or [],
        "review_episodes": data.get("review_episodes") or [],
        "updated_at": datetime.fromtimestamp(report_path.stat().st_mtime, timezone.utc).isoformat(),
    }


def _list_items_sync(status: str, q: str, limit: int, offset: int) -> dict[str, Any]:
    with get_db() as conn:
        counts: dict[str, int] = {}
        try:
            for row in conn.execute("SELECT status, COUNT(*) AS n FROM source_hunter_history GROUP BY status"):
                counts[str(row["status"] or "unknown")] = int(row["n"])
            where = []
            params: list[Any] = []
            if status and status != "all":
                where.append("status = ?")
                params.append(status)
            if q:
                like = f"%{q}%"
                where.append("(bvid LIKE ? OR title LIKE ? OR COALESCE(title_vi,'') LIKE ?)")
                params.extend([like, like, like])
            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            total = int(conn.execute(
                f"SELECT COUNT(*) AS n FROM source_hunter_history {where_sql}", params
            ).fetchone()["n"])
            rows = conn.execute(
                f"SELECT * FROM source_hunter_history {where_sql} "
                "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            profiles = {
                str(row["id"]): {
                    "id": str(row["id"]),
                    "name": row["name"] or str(row["id"]),
                    "platform": row["platform"] or "",
                }
                for row in conn.execute("SELECT id, name, platform FROM browser_profiles")
            }
        except sqlite3.OperationalError:
            counts, total, rows, profiles = {}, 0, [], {}
    items: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        try:
            targets = json.loads(data.get("target_channels") or "[]")
        except (TypeError, ValueError):
            targets = []
        if not isinstance(targets, list):
            targets = [str(targets)] if targets else []
        channel_list = []
        for cid in targets:
            info = profiles.get(str(cid))
            channel_list.append(info or {"id": str(cid), "name": str(cid), "platform": ""})
        bvid = str(data.get("bvid") or "")
        sheet = _workspace() / "playlist_filter_sheets" / f"{bvid}_ep1.jpg"
        items.append({
            "bvid": bvid,
            "title": data.get("title") or "",
            "title_vi": data.get("title_vi") or "",
            "duration": data.get("duration") or 0,
            "category": data.get("category") or "",
            "video_type": data.get("video_type") or "",
            "era": data.get("era") or "",
            "status": data.get("status") or "",
            "selected_mode": data.get("selected_mode") or "",
            "viral_score": data.get("viral_score") or 0,
            "created_at": data.get("created_at") or "",
            "reviewed_at": data.get("reviewed_at") or "",
            "desc_sample": data.get("desc_sample") or "",
            "target_channels": [str(c) for c in targets],
            "channels": channel_list,
            "filter_report": _report_summary(bvid),
            "contact_sheet_url": f"/api/v2/hunter/sheet/{bvid}_ep1.jpg" if sheet.is_file() else None,
        })
    return {"items": items, "total": total, "counts": counts, "status": status, "limit": limit, "offset": offset}


@router.get("/items", response_model=ApiResponse[dict[str, Any]])
async def list_hunter_items(
    status: str = Query(default="pending"),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ApiResponse[dict[str, Any]]:
    payload = await asyncio.to_thread(_list_items_sync, status.strip().lower(), q.strip(), limit, offset)
    return ok(payload)


@router.get("/health")
async def hunter_health() -> dict[str, Any]:
    ws = _workspace()
    return {
        "ok": True,
        "workspace": str(ws),
        "workspace_exists": ws.is_dir(),
        "channel_manager": (ws / "channel_manager.py").is_file(),
        "playlist_filter": (ws / "playlist_filter.py").is_file(),
        "python": sys.executable,
    }


def _run_python(code: str, args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    ws = _workspace()
    return subprocess.run(
        [sys.executable, "-c", code, str(ws), *args],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _marker_json(stdout: str, marker: str) -> dict[str, Any]:
    for line in reversed((stdout or "").splitlines()):
        if line.startswith(marker):
            try:
                parsed = json.loads(line[len(marker):])
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return {}
    return {}


def _error_detail(proc: subprocess.CompletedProcess[str]) -> str:
    lines = []
    for line in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines():
        if any(tag in line for tag in (
            "APPROVE BLOCKED", "API approve error", "playlist_filter error",
            "playlist_source_options error", "__HUNTER_ERROR__", "Traceback",
        )):
            lines.append(line.strip())
    if not lines:
        tail = [x.strip() for x in (proc.stderr or proc.stdout or "").splitlines() if x.strip()]
        if tail:
            lines.append(tail[-1])
    return " | ".join(lines)[:600] or "Hunter command failed"


def _hunter_status(bvid: str) -> str:
    try:
        with get_db() as conn:
            row = conn.execute("SELECT status FROM source_hunter_history WHERE bvid = ?", (bvid,)).fetchone()
            return str(row["status"]) if row else ""
    except sqlite3.OperationalError:
        return ""


class HunterCoversRequest(BaseModel):
    bvids: list[str] = []


@router.post("/covers", response_model=ApiResponse[dict[str, Any]])
async def get_hunter_covers(request: HunterCoversRequest) -> ApiResponse[dict[str, Any]]:
    bvids: list[str] = []
    for raw in (request.bvids or [])[:100]:
        value = (raw or "").strip()
        if _BVID_RE.fullmatch(value) and value not in bvids:
            bvids.append(value)
    covers = await asyncio.to_thread(_covers_sync, bvids) if bvids else {}
    return ok({"covers": covers})


class HunterApproveRequest(BaseModel):
    bvid: str
    mode: str = "vd"


class HunterRejectRequest(BaseModel):
    bvid: str


@router.post("/approve", response_model=ApiResponse[dict[str, Any]])
async def approve_hunter_item(request: HunterApproveRequest) -> ApiResponse[dict[str, Any]]:
    bvid = _validate_bvid(request.bvid)
    mode = (request.mode or "vd").strip().lower()
    if mode not in {"vd", "sf", "pl"}:
        raise HTTPException(status_code=400, detail="Invalid mode (use vd/sf/pl)")
    code = (
        "import sys, json\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import channel_manager as cm\n"
        "bvid, mode = sys.argv[2], sys.argv[3]\n"
        "try:\n"
        "    ok = bool(cm.approve_video(bvid, mode))\n"
        "except Exception as exc:\n"
        "    print('__HUNTER_ERROR__' + repr(exc))\n"
        "    ok = False\n"
        "print('__HUNTER_RESULT__' + json.dumps({'ok': ok}))\n"
    )
    try:
        proc = await asyncio.to_thread(_run_python, code, [bvid, mode], 1800)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Hunter approve timed out")
    status = await asyncio.to_thread(_hunter_status, bvid)
    approved = status == "approved"
    result = {"ok": approved, "bvid": bvid, "mode": mode, "status": status}
    if not approved:
        result["error"] = _error_detail(proc)
    return ok(result)


@router.post("/reject", response_model=ApiResponse[dict[str, Any]])
async def reject_hunter_item(request: HunterRejectRequest) -> ApiResponse[dict[str, Any]]:
    bvid = _validate_bvid(request.bvid)
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import channel_manager as cm\n"
        "try:\n"
        "    cm.reject_video(sys.argv[2])\n"
        "except Exception as exc:\n"
        "    print('__HUNTER_ERROR__' + repr(exc))\n"
    )
    try:
        proc = await asyncio.to_thread(_run_python, code, [bvid], 60)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Hunter reject timed out")
    status = await asyncio.to_thread(_hunter_status, bvid)
    rejected = status == "rejected"
    result = {"ok": rejected, "bvid": bvid, "status": status}
    if not rejected:
        result["error"] = _error_detail(proc)
    return ok(result)


@router.post("/filter", response_model=ApiResponse[dict[str, Any]])
async def filter_hunter_item(request: HunterRejectRequest) -> ApiResponse[dict[str, Any]]:
    bvid = _validate_bvid(request.bvid)
    ws = _workspace()
    if not (ws / "playlist_filter.py").is_file():
        raise HTTPException(status_code=503, detail="playlist_filter.py not found in Hunter workspace")
    code = (
        "import os, sys, json, time\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import playlist_filter as pf\n"
        "bvid = sys.argv[2]\n"
        "cache = os.path.join(sys.argv[1], 'playlist_filter_reports', bvid + '.json')\n"
        "r = None\n"
        "if os.path.isfile(cache) and (time.time() - os.path.getmtime(cache)) < 7200:\n"
        "    try:\n"
        "        with open(cache, encoding='utf-8') as fh: cached = json.load(fh)\n"
        "        if isinstance(cached, dict) and cached.get('total_episodes') is not None:\n"
        "            r = cached; r.setdefault('report_path', cache)\n"
        "            print('__HUNTER_CACHE__' + cache)\n"
        "    except Exception:\n"
        "        r = None\n"
        "if r is None:\n"
        "    r = pf.analyze_source('https://www.bilibili.com/video/' + bvid, max_episodes=150, workers=4)\n"
        "keys = ('source_kind','source_bvid','source_title','total_episodes',"
        "'accepted_episodes','excluded_episodes','review_episodes','report_path')\n"
        "print('__HUNTER_FILTER__' + json.dumps({k: r.get(k) for k in keys}, ensure_ascii=False))\n"
    )
    try:
        proc = await asyncio.to_thread(_run_python, code, [bvid], 1200)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Playlist filter timed out")
    payload = _marker_json(proc.stdout or "", "__HUNTER_FILTER__")
    if not payload:
        raise HTTPException(status_code=500, detail=f"Filter failed: {_error_detail(proc)}")
    payload["ok"] = True
    payload["bvid"] = bvid
    return ok(payload)


class HunterActionRequest(BaseModel):
    bvid: str
    action: Literal["vd", "sf", "pl", "reject", "filter"]


async def _finish_hunter_action(action: HunterActionRequest, receipt: dict[str, Any]) -> None:
    try:
        if action.action == "filter":
            response = await filter_hunter_item(HunterRejectRequest(bvid=action.bvid))
        elif action.action == "reject":
            response = await reject_hunter_item(HunterRejectRequest(bvid=action.bvid))
        else:
            response = await approve_hunter_item(HunterApproveRequest(bvid=action.bvid, mode=action.action))
        result = response.data or {}
        if result.get("ok"):
            summary = {k: result[k] for k in (
                "status", "total_episodes", "accepted_episodes", "excluded_episodes", "review_episodes",
            ) if k in result}
            if action.action == "filter":
                filename = f"{action.bvid}_ep1.jpg"
                if (_workspace() / "playlist_filter_sheets" / filename).is_file():
                    summary["contact_sheet_url"] = f"/api/v2/hunter/sheet/{filename}"
            receipt.update(state="done", result=summary)
            return
        receipt.update(state="failed", error="Hunter không hoàn tất thao tác. Kiểm tra nguồn và trạng thái trước khi thử lại.")
    except HTTPException as exc:
        error = "Hunter hết thời gian xử lý. Kiểm tra trạng thái trước khi thử lại." if exc.status_code == 504 else "Hunter không xử lý được nguồn này."
        receipt.update(state="failed", error=error)
    except Exception:
        receipt.update(state="failed", error="Hunter gặp lỗi khi xử lý.")


@router.post("/actions", status_code=202, response_model=ApiResponse[dict[str, Any]])
async def start_hunter_action(body: HunterActionRequest, request: Request) -> ApiResponse[dict[str, Any]]:
    bvid = _validate_bvid(body.bvid)
    body.bvid = bvid
    # ponytail: keep receipts in this bridge process; never replay an ambiguous approval after a restart.
    state = request.app.state
    if not hasattr(state, "hunter_actions"):
        state.hunter_actions = {}
        state.hunter_action_tasks = set()
        state.hunter_action_lock = asyncio.Lock()
    async with state.hunter_action_lock:
        actions = state.hunter_actions
        running = [r for r in actions.values() if r["state"] == "running"]
        for receipt in running:
            if receipt["bvid"] == bvid:
                if receipt["action"] == body.action:
                    return ok(receipt.copy())
                raise HTTPException(status_code=409, detail="Nguồn đang có thao tác khác.")
        if len(running) >= 4:
            raise HTTPException(status_code=429, detail="Hunter đang bận. Thử lại sau.")
        if await asyncio.to_thread(_hunter_status, bvid) != "pending":
            raise HTTPException(status_code=409, detail="Nguồn không còn chờ duyệt. Làm mới danh sách.")
        if len(actions) >= 256:
            del actions[next(key for key, value in actions.items() if value["state"] != "running")]
        receipt = {"id": uuid4().hex, "bvid": bvid, "action": body.action, "state": "running"}
        actions[receipt["id"]] = receipt
        tasks = state.hunter_action_tasks
        task = asyncio.create_task(_finish_hunter_action(body, receipt))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return ok(receipt.copy())


@router.get("/actions/{action_id}", response_model=ApiResponse[dict[str, Any]])
async def get_hunter_action(action_id: str, request: Request) -> ApiResponse[dict[str, Any]]:
    receipt = getattr(request.app.state, "hunter_actions", {}).get(action_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="Không còn trạng thái thao tác. Làm mới danh sách trước khi thử lại.")
    return ok(receipt.copy())


@router.get("/sheet/{filename}")
async def get_hunter_sheet(filename: str) -> FileResponse:
    if not _SHEET_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    sheets_dir = (_workspace() / "playlist_filter_sheets").resolve()
    path = (sheets_dir / filename).resolve()
    if path.parent != sheets_dir or not path.is_file():
        raise HTTPException(status_code=404, detail="Contact sheet not found")
    return FileResponse(str(path), media_type="image/jpeg")
