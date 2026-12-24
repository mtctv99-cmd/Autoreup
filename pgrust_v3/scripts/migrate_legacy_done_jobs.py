#!/usr/bin/env python3
"""Migrate ONLY completed/uploaded legacy Redis jobs into Autoreup V2 Postgres.

Reads legacy Redis read-only. Skips pending, queued, running, uploading, failed,
upload_failed, cancelled jobs and empty upload-only stubs missing video_url/title.
Inserts ZERO stage_tasks so V2 workers never re-process historical jobs.
"""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def q(value: Any) -> str:
    if value is None:
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def qjson(value: Any) -> str:
    return q(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) + "::jsonb"


def qts(value: Any) -> str:
    if not value:
        return "now()"
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return "now()"
    return q(text) + "::timestamptz"


def parse_int(raw: Any, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def parse_lang_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        vals = [str(x).strip().lower() for x in raw if str(x).strip()]
        return vals or ["vi"]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                vals = [str(x).strip().lower() for x in parsed if str(x).strip()]
                if vals:
                    return vals
        except ValueError:
            pass
    return ["vi"]


def collect_done_jobs(redis_client: Any) -> tuple[list[dict[str, Any]], dict[str, int]]:
    stats: dict[str, int] = {"scanned": 0, "skipped_status": 0, "skipped_stub": 0}
    out: list[dict[str, Any]] = []
    for key in redis_client.scan_iter("job:*", count=500):
        if key.count(":") != 1:
            continue
        if redis_client.type(key) != "hash":
            continue
        stats["scanned"] += 1
        data = redis_client.hgetall(key)
        status = str(data.get("status") or "").strip().lower()
        if status not in ("uploaded", "completed", "done"):
            stats["skipped_status"] += 1
            continue
        source_url = str(data.get("video_url") or data.get("source_url") or "").strip()
        title = str(data.get("translated_title") or data.get("title") or "").strip()
        if not source_url:
            stats["skipped_stub"] += 1
            continue
        job_id = str(data.get("job_id") or key.split(":", 1)[1]).strip()
        if not job_id:
            stats["skipped_stub"] += 1
            continue
        langs = parse_lang_list(data.get("target_languages"))
        num_chunks = max(parse_int(data.get("num_chunks"), 1), 1)
        out.append(
            {
                "job_id": job_id,
                "source_url": source_url,
                "title": title or job_id,
                "original_title": str(data.get("title") or title or job_id),
                "translated_title": str(data.get("translated_title") or title or job_id),
                "source_language": str(data.get("source_language") or "zh").strip() or "zh",
                "target_languages": langs,
                "content_type": str(data.get("download_type") or data.get("source_kind") or "video")[:32],
                "voice_id": str(data.get("voice_id") or "").strip() or None,
                "num_chunks": num_chunks,
                "created_at": data.get("created_at") or data.get("updated_at"),
                "updated_at": data.get("updated_at") or data.get("created_at"),
            }
        )
    out.sort(key=lambda j: j["job_id"])
    return out, stats


def build_sql(jobs: list[dict[str, Any]]) -> str:
    lines = ["BEGIN;"]
    for j in jobs:
        lines.append(
            "INSERT INTO jobs ("
            "job_id, source_url, content_type, title, original_title, status, "
            "is_paused, orchestrator, source_language, target_languages, voice_id, "
            "num_chunks, remaining_chunks, job_init_state, metadata_state, "
            "download_state, watermark_state, audio_chunk_state, thumbnail_state, "
            "graph_v1, created_at, updated_at"
            ") VALUES ("
            f"{q(j['job_id'])}, {q(j['source_url'])}, {q(j['content_type'])}, "
            f"{q(j['title'])}, {q(j['original_title'])}, 'uploaded', "
            f"false, 'legacy_done', {q(j['source_language'])}, {qjson(j['target_languages'])}, "
            f"{q(j['voice_id'])}, {int(j['num_chunks'])}, 0, "
            "'done', 'done', 'done', 'done', 'done', 'done', "
            f"false, {qts(j['created_at'])}, {qts(j['updated_at'])}"
            ") ON CONFLICT (job_id) DO NOTHING;"
        )
        for lang in j["target_languages"]:
            lines.append(
                "INSERT INTO job_language_states ("
                "job_id, language, translated_title, translate_state, "
                "final_concat_state, publish_state, queued_for_upload, updated_at"
                ") VALUES ("
                f"{q(j['job_id'])}, {q(lang)}, {q(j['translated_title'])}, "
                f"'done', 'done', 'uploaded', false, {qts(j['updated_at'])}"
                ") ON CONFLICT (job_id, language) DO NOTHING;"
            )
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--redis-host", default="127.0.0.1")
    parser.add_argument("--redis-port", type=int, default=6379)
    parser.add_argument(
        "--psql",
        default="docker exec -i pgrust-v3-prod-pg psql -U pgrust -d pgrust_prod -v ON_ERROR_STOP=1 -X -q",
    )
    parser.add_argument("--sql-out", type=Path, default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    import redis

    client = redis.Redis(host=args.redis_host, port=args.redis_port, decode_responses=True)
    jobs, stats = collect_done_jobs(client)
    sql = build_sql(jobs)
    summary = {
        **stats,
        "done_jobs_to_migrate": len(jobs),
        "sql_bytes": len(sql.encode("utf-8")),
        "apply": args.apply,
    }
    print(json.dumps(summary, ensure_ascii=False))
    if args.sql_out:
        args.sql_out.write_text(sql, encoding="utf-8")
    if not args.apply:
        return 0
    proc = subprocess.run(
        shlex.split(args.psql),
        input=sql,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        print(proc.stdout, file=sys.stderr)
        print(proc.stderr, file=sys.stderr)
        return proc.returncode
    print("applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
