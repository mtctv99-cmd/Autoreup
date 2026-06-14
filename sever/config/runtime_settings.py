from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sever.config.schemas import frontend_editable_settings, validate_business_settings

if TYPE_CHECKING:
    from sever.config.activation import ConfigActivationRecord

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DATA_DIR = _PROJECT_ROOT / "data"
_CONFIG_DIR = _DATA_DIR / "config"
_RUNTIME_SETTINGS_PATH = _CONFIG_DIR / "sever_settings.json"
_DEFAULT_RUNTIME_SETTINGS: dict[str, Any] = {
    "workers": {
        "BILIBILI_TIER_CONFIG": {
            "metadata": "guest",
            "download": "vip",
            "source_scan": "vip",
        },
    },
    "profiles": {},
    "render_profiles": {},
    "publish": {"channels": {}},
    "defaults": {"render_profile_id": "", "voice_id": "", "upload_immediately": False},
}
_TOP_LEVEL_SETTINGS_SECTIONS = frozenset(_DEFAULT_RUNTIME_SETTINGS)

_DEFAULT_RENDER_PROFILE: dict[str, Any] = {
    "sync": {
        "pre_slow_ratio": 0.95,
        "max_additional_speed": 2.0,
        "min_additional_speed": 0.5,
        "safe_margin_seconds": 0.1,
        "silence_threshold_db": -40,
    },
    "subtitle": {
        "font_family": "Arial",
        "font_size": 48,
        "font_color": "#FFFFFF",
        "secondary_color": "#000000",
        "outline_color": "#000000",
        "back_color": "#80000000",
        "outline_width": 2,
        "shadow": 2,
        "position": "bottom",
        "alignment": "center",
        "margin_v": 50,
        "margin_l": 20,
        "margin_r": 20,
        "bold": True,
        "italic": False,
        "underline": False,
        "strikeout": False,
        "scale_x": 100,
        "scale_y": 100,
        "spacing": 0,
        "angle": 0,
        "border_style": 1,
        "encoding": 1,
    },
    "encoder": {
        "use_gpu": False,
        "preset": "p4",
        "crf": 26,
        "audio_bitrate": "160k",
        "fps": 30,
    },
    "background_audio": {
        "enabled": True,
        "volume": "-30dB",
    },
    "output_scale": 480,
    "orientation": "horizontal",
    "zoom": 1.0,
    "flip": False,
    "background_blur": True,
    "blur_regions": [],
    "logo": {
        "enabled": True,
        "path": "data/assets/logo.png",
        "scale": 0.4,
        "opacity": 0.6,
        "position": "top-right",
        "margin_h": 20,
        "margin_v": 20,
    },
    "lip_sync": {"enabled": False},
    "workflow": {"mode": "tts_dubbed"},
    "final_speed": 1.0,
    "render_engine": "legacy_concat",
    "overlay": {
        "max_atempo": 1.15,
        "min_gap_keep_ms": 200,
        "mute_original_in_speech": True,
    },
}


class ConfigClass(str, Enum):
    SYSTEM = "system"
    RUNTIME_CONTROL = "runtime_control"
    BUSINESS_PROFILE = "business_profile"


class ConfigActivationMode(str, Enum):
    IMMEDIATE = "immediate"
    NEW_WORK_ONLY = "new_work_only"


class ConfigFallbackPolicy(str, Enum):
    COMPAT_WARN_FALLBACK = "compat_warn_fallback"
    FAIL_FAST = "fail_fast"


@dataclass(frozen=True)
class ConfigPolicy:
    config_class: ConfigClass
    validation_authority: str
    activation_mode: ConfigActivationMode
    fallback_policy: ConfigFallbackPolicy
    rollback_expectation: str
    activation_evidence: str = "not specified"
    rollback_evidence: str | None = None
    audit_evidence: str = "not specified"

    def __post_init__(self) -> None:
        if self.rollback_evidence is None:
            object.__setattr__(self, "rollback_evidence", self.rollback_expectation)



