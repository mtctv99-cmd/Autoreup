from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis

from sever.core.keys import browser_profiles_all_key, browser_profile_key, tts_voices_all_key
from sever.data.db import BrowserProfilesDB, TTSVoicesDB
from sever.services.upload_schedule import schedule_from_config
from sever.config.static import get_f5_tts_root, get_omnivoice_root

logger = logging.getLogger(__name__)


def _slugify(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[àáạảãâầấậẩẫăằắặẳẵ]", "a", s)
    s = re.sub(r"[èéẹẻẽêềếệểễ]", "e", s)
    s = re.sub(r"[ìíịỉĩ]", "i", s)
    s = re.sub(r"[òóọỏõôồốộổỗơờớợởỡ]", "o", s)
    s = re.sub(r"[ùúụủũưừứựửữ]", "u", s)
    s = re.sub(r"[ỳýỵỷỹ]", "y", s)
    s = re.sub(r"[đ]", "d", s)
    s = re.sub(r"[^a-z0-9_-]", "_", s)
    s = re.sub(r"_+", "_", s)
    s = s.strip("_")
    return s or "voice"

FACEBOOK_PAGE_METADATA_FIELDS = (
    "facebook_role",
    "parent_profile_id",
    "page_id",
    "page_name",
    "page_url",
)

BROWSER_PROFILE_CONFIG_FIELDS = (
    "channel_name",
    "path",
    "profile_path",
    "schedule",
    "upload_window",
    "privacy",
    "tiktok_mode",
    "facebook_mode",
    "page_target",
    "tts_profile_id",
    "health",
    "has_cookies",
    "cookies_valid",
    "upload_ready",
    "tts_session_ready",
    "auth_source",
    "fanpage_ready",
    *FACEBOOK_PAGE_METADATA_FIELDS,
)


def flatten_browser_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
    channel_name = profile.get("channel_name") or config.get("channel_name") or profile.get("name") or profile.get("id", "")
    profile_path = profile.get("profile_path") or profile.get("path") or config.get("profile_path") or config.get("path") or ""
    upload_window = schedule_from_config(config)
    flattened = dict(profile)
    flattened.update(
        {
            "channel_name": channel_name,
            "profile_path": profile_path,
            "path": profile_path,
            "upload_window": upload_window if isinstance(upload_window, dict) else {},
            "schedule": upload_window if isinstance(upload_window, dict) else {},
            "privacy": profile.get("privacy") or config.get("privacy") or "public",
            "tiktok_mode": profile.get("tiktok_mode") or config.get("tiktok_mode") or "",
            "facebook_mode": profile.get("facebook_mode") or config.get("facebook_mode") or "placeholder",
            "page_target": profile.get("page_target") or config.get("page_target"),
            "tts_profile_id": profile.get("tts_profile_id") or config.get("tts_profile_id"),
            "health": profile.get("health") or config.get("health"),
            "has_cookies": profile.get("has_cookies") if "has_cookies" in profile else config.get("has_cookies"),
            "cookies_valid": profile.get("cookies_valid") if "cookies_valid" in profile else config.get("cookies_valid"),
            "upload_ready": profile.get("upload_ready") if "upload_ready" in profile else config.get("upload_ready"),
            "tts_session_ready": profile.get("tts_session_ready") if "tts_session_ready" in profile else config.get("tts_session_ready"),
            "auth_source": profile.get("auth_source") or config.get("auth_source"),
            "fanpage_ready": profile.get("fanpage_ready") if "fanpage_ready" in profile else config.get("fanpage_ready"),
        }
    )
    for key in FACEBOOK_PAGE_METADATA_FIELDS:
        flattened[key] = profile.get(key) if key in profile else config.get(key)
    return flattened


def upload_target_from_browser_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    flattened = flatten_browser_profile(profile)
    platform = str(flattened.get("platform") or "")
    enabled = flattened.get("enabled", True) is not False
    target = {
        "enabled": enabled,
        "platform": platform,
        "channel_name": str(flattened.get("channel_name") or flattened.get("id") or ""),
        "profile_path": str(flattened.get("profile_path") or ""),
        "upload_window": flattened.get("upload_window") if isinstance(flattened.get("upload_window"), dict) else {},
        "privacy": str(flattened.get("privacy") or "public"),
        "tiktok_mode": str(flattened.get("tiktok_mode") or ""),
        "facebook_mode": str(flattened.get("facebook_mode") or "placeholder"),
    }
    if platform.lower() == "tiktok":
        target["browser_profile_id"] = str(flattened.get("id") or "")
        for key in ("tts_profile_id", "upload_ready", "tts_session_ready", "auth_source", "has_cookies", "cookies_valid"):
            value = flattened.get(key)
            if value is not None:
                target[key] = value
    if platform.lower() == "facebook":
        facebook_role = str(flattened.get("facebook_role") or "")
        target["enabled"] = enabled and facebook_role != "login" and flattened.get("fanpage_ready") is True
        target["browser_profile_id"] = str(flattened.get("id") or "")
        for key in ("page_target", "fanpage_ready", "has_cookies", "cookies_valid", *FACEBOOK_PAGE_METADATA_FIELDS):
            value = flattened.get(key)
            if value is not None:
                target[key] = value
    return target


class ProfileService:
    """Service for managing Browser Profiles and TTS Voices."""

    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def seed_browser_profiles(self) -> int:
        """Seed Redis browser profiles from SQLite (startup migration). No-op if Redis already has profiles."""
        all_ids = await self.redis.smembers(browser_profiles_all_key())
        if all_ids:
            return 0
        legacy_profiles = BrowserProfilesDB.list()
        for p in legacy_profiles:
            await self.save_browser_profile(p)
        logger.info("Seeded %d browser profiles from SQLite into Redis", len(legacy_profiles))
        return len(legacy_profiles)

    async def list_browser_profiles(self, type_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        """List browser profiles from Redis. Returns empty list if none seeded yet."""
        all_ids = await self.redis.smembers(browser_profiles_all_key())

        profiles = []
        for pid in all_ids:
            pid_str = pid.decode() if isinstance(pid, bytes) else pid
            raw = await self.redis.hgetall(browser_profile_key(pid_str))
            if not raw:
                continue
            
            profile = {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw.items()
            }

            if "config" in profile:
                try:
                    profile["config"] = json.loads(profile["config"])
                except json.JSONDecodeError:
                    profile["config"] = {}

            profile = flatten_browser_profile(profile)

            if type_filter and profile.get("type") != type_filter:
                continue

            profiles.append(profile)

        return sorted(profiles, key=lambda x: x.get("name", ""))

    async def save_browser_profile(self, profile: Dict[str, Any]):
        """Save a browser profile to Redis."""
        pid = profile["id"]
        key = browser_profile_key(pid)

        config = dict(profile.get("config", {}) if isinstance(profile.get("config"), dict) else {})
        for config_key in BROWSER_PROFILE_CONFIG_FIELDS:
            if config_key in profile and profile[config_key] is not None:
                config[config_key] = profile[config_key]

        data = {
            "id": pid,
            "name": profile.get("name", ""),
            "platform": profile.get("platform", ""),
            "type": profile.get("type", ""),
            "config": json.dumps(config)
        }

        await self.redis.hset(key, mapping=data)
        await self.redis.sadd(browser_profiles_all_key(), pid)

    async def list_voices(self) -> List[Dict[str, Any]]:
        """List available TTS voices."""
        return TTSVoicesDB.list()

    _VOICE_REF_DIRS = {
        "f5": "f5_voice_refs",
        "omnivoice": "voice_refs",
    }

    def _voice_ref_root(self, engine: str) -> Path:
        if engine == "f5":
            return Path(get_f5_tts_root()) / self._VOICE_REF_DIRS[engine]
        if engine == "omnivoice":
            return Path(get_omnivoice_root()) / self._VOICE_REF_DIRS[engine]
        raise ValueError(f"Unsupported voice clone engine: {engine}")

    async def create_voice(
        self, name: str, audio_data: bytes, text: Optional[str] = None, engine: str = "f5", language: Optional[str] = None
    ) -> Dict[str, Any]:
        """Create a new voice clone from uploaded audio + optional transcript."""
        engine = (engine or "f5").strip().lower()
        voice_id = _slugify(name)
        ref_dir = self._voice_ref_root(engine) / voice_id
        ref_dir.mkdir(parents=True, exist_ok=True)

        # Write uploaded audio to temp file, then convert to WAV
        tmp_dir = ref_dir / ".tmp"
        tmp_dir.mkdir(exist_ok=True)
        tmp_input = tmp_dir / "input"
        tmp_input.write_bytes(audio_data)

        audio_path = ref_dir / "ref.wav"
        from sever.core.ffmpeg import FFmpegRunner
        runner = FFmpegRunner()
        proc = await asyncio.create_subprocess_exec(
            runner.ffmpeg_path, "-y", "-i", str(tmp_input),
            "-acodec", "pcm_s16le", "-ar", "24000", "-ac", "1",
            str(audio_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()

        # Cleanup temp
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)

        if not audio_path.exists():
            raise RuntimeError(f"Failed to convert audio to WAV for voice '{name}'")

        text_path = ref_dir / "ref.txt"
        if text:
            text_path.write_text(text.strip(), encoding="utf-8")
        else:
            text_path.write_text("", encoding="utf-8")

        # Seed into SQLite
        existing = TTSVoicesDB.list()
        if not any(v["voice_id"] == voice_id for v in existing):
            TTSVoicesDB.create(
                voice_id=voice_id,
                name=name,
                language=language or "multi",
                provider=engine,
            )

        logger.info("Created voice clone: %s (voice_id=%s, engine=%s)", name, voice_id, engine)
        return {"voice_id": voice_id, "name": name, "provider": engine, "language": language or ""}

    async def delete_voice(self, voice_id: str) -> bool:
        """Delete a voice clone by voice_id."""
        # Remove from SQLite
        voices = TTSVoicesDB.list()
        row_id = None
        for v in voices:
            if v["voice_id"] == voice_id:
                row_id = v["id"]
                break
        if row_id is not None:
            TTSVoicesDB.delete(row_id)

        # Remove files from every known clone engine path so legacy rows stay deletable.
        for engine in self._VOICE_REF_DIRS:
            ref_dir = self._voice_ref_root(engine) / voice_id
            if not ref_dir.exists():
                continue
            import shutil
            shutil.rmtree(ref_dir)
            logger.info("Deleted voice clone files: %s", ref_dir)

        logger.info("Deleted voice clone: %s", voice_id)
        return True
