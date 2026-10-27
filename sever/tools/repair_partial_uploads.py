"""Repair jobs stuck at upload_state=partial after multi-channel uploads started.

For each job in status ``uploading``:
  * language has a final video but publish was skipped -> re-queue publish
  * language has no final video but every overlay chunk exists -> re-queue final_concat
Anything needing overlay/TTS is only reported; re-rendering is not automatic.

Dry-run by default; pass --apply to write stage state and push queue items.
``--ack-blocked`` permanently dismisses the current missing-chunk pairs (stored
in Redis) so later scans stay quiet; their upload-queue videos are not touched.
Never deletes videos or manifests, and skips a language that is already queued.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import redis.asyncio as aioredis

BLOCKED_ACK_KEY = "sv2:repair:blocked_ack"

from sever.core.contracts import validate_queue_item
from sever.core.queue_consumer import _canonical_queue_item


def _field(language: str, base: str) -> str:
    return base if language == "vi" else f"{base}:{language}"


def _has_queued(raw_items: list[bytes], item_id: str) -> bool:
    for raw in raw_items:
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if str(item.get("item_id") or "") == item_id:
            return True
    return False


async def _drop_queued(redis, queue: str, item_id: str) -> None:
    """Remove a stale queue item whose artifact now exists."""
    for raw in await redis.lrange(queue, 0, -1):
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if str(item.get("item_id") or "") == item_id:
            await redis.lrem(queue, 0, raw)


async def _enqueue(redis, queue: str, stage: str, item: dict) -> None:
    validate_queue_item(stage, item)
    payload = json.dumps(_canonical_queue_item(stage, item), sort_keys=True)
    await redis.lrem(queue, 0, payload)
    await redis.rpush(queue, payload)


async def repair(apply: bool, ack_blocked: bool = False) -> dict:
    redis = aioredis.from_url("redis://127.0.0.1:6379/0", decode_responses=True)
    try:
        jobs = [str(j) for j in await redis.smembers("jobs:all")]
        actions: list[dict] = []
        blocked: list[dict] = []
        dismissed: list[dict] = []

        publish_queue = await redis.lrange("queue:publish", 0, -1)
        concat_queue = await redis.lrange("queue:final_concat", 0, -1)

        for job_id in jobs:
            fields = await redis.hgetall(f"job:{job_id}")
            if fields.get("status") != "uploading":
                continue
            languages = json.loads(fields.get("target_languages") or '["vi"]')
            num_chunks = int(fields.get("num_chunks") or fields.get("total_chunks") or 0)
            for language in languages:
                final_path = fields.get(_field(language, "final_video_path")) or ""
                publish_state = fields.get(_field(language, "publish_state")) or ""
                if final_path and Path(final_path).exists():
                    if publish_state == "done":
                        continue
                    item_id = f"{job_id}:{language}"
                    action = {
                        "job_id": job_id,
                        "language": language,
                        "action": "publish",
                        "item_id": item_id,
                    }
                    actions.append(action)
                    if apply:
                        await _drop_queued(redis, "queue:final_concat", item_id)
                        concat_queue = await redis.lrange("queue:final_concat", 0, -1)
                    if apply and not _has_queued(publish_queue, item_id):
                        await redis.hset(f"job:{job_id}", _field(language, "publish_state"), "pending")
                        await _enqueue(
                            redis,
                            "queue:publish",
                            "publish",
                            {"job_id": job_id, "item_id": item_id, "language": language},
                        )
                        publish_queue = await redis.lrange("queue:publish", 0, -1)
                    continue

                missing_chunks = []
                for chunk_index in range(num_chunks):
                    chunk = await redis.hgetall(f"job:{job_id}:chunk:{chunk_index}")
                    overlay = chunk.get(_field(language, "overlay_chunk_path")) or ""
                    if not overlay or not Path(overlay).exists():
                        missing_chunks.append(chunk_index)
                if missing_chunks:
                    entry = {
                        "job_id": job_id,
                        "language": language,
                        "reason": "missing overlay chunks",
                        "chunks": missing_chunks[:20],
                        "total_missing": len(missing_chunks),
                    }
                    ack_id = f"{job_id}:{language}"
                    already_acked = bool(await redis.sismember(BLOCKED_ACK_KEY, ack_id))
                    if ack_blocked and not already_acked:
                        await redis.sadd(BLOCKED_ACK_KEY, ack_id)
                        already_acked = True
                    if already_acked:
                        dismissed.append(entry)
                        if apply:
                            await _drop_queued(redis, "queue:final_concat", ack_id)
                            concat_queue = await redis.lrange("queue:final_concat", 0, -1)
                        continue
                    blocked.append(entry)
                    if apply:
                        # Do not let the concat worker burn 10 retries on a
                        # chunk that no longer exists; this job needs a re-render.
                        await _drop_queued(redis, "queue:final_concat", f"{job_id}:{language}")
                        concat_queue = await redis.lrange("queue:final_concat", 0, -1)
                    continue

                item_id = f"{job_id}:{language}"
                actions.append({
                    "job_id": job_id,
                    "language": language,
                    "action": "final_concat",
                    "item_id": item_id,
                })
                if apply and not _has_queued(concat_queue, item_id):
                    await redis.hset(f"job:{job_id}", _field(language, "final_concat_state"), "pending")
                    await _enqueue(
                        redis,
                        "queue:final_concat",
                        "final_concat",
                        {"job_id": job_id, "item_id": item_id, "language": language},
                    )
                    concat_queue = await redis.lrange("queue:final_concat", 0, -1)

        return {"apply": apply, "actions": actions, "blocked": blocked,
                "counts": {"actions": len(actions), "blocked": len(blocked),
                           "dismissed": len(dismissed)}}
    finally:
        await redis.aclose()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write state and enqueue items")
    parser.add_argument(
        "--ack-blocked",
        action="store_true",
        help="dismiss current missing-chunk pairs so later scans do not report them",
    )
    args = parser.parse_args()
    result = asyncio.run(repair(args.apply, args.ack_blocked))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