_CONFIG_POLICIES: dict[ConfigClass, ConfigPolicy] = {
    ConfigClass.SYSTEM: ConfigPolicy(
        config_class=ConfigClass.SYSTEM,
        validation_authority="config.static",
        activation_mode=ConfigActivationMode.IMMEDIATE,
        fallback_policy=ConfigFallbackPolicy.COMPAT_WARN_FALLBACK,
        rollback_expectation="revert environment or deployment config and restart affected runtime processes",
        activation_evidence="environment/static helpers are read at call time or process bootstrap",
        rollback_evidence="revert environment or deployment config and restart affected runtime processes",
        audit_evidence="invalid compatibility fallbacks are emitted through config.static logger",
    ),
    ConfigClass.RUNTIME_CONTROL: ConfigPolicy(
        config_class=ConfigClass.RUNTIME_CONTROL,
        validation_authority="control.reconciler",
        activation_mode=ConfigActivationMode.IMMEDIATE,
        fallback_policy=ConfigFallbackPolicy.FAIL_FAST,
        rollback_expectation="write a new desired control state and let supervisor reconcile actual runtime state",
        activation_evidence="validated control hashes are read on each supervisor reconcile pass",
        rollback_evidence="write a new desired control state and let supervisor reconcile actual runtime state",
        audit_evidence="invalid control state raises before runtime reconciliation mutates scale",
    ),
    ConfigClass.BUSINESS_PROFILE: ConfigPolicy(
        config_class=ConfigClass.BUSINESS_PROFILE,
        validation_authority="config.runtime_settings",
        activation_mode=ConfigActivationMode.NEW_WORK_ONLY,
        fallback_policy=ConfigFallbackPolicy.COMPAT_WARN_FALLBACK,
        rollback_expectation="restore the previous active settings/profile version before admitting new work",
        activation_evidence="settings payload is loaded and validated before new work reads profiles",
        rollback_evidence="restore previous settings/profile payload before admitting new work",
        audit_evidence="settings source and validation failures are emitted through config.runtime_settings logger",
    ),
}


def get_config_policy(config_class: ConfigClass | str) -> ConfigPolicy:
    try:
        normalized = config_class if isinstance(config_class, ConfigClass) else ConfigClass(str(config_class))
    except ValueError as exc:
        raise ValueError(f"Unknown config class: {config_class!r}") from exc
    return _CONFIG_POLICIES[normalized]


def get_config_policies() -> dict[ConfigClass, ConfigPolicy]:
    return dict(_CONFIG_POLICIES)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _validate_settings_shape(settings: dict[str, Any], *, source: str) -> dict[str, Any]:
    validate_business_settings(settings, source=source)
    return settings


def _load_settings_file() -> dict[str, Any]:
    if not _RUNTIME_SETTINGS_PATH.exists():
        return {}
    try:
        parsed = json.loads(_RUNTIME_SETTINGS_PATH.read_text())
    except Exception as exc:
        logger.warning("sever settings file unreadable: %s", exc)
        return {}
    if not isinstance(parsed, dict):
        raise ValueError("Invalid settings file: expected object")
    return _validate_settings_shape(parsed, source="file")


def _load_env_settings() -> dict[str, Any]:
    env_json = os.getenv("SEVER_SETTINGS_JSON")
    if not env_json:
        return {}
    try:
        parsed = json.loads(env_json)
    except Exception as exc:
        raise ValueError("Invalid SEVER_SETTINGS_JSON: expected valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Invalid SEVER_SETTINGS_JSON: expected object")
    return _validate_settings_shape(parsed, source="env")


def get_runtime_settings_activation_record() -> ConfigActivationRecord | None:
    return None


async def get_runtime_settings() -> dict[str, Any]:
    file_settings = _load_settings_file()
    env_settings = _load_env_settings()

    if not file_settings and not env_settings:
        from sever.config.activation import get_active_config

        active_settings = get_active_config(ConfigClass.BUSINESS_PROFILE)
        if active_settings is not None:
            merged = _deep_merge(_DEFAULT_RUNTIME_SETTINGS, active_settings)
            return _validate_settings_shape(merged, source="active")

    return _deep_merge(
        _deep_merge(_DEFAULT_RUNTIME_SETTINGS, file_settings),
        env_settings,
    )


