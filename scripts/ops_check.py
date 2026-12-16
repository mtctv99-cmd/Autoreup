#!/usr/bin/env python3
"""Lightweight production health check: queues, worker heartbeats, upload age, disk/RAM."""
from __future__ import annotations

import glob
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import redis

ROOT = Path.cwd() if (Path.cwd() / "sever").is_dir() else Path(__file__).resolve().parents[1]
UPLOAD_QUEUE = Path(os.environ.get("SEVER_UPLOAD_QUEUE_DIR", ROOT / "data" / "upload_queue"))
QUEUES = (
    "queue:recovery",
    "queue:download",
    "queue:translate",
    "queue:tts",
    "queue:overlay_chunk",
    "queue:final_concat",
    "queue:publish",
    "queue:upload",
)


def _parse(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def check() -> dict:
    now = datetime.now(timezone.utc)
    issues: list[str] = []
    data: dict = {"checked_at": now.isoformat()}
    client = redis.from_url(os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"), decode_responses=True)
    try:
        data["queues"] = {q: client.llen(q) for q in QUEUES}
        data["active_jobs"] = client.scard("jobs:active") or 0
        workers = []
        stale = []
        for key in client.scan_iter(match="worker:*", count=500):
            if key.count(":") != 1:
                continue
            fields = client.hgetall(key)
            hb = _parse(fields.get("last_heartbeat_at", ""))
            age = (now - hb).total_seconds() if hb else None
            entry = {
                "worker": key.split(":", 1)[1],
                "status": fields.get("runtime_status", ""),
                "heartbeat_age_s": round(age, 1) if age is not None else None,
            }
            workers.append(entry)
            if age is None or age > 90:
                stale.append(entry)
        data["workers"] = len(workers)
        data["stale_workers"] = stale
        if stale:
            issues.append(f"stale worker heartbeats: {len(stale)}")
        for q, n in data["queues"].items():
            if q in ("queue:download", "queue:translate", "queue:tts", "queue:overlay_chunk", "queue:publish") and n > 100:
                issues.append(f"queue backlog {q}={n}")
        oldest_pending = None
        for mf in glob.glob(str(UPLOAD_QUEUE / "*" / "pending" / "*" / "manifest.json")):
            try:
                m = json.loads(Path(mf).read_text(encoding="utf-8"))
            except Exception:
                continue
            slot = _parse(m.get("scheduled_time", ""))
            if slot and slot < now:
                age_h = (now - slot).total_seconds() / 3600
                if oldest_pending is None or age_h > oldest_pending[1]:
                    oldest_pending = (m.get("job_id", ""), age_h, m.get("channel_id", ""))
        data["oldest_overdue_pending"] = (
            {"job": oldest_pending[0], "hours": round(oldest_pending[1], 1), "channel": oldest_pending[2]}
            if oldest_pending
            else None
        )
        if oldest_pending and oldest_pending[1] > 6:
            issues.append(f"pending upload overdue {oldest_pending[1]:.1f}h channel={oldest_pending[2]}")
    finally:
        client.close()
    usage = shutil.disk_usage(ROOT)
    data["disk_free_pct"] = round(usage.free / usage.total * 100, 1)
    if data["disk_free_pct"] < 10:
        issues.append(f"disk free {data['disk_free_pct']}%")
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        vals = {}
        for line in meminfo.read_text().splitlines():
            bits = line.split()
            if len(bits) >= 2:
                vals[bits[0].rstrip(":")] = int(bits[1])
        avail = vals.get("MemAvailable", 0)
        total = vals.get("MemTotal", 1)
        data["mem_available_pct"] = round(avail / total * 100, 1)
        if data["mem_available_pct"] < 10:
            issues.append(f"memory available {data['mem_available_pct']}%")
    data["issues"] = issues
    return data


def main() -> None:
    result = check()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["issues"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
