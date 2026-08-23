"""SQLite database module for sever application data.

Tables: settings, providers, render_profiles, browser_profiles, tts_voices, bilibili_cookies, playlists
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Sequence

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DB_PATH = _PROJECT_ROOT / "data" / "sever.db"

# ponytail: seed rows keep legacy voice_ids alive under the remote provider so
# profiles referencing BV074/BV075 keep working after the local TikTok TTS
# engine removal. Re-point at new remote voices when the remote catalog changes.
DEFAULT_TTS_VOICES = (
    ("BV074_streaming", "Giọng nữ Việt Nam", "vi-VN", "female", "remote:160115"),
    ("BV075_streaming", "Giọng nam Việt Nam", "vi-VN", "male", "remote:160115"),
)

_INIT_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    provider_type TEXT NOT NULL,
    base_url TEXT,
    api_key TEXT,
    cached_models TEXT DEFAULT '[]',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS render_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    config TEXT NOT NULL,
    enabled BOOLEAN DEFAULT 1,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS browser_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    platform TEXT,
    type TEXT,
    config TEXT DEFAULT '{}',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS tts_voices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voice_id TEXT NOT NULL UNIQUE,
    name TEXT,
    language TEXT,
    gender TEXT,
    provider TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bilibili_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    tier TEXT DEFAULT 'guest',
    status TEXT DEFAULT 'alive',
    last_checked DATETIME,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tiktok_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    status TEXT DEFAULT 'alive',
    group_name TEXT DEFAULT 'tts_pool',
    last_checked DATETIME,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled BOOLEAN DEFAULT 1,
    config TEXT DEFAULT '{}',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS playlist_videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id TEXT NOT NULL,
    video_id TEXT NOT NULL,
    video_title TEXT,
    video_url TEXT,
    position INTEGER DEFAULT 0,
    config TEXT DEFAULT '{}',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE,
    UNIQUE(playlist_id, video_id)
);

CREATE TABLE IF NOT EXISTS short_film_sources (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    render_profile_id TEXT,
    voice_id TEXT,
    target_channels TEXT DEFAULT '[]',
    status TEXT DEFAULT 'pending',
    full_series_video_path TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME
);
"""

_db_initialized = False
_db_lock = threading.Lock()


