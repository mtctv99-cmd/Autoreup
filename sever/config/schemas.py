from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


_SECRET_FIELD_NAMES = frozenset({"api_key", "password", "secret", "token", "access_token", "refresh_token"})
_MASKED_SECRET = "********"


def _expect_mapping(value: Any, *, source: str, section: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {source} settings section '{section}': expected object")
    return value


def _expect_optional_mapping(value: Any, *, source: str, section: str) -> dict[str, Any] | None:
    if value is None:
        return None
    return _expect_mapping(value, source=source, section=section)


def _expect_worker_lists(workers: dict[str, Any], *, source: str) -> None:
    for setting_name, setting_value in workers.items():
        if setting_name == "BILIBILI_TIER_CONFIG":
            if not isinstance(setting_value, dict):
                raise ValueError(f"Invalid {source} settings section 'workers.{setting_name}': expected object")
            for tier_key, tier_value in setting_value.items():
                if not isinstance(tier_value, str):
                    raise ValueError(
                        f"Invalid {source} settings section 'workers.{setting_name}.{tier_key}': expected string"
                    )
        elif not isinstance(setting_value, list):
            raise ValueError(f"Invalid {source} settings section 'workers.{setting_name}': expected list")


def _expect_optional_str(settings: dict[str, Any], key: str, path: str, *, source: str) -> None:
    value = settings.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Invalid {source} settings section '{path}': expected string")


def _expect_optional_bool(settings: dict[str, Any], key: str, path: str, *, source: str) -> None:
    value = settings.get(key)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"Invalid {source} settings section '{path}': expected boolean")


def _expect_optional_number(settings: dict[str, Any], key: str, path: str, *, source: str) -> None:
    value = settings.get(key)
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise ValueError(f"Invalid {source} settings section '{path}': expected number")


def _validate_profile(profile: dict[str, Any], *, source: str, profile_id: str) -> None:
    tts_config = _expect_optional_mapping(profile.get("tts"), source=source, section=f"profiles.{profile_id}.tts")
    if tts_config is not None:
        _expect_optional_str(tts_config, "voice_id", f"profiles.{profile_id}.tts.voice_id", source=source)
        _expect_optional_str(tts_config, "engine", f"profiles.{profile_id}.tts.engine", source=source)
        options_config = _expect_optional_mapping(
            tts_config.get("options"),
            source=source,
            section=f"profiles.{profile_id}.tts.options",
        )
        if options_config is not None:
            _expect_optional_mapping(
                options_config.get("metadata"),
                source=source,
                section=f"profiles.{profile_id}.tts.options.metadata",
            )

    publish_config = _expect_optional_mapping(
        profile.get("publish"),
        source=source,
        section=f"profiles.{profile_id}.publish",
    )
    if publish_config is not None:
        channels_config = _expect_optional_mapping(
            publish_config.get("channels"),
            source=source,
            section=f"profiles.{profile_id}.publish.channels",
        )
        if channels_config is not None:
            for channel_name, channel_config in channels_config.items():
                _expect_mapping(
                    channel_config,
                    source=source,
                    section=f"profiles.{profile_id}.publish.channels.{channel_name}",
                )

    render_config = _expect_optional_mapping(
        profile.get("render"),
        source=source,
        section=f"profiles.{profile_id}.render",
    )
    if render_config is not None:
        overrides_config = _expect_optional_mapping(
            render_config.get("overrides"),
            source=source,
            section=f"profiles.{profile_id}.render.overrides",
        )
        if overrides_config is not None:
            for override_name, override_config in overrides_config.items():
                _expect_mapping(
                    override_config,
                    source=source,
                    section=f"profiles.{profile_id}.render.overrides.{override_name}",
                )