async def get_frontend_editable_settings() -> dict[str, Any]:
    settings = await get_runtime_settings()
    return frontend_editable_settings(settings).to_dict()


async def get_worker_settings() -> dict[str, Any]:
    settings = await get_runtime_settings()
    workers = settings.get("workers", {})
    return workers if isinstance(workers, dict) else {}


async def get_worker_setting(key: str, default: Any = None) -> Any:
    worker_settings = await get_worker_settings()
    return worker_settings.get(key, default)


async def get_bilibili_tier_config() -> dict[str, str]:
    worker_settings = await get_worker_settings()
    config = worker_settings.get("BILIBILI_TIER_CONFIG", {})
    defaults = _DEFAULT_RUNTIME_SETTINGS["workers"]["BILIBILI_TIER_CONFIG"]
    if not isinstance(config, dict):
        return dict(defaults)
    return {
        "metadata": str(config.get("metadata") or defaults["metadata"]),
        "download": str(config.get("download") or defaults["download"]),
        "source_scan": str(config.get("source_scan") or defaults["source_scan"]),
    }


async def get_profile(profile_id: str) -> dict[str, Any] | None:
    settings = await get_runtime_settings()
    profiles = settings.get("profiles", {})
    if not isinstance(profiles, dict):
        return None
    profile = profiles.get(str(profile_id))
    return profile if isinstance(profile, dict) else None


async def get_tts_voice_for_profile(profile_id: str) -> str:
    profile = await get_profile(profile_id)
    if profile:
        tts_cfg = profile.get("tts", {})
        if isinstance(tts_cfg, dict):
            voice = tts_cfg.get("voice_id") or tts_cfg.get("engine")
            if voice:
                return str(voice)
    return "female_soft"


_VOICE_ENGINE_CACHE_LOCK = asyncio.Lock()
_VOICE_ENGINE_CACHE: dict[str, str] = {}


def _build_voice_engine_map() -> dict[str, str]:
    """Map voice_id -> engine from the tts_voices registry.

    The ``provider`` column of ``tts_voices`` is the source of truth linking a
    voice to its TTS engine (``tiktok``/``edge``/``gtts``/``remote_tts``).
    Without this link a non-default voice is routed to
    whatever engine the profile/default config carries, which sends the voice to
    the wrong backend.

    Provider values prefixed with ``remote:`` (e.g. ``remote:{provider_id}``) map
    to the ``remote_tts`` engine; the prefix is stripped so the engine key matches
    ``TTSAdapter._engine_resolvers()``.
    """
    from sever.data.db import TTSVoicesDB

    mapping: dict[str, str] = {}
    for row in TTSVoicesDB.list():
        voice_id = (row.get("voice_id") or "").strip()
        provider = (row.get("provider") or "").strip()
        if voice_id and provider:
            # Normalise remote-prefix providers → "remote_tts" engine key
            engine = "remote_tts" if provider.startswith("remote:") else provider
            mapping[voice_id] = engine
    return mapping


async def get_engine_for_voice(voice_id: str) -> str | None:
    """Resolve the TTS engine that owns ``voice_id`` via the voice registry.

    Returns ``None`` when the voice is unknown so callers can fall back to the
    profile/default engine instead of guessing.
    """
    normalized = (voice_id or "").strip()
    if not normalized or normalized == "auto":
        return None
    async with _VOICE_ENGINE_CACHE_LOCK:
        if normalized in _VOICE_ENGINE_CACHE:  # double-check after lock
            return _VOICE_ENGINE_CACHE[normalized]
        # Cache miss: (re)load the registry once so voices added after this worker
        # started are still resolved without requiring a restart.
        try:
            new_map = await asyncio.to_thread(_build_voice_engine_map)
            _VOICE_ENGINE_CACHE.clear()
            _VOICE_ENGINE_CACHE.update(new_map)
        except Exception:  # pragma: no cover - registry read is best-effort
            logger.warning("voice_engine: failed to load tts_voices registry", exc_info=True)
            return None
        return _VOICE_ENGINE_CACHE.get(normalized)