def _init_db_schema() -> None:
    global _db_initialized
    if _db_initialized:
        return
    with _db_lock:
        if _db_initialized:
            return
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(_DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(_INIT_SQL)
            _seed_default_tts_voices(conn)
            conn.commit()
            logger.info("SQLite database initialized at %s", _DB_PATH)
        finally:
            conn.close()
        _db_initialized = True


def _get_connection() -> sqlite3.Connection:
    _init_db_schema()
    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _seed_default_tts_voices(conn: sqlite3.Connection) -> None:
    existing = {
        row["voice_id"]
        for row in conn.execute("SELECT voice_id FROM tts_voices")
    }
    for voice_id, name, language, gender, provider in DEFAULT_TTS_VOICES:
        if voice_id in existing:
            continue
        conn.execute(
            """INSERT INTO tts_voices (voice_id, name, language, gender, provider)
               VALUES (?, ?, ?, ?, ?)""",
            (voice_id, name, language, gender, provider),
        )


def _close_connection() -> None:
    global _db_initialized
    _db_initialized = False


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    conn = _get_connection()
    try:
        yield conn
    finally:
        conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def json_loads(value: str | None) -> Any:
    if value is None:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None


class SettingsDB:
    @staticmethod
    def get(key: str) -> dict | None:
        with get_db() as conn:
            cur = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return json_loads(row["value"])

    @staticmethod
    def hydrated_shared_tier_configs() -> list[dict[str, Any]]:
        configs = SettingsDB.get("shared_tier_configs") or []
        hydrated: list[dict[str, Any]] = []
        for idx, raw_config in enumerate(configs):
            if not isinstance(raw_config, dict):
                continue
            config = dict(raw_config)
            provider_id = config.get("provider_id")
            if provider_id is not None:
                try:
                    provider = ProvidersDB.get(int(provider_id))
                except (TypeError, ValueError):
                    provider = None
                if provider is not None:
                    config["provider_name"] = provider.get("name")
                    config["base_url"] = provider.get("base_url") or ""
                    config["api_key"] = provider.get("api_key") or ""
            pname = config.get("provider_name") or config.get("provider") or f"p_{provider_id}"
            model = config.get("model") or "unknown"
            config["tier_key"] = f"{pname}:{model}:{idx}"
            hydrated.append(config)
        return hydrated

    @staticmethod
    def get_all() -> dict:
        with get_db() as conn:
            cur = conn.execute("SELECT key, value FROM settings")
            return {row["key"]: json_loads(row["value"]) for row in cur}

    @staticmethod
    def set(key: str, value: Any) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO settings (key, value, updated_at)
                   VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET
                   value = excluded.value, updated_at = excluded.updated_at""",
                (key, json_dumps(value), now_iso()),
            )
            conn.commit()

    @staticmethod
    def delete(key: str) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            conn.commit()


class ProvidersDB:
    @staticmethod
    def list() -> list[dict]:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM providers ORDER BY id")
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "provider_type": row["provider_type"],
                    "base_url": row["base_url"],
                    "api_key": row["api_key"],
                    "cached_models": json_loads(row["cached_models"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in cur
            ]

    @staticmethod
    def get(provider_id: int) -> dict | None:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM providers WHERE id = ?", (provider_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "provider_type": row["provider_type"],
                "base_url": row["base_url"],
                "api_key": row["api_key"],
                "cached_models": json_loads(row["cached_models"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def create(
        name: str,
        provider_type: str,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        upsert: bool = False,
    ) -> int:
        if upsert:
            existing = ProvidersDB.get_by_name_base_url(name, base_url or "")
            if existing is not None:
                return existing["id"]
        with get_db() as conn:
            cur = conn.execute(
                """INSERT INTO providers (name, provider_type, base_url, api_key)
                   VALUES (?, ?, ?, ?)""",
                (name, provider_type, base_url, api_key),
            )
            conn.commit()
            return cur.lastrowid

    @staticmethod
    def get_by_name_base_url(name: str, base_url: str) -> dict | None:
        with get_db() as conn:
            cur = conn.execute(
                "SELECT * FROM providers WHERE name = ? AND base_url = ?",
                (name, base_url),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return dict(row)

    @staticmethod
    def update(
        provider_id: int,
        name: str | None = None,
        provider_type: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        cached_models: list | None = None,
    ) -> None:
        with get_db() as conn:
            updates = []
            params = []
            if name is not None:
                updates.append("name = ?")
                params.append(name)
            if provider_type is not None:
                updates.append("provider_type = ?")
                params.append(provider_type)
            if base_url is not None:
                updates.append("base_url = ?")
                params.append(base_url)
            if api_key is not None:
                updates.append("api_key = ?")
                params.append(api_key)
            if cached_models is not None:
                updates.append("cached_models = ?")
                params.append(json_dumps(cached_models))
            if updates:
                updates.append("updated_at = ?")
                params.append(now_iso())
                params.append(provider_id)
                conn.execute(
                    f"UPDATE providers SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                conn.commit()

    @staticmethod
    def delete(provider_id: int) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
            conn.commit()


class RenderProfilesDB:
    @staticmethod
    def list() -> list[dict]:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM render_profiles ORDER BY name")
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "config": json_loads(row["config"]),
                    "enabled": bool(row["enabled"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in cur
            ]

    @staticmethod
    def get(profile_id: str) -> dict | None:
        with get_db() as conn:
            cur = conn.execute(
                "SELECT * FROM render_profiles WHERE id = ?", (profile_id,)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "config": json_loads(row["config"]),
                "enabled": bool(row["enabled"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def create(profile_id: str, name: str, config: dict, enabled: bool = True) -> None:
        RenderProfilesDB.upsert(profile_id, name, config, enabled=enabled)

    @staticmethod
    def upsert(profile_id: str, name: str, config: dict, enabled: bool = True) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO render_profiles (id, name, config, enabled, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   name = excluded.name,
                   config = excluded.config,
                   enabled = excluded.enabled,
                   updated_at = excluded.updated_at""",
                (profile_id, name, json_dumps(config), 1 if enabled else 0, now_iso()),
            )
            conn.commit()

    @staticmethod
    def update(profile_id: str, name: str | None = None, config: dict | None = None, enabled: bool | None = None) -> None:
        with get_db() as conn:
            updates = []
            params = []
            if name is not None:
                updates.append("name = ?")
                params.append(name)
            if config is not None:
                updates.append("config = ?")
                params.append(json_dumps(config))
            if enabled is not None:
                updates.append("enabled = ?")
                params.append(1 if enabled else 0)
            if updates:
                updates.append("updated_at = ?")
                params.append(now_iso())
                params.append(profile_id)
                conn.execute(
                    f"UPDATE render_profiles SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                conn.commit()

    @staticmethod
    def delete(profile_id: str) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM render_profiles WHERE id = ?", (profile_id,))
            conn.commit()


class BrowserProfilesDB:
    @staticmethod
    def list(type_filter: str | None = None) -> list[dict]:
        with get_db() as conn:
            if type_filter:
                cur = conn.execute(
                    "SELECT * FROM browser_profiles WHERE type = ? ORDER BY name",
                    (type_filter,),
                )
            else:
                cur = conn.execute("SELECT * FROM browser_profiles ORDER BY name")
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "platform": row["platform"],
                    "type": row["type"],
                    "config": json_loads(row["config"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in cur
            ]

    @staticmethod
    def get(profile_id: str) -> dict | None:
        with get_db() as conn:
            cur = conn.execute(
                "SELECT * FROM browser_profiles WHERE id = ?", (profile_id,)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "platform": row["platform"],
                "type": row["type"],
                "config": json_loads(row["config"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def create(profile_id: str, name: str, platform: str | None = None, type: str | None = None, config: dict | None = None) -> None:
        BrowserProfilesDB.upsert(profile_id, name, platform=platform, type=type, config=config)

    @staticmethod
    def upsert(
        profile_id: str,
        name: str,
        platform: str | None = None,
        type: str | None = None,
        config: dict | None = None,
    ) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO browser_profiles (id, name, platform, type, config, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   name = excluded.name,
                   platform = excluded.platform,
                   type = excluded.type,
                   config = excluded.config,
                   updated_at = excluded.updated_at""",
                (profile_id, name, platform, type, json_dumps(config or {}), now_iso()),
            )
            conn.commit()

    @staticmethod
    def update(profile_id: str, name: str | None = None, platform: str | None = None, type: str | None = None, config: dict | None = None) -> None:
        with get_db() as conn:
            updates = []
            params = []
            if name is not None:
                updates.append("name = ?")
                params.append(name)
            if platform is not None:
                updates.append("platform = ?")
                params.append(platform)
            if type is not None:
                updates.append("type = ?")
                params.append(type)
            if config is not None:
                updates.append("config = ?")
                params.append(json_dumps(config))
            if updates:
                updates.append("updated_at = ?")
                params.append(now_iso())
                params.append(profile_id)
                conn.execute(
                    f"UPDATE browser_profiles SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                conn.commit()

    @staticmethod
    def delete(profile_id: str) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM browser_profiles WHERE id = ?", (profile_id,))
            conn.commit()


class TTSVoicesDB:
    @staticmethod
    def list(provider: str | None = None) -> list[dict]:
        with get_db() as conn:
            if provider:
                cur = conn.execute(
                    "SELECT * FROM tts_voices WHERE provider = ? ORDER BY voice_id",
                    (provider,),
                )
            else:
                cur = conn.execute("SELECT * FROM tts_voices ORDER BY voice_id")
            return [
                {
                    "id": row["id"],
                    "voice_id": row["voice_id"],
                    "name": row["name"],
                    "language": row["language"],
                    "gender": row["gender"],
                    "provider": row["provider"],
                }
                for row in cur
            ]

    @staticmethod
    def create(
        voice_id: str,
        name: str | None = None,
        language: str | None = None,
        gender: str | None = None,
        provider: str | None = None,
    ) -> None:
        with get_db() as conn:
            try:
                conn.execute(
                    """INSERT INTO tts_voices (voice_id, name, language, gender, provider, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(voice_id) DO UPDATE SET
                       name = excluded.name,
                       language = excluded.language,
                       gender = excluded.gender,
                       provider = excluded.provider""",
                    (voice_id, name, language, gender, provider, now_iso()),
                )
                conn.commit()
            except sqlite3.OperationalError:
                # Fallback for older SQLite without UPSERT support
                conn.execute(
                    """INSERT OR REPLACE INTO tts_voices (voice_id, name, language, gender, provider, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (voice_id, name, language, gender, provider, now_iso()),
                )
                conn.commit()

    @staticmethod
    def delete(voice_id: int) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM tts_voices WHERE id = ?", (voice_id,))
            conn.commit()


class BilibiliAccountDB:
    @staticmethod
    def get(account_id: int) -> dict | None:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM bilibili_accounts WHERE id = ?", (account_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "data": json_loads(row["data"]),
                "tier": row["tier"],
                "status": row["status"],
                "last_checked": row["last_checked"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def list() -> list[dict]:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM bilibili_accounts")
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "data": json_loads(row["data"]),
                    "tier": row["tier"],
                    "status": row["status"],
                    "last_checked": row["last_checked"],
                    "updated_at": row["updated_at"],
                }
                for row in cur.fetchall()
            ]

    @staticmethod
    def add(name: str, data: dict, tier: str = "guest") -> int:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO bilibili_accounts (name, data, tier) VALUES (?, ?, ?)",
                (name, json_dumps(data), tier),
            )
            conn.commit()
            return cur.lastrowid

    @staticmethod
    def update_status(account_id: int, status: str) -> None:
        with get_db() as conn:
            conn.execute(
                "UPDATE bilibili_accounts SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_iso(), account_id),
            )
            conn.commit()

    @staticmethod
    def delete(account_id: int) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM bilibili_accounts WHERE id = ?", (account_id,))
            conn.commit()


class TikTokAccountDB:
    @staticmethod
    def get(account_id: int) -> dict | None:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM tiktok_accounts WHERE id = ?", (account_id,))
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "data": json_loads(row["data"]),
                "status": row["status"],
                "group_name": row["group_name"],
                "last_checked": row["last_checked"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def list(group_name: str | None = None) -> list[dict]:
        with get_db() as conn:
            if group_name:
                cur = conn.execute("SELECT * FROM tiktok_accounts WHERE group_name = ?", (group_name,))
            else:
                cur = conn.execute("SELECT * FROM tiktok_accounts")
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "data": json_loads(row["data"]),
                    "status": row["status"],
                    "group_name": row["group_name"],
                    "last_checked": row["last_checked"],
                    "updated_at": row["updated_at"],
                }
                for row in cur.fetchall()
            ]

    @staticmethod
    def add(name: str, data: dict, group_name: str = "tts_pool") -> int:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO tiktok_accounts (name, data, group_name) VALUES (?, ?, ?)",
                (name, json_dumps(data), group_name),
            )
            conn.commit()
            return cur.lastrowid

    @staticmethod
    def update_status(account_id: int, status: str) -> None:
        with get_db() as conn:
            conn.execute(
                "UPDATE tiktok_accounts SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_iso(), account_id),
            )
            conn.commit()

    @staticmethod
    def update_data(account_id: int, data: dict) -> None:
        with get_db() as conn:
            conn.execute(
                "UPDATE tiktok_accounts SET data = ?, updated_at = ? WHERE id = ?",
                (json_dumps(data), now_iso(), account_id),
            )
            conn.commit()

    @staticmethod
    def delete(account_id: int) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM tiktok_accounts WHERE id = ?", (account_id,))
            conn.commit()


class PlaylistsDB:
    @staticmethod
    def list() -> list[dict]:
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM playlists ORDER BY name")
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "enabled": bool(row["enabled"]),
                    "config": json_loads(row["config"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in cur
            ]

    @staticmethod
    def get(playlist_id: str) -> dict | None:
        with get_db() as conn:
            cur = conn.execute(
                "SELECT * FROM playlists WHERE id = ?", (playlist_id,)
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "name": row["name"],
                "enabled": bool(row["enabled"]),
                "config": json_loads(row["config"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def create(playlist_id: str, name: str, config: dict | None = None) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO playlists (id, name, config)
                   VALUES (?, ?, ?)""",
                (playlist_id, name, json_dumps(config or {})),
            )
            conn.commit()

    @staticmethod
    def update(playlist_id: str, name: str | None = None, enabled: bool | None = None, config: dict | None = None) -> None:
        with get_db() as conn:
            updates = []
            params = []
            if name is not None:
                updates.append("name = ?")
                params.append(name)
            if enabled is not None:
                updates.append("enabled = ?")
                params.append(1 if enabled else 0)
            if config is not None:
                updates.append("config = ?")
                params.append(json_dumps(config))
            if updates:
                updates.append("updated_at = ?")
                params.append(now_iso())
                params.append(playlist_id)
                conn.execute(
                    f"UPDATE playlists SET {', '.join(updates)} WHERE id = ?",
                    params,
                )
                conn.commit()

    @staticmethod
    def delete(playlist_id: str) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
            conn.commit()

    @staticmethod
    def list_videos(playlist_id: str) -> list[dict]:
        with get_db() as conn:
            cur = conn.execute(
                """SELECT * FROM playlist_videos
                   WHERE playlist_id = ? ORDER BY position""",
                (playlist_id,),
            )
            return [
                {
                    "id": row["id"],
                    "video_id": row["video_id"],
                    "video_title": row["video_title"],
                    "video_url": row["video_url"],
                    "position": row["position"],
                    "config": json_loads(row["config"]),
                    "created_at": row["created_at"],
                }
                for row in cur
            ]

    @staticmethod
    def add_video(
        playlist_id: str,
        video_id: str,
        video_title: str | None = None,
        video_url: str | None = None,
        position: int = 0,
        config: dict | None = None,
    ) -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO playlist_videos
                   (playlist_id, video_id, video_title, video_url, position, config)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(playlist_id, video_id) DO UPDATE SET
                   video_title = excluded.video_title,
                   video_url = excluded.video_url,
                   position = excluded.position,
                   config = excluded.config""",
                (playlist_id, video_id, video_title, video_url, position, json_dumps(config or {})),
            )
            conn.commit()

    @staticmethod
    def update_video(
        playlist_id: str,
        video_id: str,
        video_title: str | None = None,
        video_url: str | None = None,
        position: int | None = None,
        config: dict | None = None,
    ) -> None:
        with get_db() as conn:
            updates = []
            params = []
            if video_title is not None:
                updates.append("video_title = ?")
                params.append(video_title)
            if video_url is not None:
                updates.append("video_url = ?")
                params.append(video_url)
            if position is not None:
                updates.append("position = ?")
                params.append(position)
            if config is not None:
                updates.append("config = ?")
                params.append(json_dumps(config))
            if updates:
                params.extend([playlist_id, video_id])
                conn.execute(
                    f"""UPDATE playlist_videos SET {', '.join(updates)}
                       WHERE playlist_id = ? AND video_id = ?""",
                    params,
                )
                conn.commit()

    @staticmethod
    def remove_video(playlist_id: str, video_id: str) -> None:
        with get_db() as conn:
            conn.execute(
                "DELETE FROM playlist_videos WHERE playlist_id = ? AND video_id = ?",
                (playlist_id, video_id),
            )
            conn.commit()

    @staticmethod
    def reorder_videos(playlist_id: str, video_ids: list[str]) -> None:
        with get_db() as conn:
            for i, video_id in enumerate(video_ids):
                conn.execute(
                    "UPDATE playlist_videos SET position = ? WHERE playlist_id = ? AND video_id = ?",
                    (i, playlist_id, video_id),
                )
            conn.commit()