def _validate_render_profile(profile: dict[str, Any], *, source: str, profile_id: str) -> None:
    """Validate a render profile — accepts both legacy flat format and new nested format."""
    prefix = f"render_profiles.{profile_id}"

    # Detect nested format: has "video" or "subtitle" sub-dict
    is_nested = isinstance(profile.get("video"), dict) or isinstance(profile.get("subtitle"), dict)

    if is_nested:
        # --- Nested format (frontend UI sends this) ---
        video_config = _expect_optional_mapping(
            profile.get("video"), source=source, section=f"{prefix}.video",
        )
        if video_config is not None:
            _expect_optional_number(video_config, "output_scale", f"{prefix}.video.output_scale", source=source)
            _expect_optional_str(video_config, "orientation", f"{prefix}.video.orientation", source=source)
            _expect_optional_number(video_config, "zoom", f"{prefix}.video.zoom", source=source)
            _expect_optional_bool(video_config, "flip", f"{prefix}.video.flip", source=source)

        subtitle_config = _expect_optional_mapping(
            profile.get("subtitle"), source=source, section=f"{prefix}.subtitle",
        )
        if subtitle_config is not None:
            _expect_optional_number(subtitle_config, "font_size", f"{prefix}.subtitle.font_size", source=source)
            _expect_optional_number(subtitle_config, "outline_width", f"{prefix}.subtitle.outline_width", source=source)
            _expect_optional_str(subtitle_config, "font_color", f"{prefix}.subtitle.font_color", source=source)
            _expect_optional_str(subtitle_config, "outline_color", f"{prefix}.subtitle.outline_color", source=source)

        _expect_optional_number(profile, "final_speed", f"{prefix}.final_speed", source=source)
    else:
        # --- Legacy flat format (backward compat) ---
        _expect_optional_number(profile, "font_size", f"{prefix}.font_size", source=source)
        _expect_optional_number(profile, "outline_width", f"{prefix}.outline_width", source=source)
        _expect_optional_number(profile, "output_scale", f"{prefix}.output_scale", source=source)
        _expect_optional_number(profile, "zoom", f"{prefix}.zoom", source=source)
        _expect_optional_bool(profile, "flip", f"{prefix}.flip", source=source)
        _expect_optional_str(profile, "font_color", f"{prefix}.font_color", source=source)
        _expect_optional_str(profile, "outline_color", f"{prefix}.outline_color", source=source)
        _expect_optional_str(profile, "orientation", f"{prefix}.orientation", source=source)

    # Common fields for both formats
    sync_config = _expect_optional_mapping(
        profile.get("sync"),
        source=source,
        section=f"{prefix}.sync",
    )
    if sync_config is not None:
        _expect_optional_mapping(
            sync_config.get("timing"),
            source=source,
            section=f"{prefix}.sync.timing",
        )

    logo_config = _expect_optional_mapping(
        profile.get("logo"),
        source=source,
        section=f"{prefix}.logo",
    )
    if logo_config is not None:
        _expect_optional_str(logo_config, "position", f"{prefix}.logo.position", source=source)

    lip_sync_config = _expect_optional_mapping(
        profile.get("lip_sync"),
        source=source,
        section=f"{prefix}.lip_sync",
    )
    if lip_sync_config is not None:
        _expect_optional_mapping(
            lip_sync_config.get("model"),
            source=source,
            section=f"{prefix}.lip_sync.model",
        )

    color_grading_config = _expect_optional_mapping(
        profile.get("color_grading"),
        source=source,
        section=f"{prefix}.color_grading",
    )
    if color_grading_config is not None:
        _expect_optional_bool(color_grading_config, "enabled", f"{prefix}.color_grading.enabled", source=source)
        eq_config = _expect_optional_mapping(
            color_grading_config.get("eq"),
            source=source,
            section=f"{prefix}.color_grading.eq",
        )
        if eq_config is not None:
            _expect_optional_bool(eq_config, "enabled", f"{prefix}.color_grading.eq.enabled", source=source)
            _expect_optional_number(eq_config, "contrast", f"{prefix}.color_grading.eq.contrast", source=source)
            _expect_optional_number(eq_config, "brightness", f"{prefix}.color_grading.eq.brightness", source=source)
            _expect_optional_number(eq_config, "saturation", f"{prefix}.color_grading.eq.saturation", source=source)
            _expect_optional_number(eq_config, "gamma", f"{prefix}.color_grading.eq.gamma", source=source)
        unsharp_config = _expect_optional_mapping(
            color_grading_config.get("unsharp"),
            source=source,
            section=f"{prefix}.color_grading.unsharp",
        )
        if unsharp_config is not None:
            _expect_optional_bool(unsharp_config, "enabled", f"{prefix}.color_grading.unsharp.enabled", source=source)
            _expect_optional_number(unsharp_config, "luma_amount", f"{prefix}.color_grading.unsharp.luma_amount", source=source)
        lut_config = _expect_optional_mapping(
            color_grading_config.get("lut3d"),
            source=source,
            section=f"{prefix}.color_grading.lut3d",
        )
        if lut_config is not None:
            _expect_optional_bool(lut_config, "enabled", f"{prefix}.color_grading.lut3d.enabled", source=source)
            _expect_optional_str(lut_config, "cube_path", f"{prefix}.color_grading.lut3d.cube_path", source=source)
            _expect_optional_str(lut_config, "interp", f"{prefix}.color_grading.lut3d.interp", source=source)

    bg_audio_config = _expect_optional_mapping(
        profile.get("background_audio"),
        source=source,
        section=f"{prefix}.background_audio",
    )
    if bg_audio_config is not None:
        _expect_optional_bool(bg_audio_config, "enabled", f"{prefix}.background_audio.enabled", source=source)
        _expect_optional_str(bg_audio_config, "volume", f"{prefix}.background_audio.volume", source=source)
        _expect_optional_number(bg_audio_config, "duck_db", f"{prefix}.background_audio.duck_db", source=source)
        _expect_optional_number(bg_audio_config, "duck_pad_ms", f"{prefix}.background_audio.duck_pad_ms", source=source)
        _expect_optional_number(bg_audio_config, "duck_fade_ms", f"{prefix}.background_audio.duck_fade_ms", source=source)


