"""Idempotent legacy SQLite/manifest-to-PostgreSQL migration & dry-run validator (T20)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

SAFE_SECRET_KEYS = ("api_key", "apiKey", "secret", "password", "token", "cookies", "sessionid")


def scrub_secret_fields(obj: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in obj.items():
        if k in SAFE_SECRET_KEYS or k.lower().endswith("_key") or k.lower().endswith("_secret"):
            out[k] = ""
        else:
            out[k] = v
    return out


def inspect_legacy_sources(sqlite_path: Path, manifest_path: Path | None = None) -> dict[str, Any]:
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"legacy SQLite DB not found: {sqlite_path}")
    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        summary: dict[str, Any] = {"tables": sorted(tables), "counts": {}, "records": {}}
        for tbl in ("tts_voices", "providers", "jobs", "playlists", "browser_profiles", "upload_queue"):
            if tbl in tables:
                rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{tbl}"').fetchall()]
                summary["counts"][tbl] = len(rows)
                summary["records"][tbl] = [scrub_secret_fields(r) for r in rows]
            else:
                summary["counts"][tbl] = 0
                summary["records"][tbl] = []
    finally:
        conn.close()

    manifest_entries: list[dict[str, Any]] = []
    if manifest_path is not None and manifest_path.is_file():
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = raw if isinstance(raw, list) else raw.get("entries", [])
        if isinstance(entries, list):
            manifest_entries = [scrub_secret_fields(e) for e in entries if isinstance(e, dict)]
    summary["counts"]["manifest_entries"] = len(manifest_entries)
    summary["records"]["manifest_entries"] = manifest_entries
    return summary


def migrate_to_postgres(
    summary: dict[str, Any],
    database_url: str,
    *,
    dry_run: bool = True,
) -> dict[str, int]:
    inserted = {"tts_voices": 0, "providers": 0, "jobs": 0, "browser_profiles": 0, "delivery_items": 0}
    if dry_run:
        return inserted

    import psycopg2  # optional when live PG python driver installed

    with psycopg2.connect(database_url) as conn, conn.cursor() as cur:
        for p in summary["records"]["providers"]:
            pid = str(p.get("id") or p.get("provider_id") or p.get("name") or "")
            if not pid:
                continue
            cur.execute(
                "INSERT INTO provider_configs (provider_id, name, provider_type, role_tier, base_url, model_id, secret_ref, enabled) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (provider_id) DO NOTHING",
                (
                    pid,
                    str(p.get("name") or pid),
                    str(p.get("provider_type") or p.get("type") or "llm"),
                    str(p.get("role_tier") or "balanced"),
                    str(p.get("base_url") or ""),
                    str(p.get("model") or p.get("model_id") or ""),
                    f"env:AUTOREUP_PROVIDER_{re.sub(r'[^A-Za-z0-9_]', '_', pid).upper()}_KEY",
                    bool(p.get("enabled", True)),
                ),
            )
            inserted["providers"] += cur.rowcount

        for v in summary["records"]["tts_voices"]:
            vid = str(v.get("voice_id") or v.get("id") or "")
            if not vid:
                continue
            cur.execute(
                "INSERT INTO tts_voices (voice_id, engine, name, language, enabled) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (voice_id) DO NOTHING",
                (
                    vid,
                    str(v.get("engine") or "piper"),
                    str(v.get("name") or vid),
                    str(v.get("language") or "vi"),
                    bool(v.get("enabled", True)),
                ),
            )
            inserted["tts_voices"] += cur.rowcount

        for j in summary["records"]["jobs"]:
            jid = str(j.get("job_id") or j.get("id") or "")
            if not jid:
                continue
            langs = j.get("target_languages") or '["vi"]'
            if isinstance(langs, str):
                try:
                    json.loads(langs)
                except ValueError:
                    langs = '["vi"]'
            else:
                langs = json.dumps(langs)
            cur.execute(
                "INSERT INTO jobs (job_id, source_url, title, target_languages, num_chunks, remaining_chunks) "
                "VALUES (%s, %s, %s, %s::jsonb, %s, %s) ON CONFLICT (job_id) DO NOTHING",
                (
                    jid,
                    str(j.get("source_url") or "legacy.mp4"),
                    str(j.get("title") or jid),
                    langs,
                    int(j.get("num_chunks") or 1),
                    int(j.get("remaining_chunks") or 0),
                ),
            )
            inserted["jobs"] += cur.rowcount
    return inserted


def main() -> int:
    parser = argparse.ArgumentParser(description="Autoreup legacy SQLite -> PostgreSQL migration tool")
    parser.add_argument("--sqlite", required=True, type=Path)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--apply", action="store_true", help="Apply idempotent inserts to PostgreSQL")
    args = parser.parse_args()

    summary = inspect_legacy_sources(args.sqlite, args.manifest)
    inserted = migrate_to_postgres(summary, args.database_url, dry_run=not args.apply)
    print(json.dumps({"dry_run": not args.apply, "counts": summary["counts"], "inserted": inserted}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
