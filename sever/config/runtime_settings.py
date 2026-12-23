from __future__ import annotations

import asyncio
import copy
import json
import math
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
    "publish": {},
    "defaults": {"voice_id": "", "upload_immediately": False, "render_config": {}},
}
_TOP_LEVEL_SETTINGS_SECTIONS = frozenset(_DEFAULT_RUNTIME_SETTINGS)

_DEFAULT_RENDER_CONFIG: dict[str, Any] = {
    "sync": {
        "pre_slow_ratio": 0.95,
        "max_additional_speed": 2.0,
        "min_additional_speed": 0.5,
        "safe_margin_seconds": 0.1,
        "silence_threshold_db": -40,
    },
    "subtitle": {
        "font_family": "Arial",
        "font_size": 32,
        "font_color": "#FFFFFF",
        "secondary_color": "#000000",
        "outline_color": "#000000",
        "back_color": "#00000000",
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
        "erase_once": True,
        "use_auto_box": False,
        "plain": True,
        "guard_frames": 6,
        "guard_y_tolerance_ratio": 0.03,
        "guard_h_tolerance_ratio": 0.25,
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
        "volume": "-20dB",
        "duck_db": -20.0,
        "duck_pad_ms": 300.0,
        "duck_fade_ms": 150.0,
        "youtube_demucs_enabled": True,
        "youtube_volume": "-22dB",
        "youtube_duck_db": -3.0,
    },
    "color_grading": {
        "enabled": False,
        "eq": {
            "enabled": False,
            "contrast": 1.0,
            "brightness": 0.0,
            "saturation": 1.0,
            "gamma": 1.0,
        },
        "unsharp": {
            "enabled": False,
            "luma_msize_x": 5,
            "luma_msize_y": 5,
            "luma_amount": 0.8,
        },
        "lut3d": {
            "enabled": False,
            "cube_path": "",
            "interp": "tetrahedral",
        },
    },
    "zoom": 1.0,
    "flip": False,
    "remove_sub": True,
    "remove_watermark": True,
    "blur_regions": [],
    "logo": {
        "enabled": True,
        "path": "data/assets/logo.png",
        "scale": 0.28,
        "opacity": 0.85,
        "position": "top-left",
        "margin_h": 22,
        "margin_v": 20,
    },
    # Sticker ở final_concat: mặc định 4 xe rác chạy ngang đáy video.
    "sticker": {
        "enabled": True,
        "mode": "sprite_trucks",
        "path": "sever/assets/truck_sprite.png",
        "sprite_count": 4,
        "sprite_spacing_seconds": 4.0,
        "sprite_travel_seconds": 6.0,
        "sprite_height_font_ratio": 1.88,
        "margin": 0,
    },
    # Nhãn AI góc trái dưới (chạy cùng pass final_concat với xe rác).
    "ai_badge": {
        "enabled": True,
        "text": "Nội dung được tạo bởi AI",
        "badge_prefix": "",
        "badge_text": "AI",
        "badge_color": "#0066FF",
        "bg_opacity": 0.0,
        "bar_height": 34,
        "box_width_ratio": 0.24,
        "margin_x": 18,
        "margin_y": 18,
        "scroll": False,
        "cycle_seconds": 13.5,
    },
    "lip_sync": {"enabled": False},
    "workflow": {"mode": "tts_dubbed"},
    "final_speed": 1.0,
    "final_speed_reference": "original",
    "render_engine": "legacy_concat",
    "overlay": {
        "max_atempo": 1.4,
        "max_video_stretch": 1.5,
        "lenient_fit": True,
        "min_gap_keep_ms": 100,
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
    # ponytail: must match an existing provider 'remote:*' row in tts_voices;
    # update when the remote provider is re-seeded.
    return "remote:160115:ngoc_huyen"


_VOICE_ENGINE_CACHE_LOCK = asyncio.Lock()
_VOICE_ENGINE_CACHE: dict[str, str] = {}


def _build_voice_engine_map() -> dict[str, str]:
    """Map voice_id -> engine from the tts_voices registry.

    The ``provider`` column of ``tts_voices`` is the source of truth linking a
    voice to its TTS engine (``tiktok``/``remote_tts``).
    Without this link a non-default voice is routed to
    whatever engine the profile/default config carries, which sends the voice to
    the wrong backend.

    Provider values prefixed with ``remote:`` (e.g. ``remote:{provider_id}``) map
    to the ``remote_tts`` engine; the prefix is stripped so the engine key matches
    ``TTSAdapter._engine_resolvers()``.  Provider ``piper`` maps to the local
    ``piper`` engine.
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
            # Also register full compound key if provider has remote: prefix
            if provider.startswith("remote:"):
                mapping[f"{provider}:{voice_id}"] = engine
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
        engine = _VOICE_ENGINE_CACHE.get(normalized)
        if not engine and normalized.startswith("remote:"):
            return "remote_tts"
        if not engine and normalized.startswith("piper:"):
            return "piper"
        return engine


def reset_voice_engine_cache() -> None:
    """Clear the cached voice->engine map (used after voice CRUD/tests)."""
    _VOICE_ENGINE_CACHE.clear()


def normalize_speed_config(config: dict[str, Any]) -> dict[str, Any]:
    """Normalize speed config against the original source speed (default 1.0x)."""
    result = copy.deepcopy(config)
    raw = result.get("final_speed")
    try:
        speed = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        speed = 1.0
    if not math.isfinite(speed) or speed <= 0:
        speed = 1.0
    result["final_speed"] = speed
    result["final_speed_reference"] = "original"
    return result


async def get_render_config(profile_id: str = "0") -> dict[str, Any]:
    """Return the effective pipeline default render config.

    ``_DEFAULT_RENDER_CONFIG`` is the hardcoded base; the web settings page can
    persist overrides under ``defaults.render_config`` which are deep-merged on
    top (partial edits keep every untouched key from the base). Channels
    (browser_profiles) carry their own render config and fall back to this
    effective default when unset. ``profile_id`` is accepted for backward
    compatibility with callers that pass a job field, and is otherwise ignored.
    """
    try:
        settings = await get_runtime_settings()
    except Exception:
        settings = {}
    defaults = settings.get("defaults") if isinstance(settings, dict) else None
    user_config = defaults.get("render_config") if isinstance(defaults, dict) else None
    if isinstance(user_config, dict) and user_config:
        return _deep_merge(_DEFAULT_RENDER_CONFIG, normalize_speed_config(user_config))
    return copy.deepcopy(_DEFAULT_RENDER_CONFIG)


async def get_default_render_config() -> dict[str, Any]:
    return await get_render_config()


WORKFLOW_MODES = frozenset({"tts_dubbed", "subtitle_only", "original_vocals"})

def validate_workflow_mode(mode: str) -> str:
    if mode not in WORKFLOW_MODES:
        raise ValueError(f"Unsupported workflow mode: {mode!r}")
    return mode

def snapshot_workflow_mode(fields: dict, profile: dict) -> None:
    workflow = profile.get("workflow") or {}
    fields["workflow_mode"] = validate_workflow_mode(str(workflow.get("mode") or "tts_dubbed"))

async def resolve_job_workflow_mode(blackboard, job_id: str, job_fields=None) -> str:
    fields = job_fields if job_fields is not None else await blackboard.get_job_fields(job_id)
    snapshot = fields.get("workflow_mode")
    if snapshot:
        return validate_workflow_mode(str(snapshot))

    # Before workflow snapshots existed, jobs followed the effective global
    # workflow setting. Preserve that behavior for dubbing and subtitle-only.
    # Original-vocals requires a prepared stem, so only explicitly snapshotted
    # jobs may enter it; legacy jobs remain on the established dubbing route.
    render_profile_id = str(fields.get("render_profile_id") or "0")
    render_config = await get_render_config(render_profile_id)
    workflow = render_config.get("workflow")
    workflow = workflow if isinstance(workflow, dict) else {}
    legacy_mode = validate_workflow_mode(str(workflow.get("mode") or "tts_dubbed"))
    return "tts_dubbed" if legacy_mode == "original_vocals" else legacy_mode
