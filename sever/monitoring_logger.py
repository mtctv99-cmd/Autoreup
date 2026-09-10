#!/usr/bin/env python3
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
import redis.asyncio as aioredis

LOG_FILE = "/media/reup/Data_sv4/SVRV/sever_v2/logs/monitoring/server_daily_stats.jsonl"

async def collect_snapshot():
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        r = aioredis.Redis(host='127.0.0.1', port=6379, decode_responses=True)

        # 1. Workers
        workers = await r.keys('worker:*')

        # 2. Queues
        queues = await r.keys('queue:*')
        queue_stats = {}
        for q in queues:
            cnt = await r.llen(q)
            if cnt > 0:
                queue_stats[q] = cnt

        # 3. Jobs breakdown
        job_keys = await r.keys('job:*')
        status_counts = {"completed": 0, "running": 0, "failed": 0, "pending": 0, "cancelled": 0}

        for k in job_keys:
            if ':chunk:' not in k and ':segment:' not in k and ':audit' not in k and ':gap:' not in k:
                st = await r.hget(k, 'status')
                if st in status_counts:
                    status_counts[st] += 1
                else:
                    status_counts[st or 'unknown'] = status_counts.get(st or 'unknown', 0) + 1

        # 4. Upload Queue Manifests
        upload_dir = "/media/reup/Data_sv4/SVRV/sever_v2/data/upload_queue"
        upload_stats = {"pending": 0, "active": 0, "done": 0, "failed": 0}
        if os.path.exists(upload_dir):
            for status_name in upload_stats.keys():
                p = os.path.join(upload_dir, status_name)
                if os.path.exists(p):
                    count = 0
                    for root, dirs, files in os.walk(p):
                        if "manifest.json" in files:
                            count += 1
                    upload_stats[status_name] = count

        snapshot = {
            "timestamp": now_iso,
            "epoch": int(time.time()),
            "active_workers_count": len(workers),
            "non_empty_queues": queue_stats,
            "job_statuses": status_counts,
            "upload_queue": upload_stats,
        }

        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(snapshot, ensure_ascii=False) + "\n")

    except Exception as exc:
        err_entry = {
            "timestamp": now_iso,
            "error": str(exc)
        }
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(err_entry, ensure_ascii=False) + "\n")

if __name__ == "__main__":
    asyncio.run(collect_snapshot())
