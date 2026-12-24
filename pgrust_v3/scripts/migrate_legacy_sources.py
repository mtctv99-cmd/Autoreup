#!/usr/bin/env python3
"""Migrate legacy short-film/playlist watcher sources into Autoreup V2 PG.

Reads legacy SQLite + Redis read-only and inserts series, discovery_cursors,
and already-seen discovery_items (marked skipped) so the V2 scanner does not
re-create old episodes. Requires redis (legacy venv) and psql via docker exec.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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


def parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(v) for v in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(v) for v in parsed]
        except ValueError:
            pass
    return []


def parse_int(raw: Any, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def boolish(raw: Any, default: bool = True) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return default


def load_languages(sqlite_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        for row in conn.execute("SELECT id, config FROM browser_profiles"):
            try:
                cfg = json.loads(row["config"] or "{}")
            except ValueError:
                cfg = {}
            lang = str(cfg.get("language") or "").strip().lower()
            if lang:
                out[str(row["id"])] = lang.split("-")[0]
    finally:
        conn.close()
    return out


def load_short_films(sqlite_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM short_film_sources ORDER BY created_at")]
    finally:
        conn.close()


def collect_episodes(redis_client: Any, queue_key: str, seen_key: str) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for raw in redis_client.lrange(queue_key, 0, -1):
        try:
            item = json.loads(raw)
            if not isinstance(item, dict):
                continue
        except ValueError:
            item = {"identity": raw}
        ident = str(item.get("identity") or item.get("bvid") or "").strip()
        if not ident:
            continue
        episode_url = str(item.get("url") or "").strip()
        bvid = str(item.get("bvid") or ident.split("?")[0]).strip()
        if not episode_url and bvid:
            episode_url = f"https://www.bilibili.com/video/{ident}"
        by_id[ident] = {
            "identity": ident,
            "bvid": bvid,
            "episode": parse_int(item.get("episode"), 0) or None,
            "title": str(item.get("title") or ""),
            "url": episode_url,
            "duration": parse_int(item.get("duration"), 0) or None,
            "order_index": parse_int(item.get("order_index"), 0),
            "legacy_status": str(item.get("watcher_status") or item.get("status") or "queued"),
        }
    for raw_seen in redis_client.smembers(seen_key):
        ident = str(raw_seen or "").strip()
        if not ident or ident in by_id:
            continue
        bvid = ident.split("?")[0]
        by_id[ident] = {
            "identity": ident,
            "bvid": bvid,
            "episode": parse_int(re.search(r"[?&]p=(\d+)", ident).group(1)) if re.search(r"[?&]p=(\d+)", ident) else None,
            "title": "",
            "url": f"https://www.bilibili.com/video/{ident}",
            "duration": None,
            "order_index": len(by_id),
            "legacy_status": "seen",
        }
    return list(by_id.values())


def target_languages(channels: list[str], languages: dict[str, str]) -> list[str]:
    langs: list[str] = []
    for channel in channels:
        lang = languages.get(channel)
        if lang and lang not in langs:
            langs.append(lang)
    return langs or ["vi"]


def build_rows(
    sqlite_path: Path,
    redis_client: Any,
) -> list[dict[str, Any]]:
    languages = load_languages(sqlite_path)
    sources: list[dict[str, Any]] = []

    for row in load_short_films(sqlite_path):
        sid = str(row["id"])
        channels = parse_json_list(row.get("target_channels"))
        excluded = [int(x) for x in parse_json_list(row.get("excluded_episodes")) if str(x).isdigit()]
        scan_meta = redis_client.hgetall(f"watcher:short_film:{sid}:scan") or {}
        episodes = collect_episodes(
            redis_client,
            f"source:shortfilm:{sid}:queue",
            f"source:shortfilm:{sid}:seen",
        )
        sources.append(
            {
                "kind": "short_film",
                "id": sid,
                "name": str(row.get("name") or f"Short Film {sid}"),
                "url": str(row.get("url") or ""),
                "anchor_url": str(row.get("url") or ""),
                "voice_id": row.get("voice_id") or "",
                "target_channels": channels,
                "languages": target_languages(channels, languages),
                "excluded_episodes": excluded,
                "intro_trim_seconds": float(row.get("intro_trim_seconds") or 0.0),
                "status": str(row.get("status") or "queued"),
                "enabled": True,
                "scan_interval": 1800,
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
                "last_scan": scan_meta.get("last_scan"),
                "episodes": episodes,
            }
        )

    playlist_ids = sorted(str(x) for x in redis_client.smembers("source:playlist:all"))
    for sid in playlist_ids:
        meta = redis_client.hgetall(f"source:playlist:{sid}") or {}
        if not meta:
            continue
        channels = parse_json_list(meta.get("target_channels"))
        episodes = collect_episodes(
            redis_client,
            f"source:playlist:{sid}:queue",
            f"source:playlist:{sid}:seen",
        )
        status = str(meta.get("status") or "ready")
        enabled = boolish(meta.get("active"), True) and status.lower() not in ("disabled", "paused", "archived")
        sources.append(
            {
                "kind": "playlist",
                "id": sid,
                "name": str(meta.get("name") or meta.get("title") or sid),
                "url": str(meta.get("url") or meta.get("source_url") or ""),
                "anchor_url": str(meta.get("anchor_url") or meta.get("url") or meta.get("source_url") or ""),
                "voice_id": str(meta.get("voice_id") or ""),
                "target_channels": channels,
                "languages": target_languages(channels, languages),
                "excluded_episodes": [],
                "intro_trim_seconds": 0.0,
                "status": status,
                "enabled": enabled,
                "scan_interval": parse_int(meta.get("scan_interval"), 1800),
                "created_at": meta.get("created_at"),
                "updated_at": meta.get("updated_at") or meta.get("created_at"),
                "last_scan": meta.get("last_scan"),
                "episodes": episodes,
                "profile_id": str(meta.get("profile_id") or ""),
                "render_profile_id": str(meta.get("render_profile_id") or "0"),
            }
        )
    return sources


def build_sql(sources: list[dict[str, Any]], due_offset_secs: int) -> str:
    now = datetime.now(timezone.utc)
    lines = ["BEGIN;"]
    for index, src in enumerate(sources):
        sid = src["id"]
        name = src["name"]
        kind = src["kind"]
        series_config = {
            "url": src["url"],
            "name": name,
            "voice_id": src.get("voice_id") or "",
            "target_channels": src["target_channels"],
            "excluded_episodes": src["excluded_episodes"],
            "intro_trim_seconds": src["intro_trim_seconds"],
            "status": src["status"],
            "profile_id": src.get("profile_id", ""),
            "render_profile_id": src.get("render_profile_id", "0"),
            "scan_interval": src["scan_interval"],
            "workflow_mode": "tts_dubbed",
            "legacy": True,
        }
        cursor_config = {
            "workflow_mode": "tts_dubbed",
            "num_chunks": 0,
            "target_languages": src["languages"],
            "target_channels": src["target_channels"],
            "voice_id": src.get("voice_id") or "",
            "excluded_episodes": src["excluded_episodes"],
            "name": name,
            "legacy": True,
        }
        next_scan = now + timedelta(seconds=due_offset_secs + index * 20)
        lines.append(
            "INSERT INTO series (series_key, title, content_type, subtitle_policy, config, created_at, updated_at) "
            f"VALUES ({q(sid)}, {q(name)}, {q(kind)}, 'keep', {qjson(series_config)}, "
            f"{qts(src.get('created_at'))}, {qts(src.get('updated_at'))}) "
            "ON CONFLICT (series_key) DO NOTHING;"
        )
        lines.append(
            "INSERT INTO discovery_cursors "
            "(source_id, source_type, canonical_url, anchor_url, cursor_token, enabled, drip_interval_secs, "
            "last_scanned_at, next_scan_at, config, updated_at) VALUES ("
            f"{q(sid)}, {q(kind)}, {q(src['url'])}, {q(src.get('anchor_url') or src['url'])}, '', "
            f"{q('true' if src['enabled'] else 'false')}, {int(src['scan_interval'])}, "
            f"{qts(src.get('last_scan'))}, {q(next_scan.isoformat())}::timestamptz, {qjson(cursor_config)}, now()) "
            "ON CONFLICT (source_id) DO NOTHING;"
        )
        for ep in src["episodes"]:
            payload = {
                "legacy": True,
                "legacy_status": ep.get("legacy_status", "queued"),
                "bvid": ep.get("bvid", ""),
                "order_index": ep.get("order_index", 0),
            }
            if ep.get("duration"):
                payload["duration"] = ep["duration"]
                payload["duration_ms"] = ep["duration"] * 1000
            episode_num = f"{int(ep['episode'])}" if ep.get("episode") else "NULL"
            lines.append(
                "INSERT INTO discovery_items "
                "(source_id, external_episode_id, episode_number, title, episode_url, subtitle_policy, status, payload, discovered_at) VALUES ("
                f"{q(sid)}, {q(ep['identity'])}, {episode_num}, {q(ep.get('title') or '')}, "
                f"{q(ep.get('url') or '')}, 'keep', 'skipped', {qjson(payload)}, {qts(src.get('created_at'))}) "
                "ON CONFLICT (source_id, external_episode_id, subtitle_policy) DO NOTHING;"
            )
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--sqlite",
        type=Path,
        default=Path("/media/reup/Data_sv4/SVRV/sever_v2/sever/data/sever.db"),
    )
    parser.add_argument("--redis-host", default="127.0.0.1")
    parser.add_argument("--redis-port", type=int, default=6379)
    parser.add_argument(
        "--psql",
        default="docker exec -i pgrust-v3-prod-pg psql -U pgrust -d pgrust_prod -v ON_ERROR_STOP=1 -X -q",
    )
    parser.add_argument("--due-offset-secs", type=int, default=300)
    parser.add_argument("--sql-out", type=Path, default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    import redis  # legacy venv supplies this; never store credentials in script

    r = redis.Redis(host=args.redis_host, port=args.redis_port, decode_responses=True)
    sources = build_rows(args.sqlite, r)
    sql = build_sql(sources, args.due_offset_secs)
    summary = {
        "sources": len(sources),
        "short_films": sum(1 for s in sources if s["kind"] == "short_film"),
        "playlists": sum(1 for s in sources if s["kind"] == "playlist"),
        "enabled_sources": sum(1 for s in sources if s["enabled"]),
        "seeded_skipped_episodes": sum(len(s["episodes"]) for s in sources),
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
