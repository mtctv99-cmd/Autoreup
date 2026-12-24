import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.migrate_legacy_to_pg import inspect_legacy_sources, migrate_to_postgres


class LegacyMigrationTests(unittest.TestCase):
    def test_t20_dry_run_and_secret_scrubbing_on_legacy_sqlite_and_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "legacy.db"
            manifest = root / "manifest.json"
            conn = sqlite3.connect(db)
            try:
                conn.execute(
                    "CREATE TABLE providers (provider_id TEXT, name TEXT, base_url TEXT, api_key TEXT)"
                )
                conn.execute(
                    "CREATE TABLE tts_voices (voice_id TEXT, engine TEXT, name TEXT, language TEXT)"
                )
                conn.execute(
                    "INSERT INTO providers VALUES ('p1', 'Lab LLM', 'http://127.0.0.1:20128/v1', 'sk-secret-do-not-leak')"
                )
                conn.execute(
                    "INSERT INTO tts_voices VALUES ('ngoc_huyen', 'piper', 'Ngoc Huyen', 'vi')"
                )
                conn.commit()
            finally:
                conn.close()
            manifest.write_text(
                json.dumps({"entries": [{"job_id": "j1", "destination": "yt_1", "token": "secret_tok"}]}),
                encoding="utf-8",
            )

            summary = inspect_legacy_sources(db, manifest)
            self.assertEqual(summary["counts"]["providers"], 1)
            self.assertEqual(summary["counts"]["tts_voices"], 1)
            self.assertEqual(summary["counts"]["manifest_entries"], 1)
            self.assertEqual(summary["records"]["providers"][0]["api_key"], "")
            self.assertEqual(summary["records"]["manifest_entries"][0]["token"], "")

            dry = migrate_to_postgres(summary, "", dry_run=True)
            self.assertEqual(dry["providers"], 0)
