from __future__ import annotations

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
        "SHARED_TIER_CONFIGS": [],
        "TRANSLATE_TIER_CONFIGS": [],
        "METADATA_TIER_CONFIGS": [],
        "BILIBILI_TIER_CONFIG": {
            "metadata": "guest",
            "download": "vip",
            "source_scan": "vip",
        },
    },
    "profiles": {},
    "render_profiles": {},
    "publish": {"channels": {}},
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
    "font_size": 48,
    "font_color": "#FFFFFF",
    "outline_color": "#000000",
    "outline_width": 2,
    "output_scale": 480,
    "orientation": "horizontal",
    "zoom": 1.0,
    "flip": False,
    "logo": {"enabled": False},
    "lip_sync": {"enabled": False},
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


_runtime_settings_activation_record: ConfigActivationRecord | None = None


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
    return _runtime_settings_activation_record


def _runtime_settings_sources(file_settings: dict[str, Any], env_settings: dict[str, Any]) -> tuple[str, ...]:
    sources = ["defaults"]
    if file_settings:
        sources.append("file")
    if env_settings:
        sources.append("env")
    return tuple(sources)


def _runtime_settings_source_label(file_settings: dict[str, Any], env_settings: dict[str, Any]) -> str:
    return "+".join(_runtime_settings_sources(file_settings, env_settings))


async def get_runtime_settings() -> dict[str, Any]:
    file_settings = _load_settings_file()
    env_settings = _load_env_settings()

    if not file_settings and not env_settings:
        from sever.config.activation import get_active_config

        active_settings = get_active_config(ConfigClass.BUSINESS_PROFILE)
        if active_settings is not None:
            return _validate_settings_shape(active_settings, source="active")

    settings = _deep_merge(
        _deep_merge(_DEFAULT_RUNTIME_SETTINGS, file_settings),
        env_settings,
    )

    from sever.config.activation import activate_config

    global _runtime_settings_activation_record
    _runtime_settings_activation_record = activate_config(
        ConfigClass.BUSINESS_PROFILE,
        settings,
        source=_runtime_settings_source_label(file_settings, env_settings),
        schema_version=1,
        actor="runtime_settings",
        reason="runtime_settings_activated",
    )
    logger.info(
        "runtime settings activated",
        extra={
            "audit_event": "runtime_settings_activated",
            "config_class": _runtime_settings_activation_record.config_class,
            "activation_version": _runtime_settings_activation_record.version_id,
            "sources": list(_runtime_settings_sources(file_settings, env_settings)),
        },
    )
    return settings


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


async def get_render_profile(profile_id: str = "0") -> dict[str, Any]:
    from sever.data.db import RenderProfilesDB

    profile = RenderProfilesDB.get(str(profile_id))
    if isinstance(profile, dict):
        config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
        return _deep_merge(_DEFAULT_RENDER_PROFILE, config)

    settings = await get_runtime_settings()
    profiles = settings.get("render_profiles", {})
    if isinstance(profiles, dict):
        runtime_profile = profiles.get(str(profile_id))
        if isinstance(runtime_profile, dict):
            config = runtime_profile.get("config") if isinstance(runtime_profile.get("config"), dict) else runtime_profile
            return _deep_merge(_DEFAULT_RENDER_PROFILE, config)

    return copy.deepcopy(_DEFAULT_RENDER_PROFILE)


def get_default_render_profile() -> dict[str, Any]:
    return copy.deepcopy(_DEFAULT_RENDER_PROFILE)