def _validate_publish(publish: dict[str, Any], *, source: str) -> None:
    pass  # publish.channels removed from runtime settings; channels live in SQLite browser_profiles


@dataclass(frozen=True)
class WorkerTierConfig:
    values: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", copy.deepcopy(self.values))


@dataclass(frozen=True)
class TTSConfig:
    voice_id: str | None = None
    engine: str | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", copy.deepcopy(self.options))


@dataclass(frozen=True)
class STTConfig:
    values: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", copy.deepcopy(self.values))


@dataclass(frozen=True)
class TranslationTierConfig:
    values: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", copy.deepcopy(self.values))


@dataclass(frozen=True)
class PublishChannel:
    values: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", copy.deepcopy(self.values))




@dataclass(frozen=True)
class BusinessProfile:
    values: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", copy.deepcopy(self.values))


@dataclass(frozen=True)
class FrontendEditableSettings:
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    publish: dict[str, Any] = field(default_factory=dict)
    workers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    defaults: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "profiles", copy.deepcopy(self.profiles))
        object.__setattr__(self, "publish", copy.deepcopy(self.publish))
        object.__setattr__(self, "workers", copy.deepcopy(self.workers))
        object.__setattr__(self, "defaults", copy.deepcopy(self.defaults))

    def to_dict(self) -> dict[str, Any]:
        return {
            "profiles": copy.deepcopy(self.profiles),
            "publish": copy.deepcopy(self.publish),
            "workers": copy.deepcopy(self.workers),
            "defaults": copy.deepcopy(self.defaults),
        }


@dataclass(frozen=True)
class BusinessSettings:
    workers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    publish: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "workers", copy.deepcopy(self.workers))
        object.__setattr__(self, "profiles", copy.deepcopy(self.profiles))
        object.__setattr__(self, "publish", copy.deepcopy(self.publish))

    def to_dict(self) -> dict[str, Any]:
        return {
            "workers": copy.deepcopy(self.workers),
            "profiles": copy.deepcopy(self.profiles),
            "publish": copy.deepcopy(self.publish),
        }


def validate_business_settings(raw: dict[str, Any], *, source: str) -> BusinessSettings:
    workers = _expect_optional_mapping(raw.get("workers"), source=source, section="workers")
    if workers is not None:
        _expect_worker_lists(workers, source=source)

    profiles = _expect_optional_mapping(raw.get("profiles"), source=source, section="profiles")
    if profiles is not None:
        for profile_id, profile in profiles.items():
            _validate_profile(
                _expect_mapping(profile, source=source, section=f"profiles.{profile_id}"),
                source=source,
                profile_id=profile_id,
            )

    publish = _expect_optional_mapping(raw.get("publish"), source=source, section="publish")
    if publish is not None:
        _validate_publish(publish, source=source)

    return BusinessSettings(
        workers=workers or {},
        profiles=profiles or {},
        publish=publish or {},
    )


def _mask_secret_values(value: Any) -> Any:
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, nested_value in value.items():
            if key == "secret_ref":
                masked[key] = copy.deepcopy(nested_value)
            elif key in _SECRET_FIELD_NAMES:
                masked[key] = _MASKED_SECRET
            else:
                masked[key] = _mask_secret_values(nested_value)
        return masked
    if isinstance(value, list):
        return [_mask_secret_values(item) for item in value]
    return copy.deepcopy(value)


def frontend_editable_settings(settings: dict[str, Any]) -> FrontendEditableSettings:
    typed = validate_business_settings(settings, source="runtime")
    return FrontendEditableSettings(
        profiles=_mask_secret_values(typed.profiles),
        publish=_mask_secret_values(typed.publish),
        workers=_mask_secret_values(typed.workers),
        defaults=copy.deepcopy(settings.get("defaults", {})),
    )


__all__ = [
    "BusinessProfile",
    "BusinessSettings",
    "FrontendEditableSettings",
    "PublishChannel",
    "STTConfig",
    "TTSConfig",
    "TranslationTierConfig",
    "WorkerTierConfig",
    "frontend_editable_settings",
    "validate_business_settings",
]


# NOTE: __all__ intentionally lists only public schema/entrypoint names.


__all__ = [
    "BusinessProfile",
    "BusinessSettings",
    "FrontendEditableSettings",
    "PublishChannel",
    "STTConfig",
    "TTSConfig",
    "TranslationTierConfig",
    "WorkerTierConfig",
    "frontend_editable_settings",
    "validate_business_settings",
]
