"""Drain zombie jobs (>48h inactive without inflight) and purge dead items from queue:overlay_chunk.

Usage:
    python -m sever.tools.drain_zombies_and_queues --dry-run
    python -m sever.tools.drain_zombies_and_queues --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis

from sever.config.static import get_redis_url
from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, TERMINAL_JOB_STATUSES
from sever.core.keys import active_jobs_key, pipeline_active_jobs_key, queue_key

logger = logging.getLogger(__name__)


def _parse_iso(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            dt = datetime.strptime(dt_str[:32], fmt[: len(dt_str[:32])])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            pass
    return None


async def run_drain(
    redis: aioredis.Redis,
    *,
    max_age_hours: float = 48.0,
    dry_run: bool = True,
    apply_ttl_seconds: int = 86400,
) -> dict[str, Any]:
    blackboard = BlackboardClient(redis)
    now = datetime.now(tz=timezone.utc)

    # 1. Collect all inflight job_ids
    inflight_jids = set()
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match="inflight:*", count=1000)
        for k in keys:
            ks = k.decode() if isinstance(k, bytes) else k
            for part in ks.split(":"):
                if len(part) == 36 and "-" in part:
                    inflight_jids.add(part)
        if cursor == 0:
            break

    # 2. Inspect active jobs
    raw_active = await redis.smembers(active_jobs_key())
    active_jids = {m.decode() if isinstance(m, bytes) else m for m in raw_active}

    zombies: list[tuple[str, float, str]] = []
    terminal_to_remove: list[str] = []

    for jid in active_jids:
        fields = await blackboard.get_job_fields(jid)
        st = str(fields.get("status") or "").lower()
        if st in TERMINAL_JOB_STATUSES or not st:
            terminal_to_remove.append(jid)
            continue

        if jid in inflight_jids:
            continue

        ts = fields.get("updated_at") or fields.get("created_at")
        dt = _parse_iso(ts)
        age_hours = (now - dt).total_seconds() / 3600.0 if dt else 999.0
        if age_hours >= max_age_hours:
            zombies.append((jid, age_hours, fields.get("title", "")))

    logger.info(
        "Found %d zombie jobs (age >= %.1fh with no inflight) and %d terminal jobs in %s",
        len(zombies), max_age_hours, len(terminal_to_remove), active_jobs_key(),
    )

    # 3. Clean up queue:overlay_chunk
    qkey = queue_key("overlay_chunk")
    raw_queue = await redis.lrange(qkey, 0, -1)
    total_queue = len(raw_queue)

    kept_items: list[bytes] = []
    purged_count = 0
    zombie_jids_set = {j for j, _, _ in zombies}
    dead_jids_set = zombie_jids_set | set(terminal_to_remove)

    # Cache job statuses for items in queue
    job_status_cache: dict[str, str] = {}
    for raw in raw_queue:
        try:
            item = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            jid = item.get("job_id", "")
            if not jid or jid in dead_jids_set:
                purged_count += 1
                continue

            if jid not in job_status_cache:
                raw_st = await redis.hget(f"job:{jid}", "status")
                job_status_cache[jid] = raw_st.decode("utf-8") if raw_st else "missing"

            st = job_status_cache[jid]
            if st in TERMINAL_JOB_STATUSES or st == "missing":
                purged_count += 1
            else:
                kept_items.append(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except Exception:
            purged_count += 1

    logger.info("queue:overlay_chunk: %d total, %d purged, %d kept", total_queue, purged_count, len(kept_items))

    if not dry_run:
        # Mark zombies failed
        for jid, age, title in zombies:
            now_iso = now.isoformat()
            await blackboard.set_job_fields(
                jid,
                {
                    "status": JobStatus.FAILED.value,
                    "error_code": "ZombieTimeout",
                    "error_message": f"Job inactive for {age:.1f} hours (> {max_age_hours}h threshold)",
                    "updated_at": now_iso,
                },
            )
            await redis.srem(active_jobs_key(), jid)
            await redis.srem(pipeline_active_jobs_key(), jid)
            logger.info("Marked zombie failed: %s (age=%.1fh) %s", jid[:8], age, title[:30])

        for jid in terminal_to_remove:
            await redis.srem(active_jobs_key(), jid)
            await redis.srem(pipeline_active_jobs_key(), jid)

        # Atomic queue replace
        if purged_count > 0:
            tmp_qkey = f"{qkey}:tmp_{int(now.timestamp())}"
            if kept_items:
                # Push kept items to tmp in chunks of 1000
                for i in range(0, len(kept_items), 1000):
                    await redis.rpush(tmp_qkey, *kept_items[i : i + 1000])
                if hasattr(redis, "rename"):
                    await redis.rename(tmp_qkey, qkey)
                else:
                    await redis.delete(qkey)
                    await redis.rpush(qkey, *kept_items)
                    await redis.delete(tmp_qkey)
            else:
                await redis.delete(qkey)
            logger.info("Atomically updated %s to %d items", qkey, len(kept_items))

        # Apply TTL to dead jobs segment keys to reclaim Redis RAM
        ttl_applied_keys = 0
        all_dead = dead_jids_set
        for djid in all_dead:
            seg_cursor = 0
            while True:
                seg_cursor, seg_keys = await redis.scan(
                    cursor=seg_cursor, match=f"job:{djid}:chunk:*:segment:*", count=500
                )
                if seg_keys:
                    pipe = redis.pipeline()
                    for sk in seg_keys:
                        pipe.expire(sk, apply_ttl_seconds)
                    await pipe.execute()
                    ttl_applied_keys += len(seg_keys)
                if seg_cursor == 0:
                    break

        logger.info("Applied %ds TTL to %d segment keys of cleaned jobs", apply_ttl_seconds, ttl_applied_keys)

    return {
        "dry_run": dry_run,
        "zombies_count": len(zombies),
        "terminal_removed_count": len(terminal_to_remove),
        "queue_total": total_queue,
        "queue_purged": purged_count,
        "queue_kept": len(kept_items),
        "zombies": [{"job_id": j, "age_hours": round(a, 1), "title": t[:30]} for j, a, t in zombies[:15]],
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="Drain zombie jobs and clean queue:overlay_chunk")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Scan and report without modifying (default)")
    parser.add_argument("--apply", action="store_false", dest="dry_run", help="Apply cleanup changes")
    parser.add_argument("--max-age-hours", type=float, default=48.0, help="Age threshold in hours (default: 48)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    r = aioredis.from_url(get_redis_url())
    try:
        res = await run_drain(r, max_age_hours=args.max_age_hours, dry_run=args.dry_run)
        print("\n" + json.dumps(res, indent=2, ensure_ascii=False))
    finally:
        await r.aclose()


if __name__ == "__main__":
    asyncio.run(main())