def reset_voice_engine_cache() -> None:
    """Clear the cached voice->engine map (used after voice CRUD/tests)."""
    _VOICE_ENGINE_CACHE.clear()


def _normalize_render_profile_config(config: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(config)
    video = config.get("video") if isinstance(config.get("video"), dict) else {}
    for key in (
        "output_scale",
        "orientation",
        "zoom",
        "crop_w",
        "crop_h",
        "crop_x",
        "crop_y",
        "crop_offset_x",
        "crop_offset_y",
        "flip",
        "background_blur",
        "blur_regions",
    ):
        if key in video:
            normalized[key] = video[key]
    return normalized


def _validate_render_profile(profile: dict[str, Any]) -> bool:
    """Validate render profile structure.

    Supports both OLD format (flat fields) and NEW format (nested configs).

    Args:
        profile: Profile dict to validate

    Returns:
        True if valid, False otherwise
    """
    # Check for required top-level fields
    if not isinstance(profile, dict):
        logger.warning("render_profile: invalid type, expected dict")
        return False

    # NEW format validation (nested configs)
    has_new_format = (
        isinstance(profile.get("sync"), dict) and
        isinstance(profile.get("subtitle"), dict) and
        isinstance(profile.get("encoder"), dict)
    )

    # OLD format validation (flat fields)
    has_old_format = (
        "font_size" in profile or
        "font_color" in profile or
        "output_scale" in profile
    )

    if not has_new_format and not has_old_format:
        logger.warning("render_profile: missing required fields (neither NEW nor OLD format)")
        return False

    # Validate sync config if present
    if isinstance(profile.get("sync"), dict):
        sync = profile["sync"]
        required_sync = ["pre_slow_ratio", "max_additional_speed", "min_additional_speed"]
        for field in required_sync:
            if field not in sync:
                logger.warning("render_profile: missing sync.%s", field)
                return False

    # Validate subtitle config if present
    if isinstance(profile.get("subtitle"), dict):
        subtitle = profile["subtitle"]
        required_subtitle = ["font_family", "font_size", "font_color"]
        for field in required_subtitle:
            if field not in subtitle:
                logger.warning("render_profile: missing subtitle.%s", field)
                return False

    # Validate encoder config if present
    if isinstance(profile.get("encoder"), dict):
        encoder = profile["encoder"]
        required_encoder = ["preset", "crf"]
        for field in required_encoder:
            if field not in encoder:
                logger.warning("render_profile: missing encoder.%s", field)
                return False

    return True


async def get_render_profile(profile_id: str = "0") -> dict[str, Any]:
    from sever.data.db import RenderProfilesDB

    profile = RenderProfilesDB.get(str(profile_id))
    if isinstance(profile, dict):
        config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
        normalized = _normalize_render_profile_config(config)
        merged = _deep_merge(_DEFAULT_RENDER_PROFILE, normalized)
        if not _validate_render_profile(merged):
            logger.warning("render_profile: validation failed for profile_id=%s, using default", profile_id)
            return copy.deepcopy(_DEFAULT_RENDER_PROFILE)
        return merged

    settings = await get_runtime_settings()
    profiles = settings.get("render_profiles", {})
    if isinstance(profiles, dict):
        runtime_profile = profiles.get(str(profile_id))
        if isinstance(runtime_profile, dict):
            config = runtime_profile.get("config") if isinstance(runtime_profile.get("config"), dict) else runtime_profile
            normalized = _normalize_render_profile_config(config)
            merged = _deep_merge(_DEFAULT_RENDER_PROFILE, normalized)
            if not _validate_render_profile(merged):
                logger.warning("render_profile: validation failed for profile_id=%s, using default", profile_id)
                return copy.deepcopy(_DEFAULT_RENDER_PROFILE)
            return merged

    return copy.deepcopy(_DEFAULT_RENDER_PROFILE)


def get_default_render_profile() -> dict[str, Any]:
    return copy.deepcopy(_DEFAULT_RENDER_PROFILE)
