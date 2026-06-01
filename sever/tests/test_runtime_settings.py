from __future__ import annotations

import json
import logging

import pytest

from sever.config.runtime_settings import (
    ConfigActivationMode,
    ConfigClass,
    ConfigFallbackPolicy,
    ConfigPolicy,
    get_config_policies,
    get_config_policy,
    get_default_render_profile,
    _normalize_render_profile_config,
    get_frontend_editable_settings,
    get_render_profile,
    get_runtime_settings_activation_record,
    get_runtime_settings,
    get_tts_voice_for_profile,
    get_worker_setting,
    get_bilibili_tier_config,
)
from sever.config.static import (
    get_bool_env,
    get_compat_fallback_env,
    get_fail_fast_env,
    get_ffmpeg_path,
    get_ffprobe_path,
    get_merge_timeout,
    get_omnivoice_guidance_scale,
    get_omnivoice_num_step,
    get_omnivoice_speed,
    get_redis_url,
    get_render_timeout,
    get_required_bool_env,
    get_runtime_log_level,
    get_stt_device,
    use_docker_browsers,
    worker_settings,
)
from sever.core.feature_flags import FeatureFlags


@pytest.fixture(autouse=True)
def isolate_config_activation_paths(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "config_history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "config_active.json"))


def test_get_redis_url_prefers_explicit_url_over_host_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://explicit-host:6380/2")
    monkeypatch.setenv("REDIS_HOST", "ignored-host")
    monkeypatch.setenv("REDIS_PORT", "9999")

    assert get_redis_url() == "redis://explicit-host:6380/2"


def test_get_redis_url_ignores_blank_explicit_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_URL", "   ")
    monkeypatch.setenv("REDIS_HOST", "redis-service")
    monkeypatch.setenv("REDIS_PORT", "6381")

    assert get_redis_url() == "redis://redis-service:6381/0"


def test_get_redis_url_reads_current_host_port_password_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_HOST", "redis-service")
    monkeypatch.setenv("REDIS_PORT", "6381")
    monkeypatch.setenv("REDIS_PASSWORD", "secret")

    assert get_redis_url() == "redis://:secret@redis-service:6381/0"


def test_get_redis_url_normalizes_blank_host_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_HOST", "   ")
    monkeypatch.setenv("REDIS_PORT", "6381")
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)

    assert get_redis_url() == "redis://localhost:6381/0"

def test_get_redis_url_normalizes_blank_password_to_no_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_HOST", "redis-service")
    monkeypatch.setenv("REDIS_PORT", "6381")
    monkeypatch.setenv("REDIS_PASSWORD", "   ")

    assert get_redis_url() == "redis://redis-service:6381/0"


def test_get_redis_url_reads_current_redis_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_HOST", "redis-service")
    monkeypatch.setenv("REDIS_PORT", "6381")
    monkeypatch.setenv("REDIS_DB", "4")
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)

    assert get_redis_url() == "redis://redis-service:6381/4"


def test_get_redis_url_invalid_port_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("REDIS_HOST", "redis-service")
    monkeypatch.setenv("REDIS_PORT", "invalid")
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)

    assert get_redis_url() == "redis://redis-service:6379/0"

def test_import_time_settings_snapshot_uses_shared_redis_port_validation() -> None:
    assert isinstance(worker_settings.USE_DOCKER_BROWSERS, bool)
    from sever.config.static import settings

    assert isinstance(settings.REDIS_PORT, int)
    assert settings.REDIS_PORT > 0


def test_config_policy_contract_declares_required_classes() -> None:
    policies = get_config_policies()

    assert set(policies) == {
        ConfigClass.SYSTEM,
        ConfigClass.RUNTIME_CONTROL,
        ConfigClass.BUSINESS_PROFILE,
    }
    assert policies[ConfigClass.SYSTEM].validation_authority == "config.static"
    assert policies[ConfigClass.RUNTIME_CONTROL].validation_authority == "control.reconciler"
    assert policies[ConfigClass.BUSINESS_PROFILE].validation_authority == "config.runtime_settings"


def test_config_policy_contract_declares_activation_fallback_and_rollback() -> None:
    system = get_config_policy("system")
    runtime_control = get_config_policy(ConfigClass.RUNTIME_CONTROL)
    business_profile = get_config_policy("business_profile")

    assert system.activation_mode is ConfigActivationMode.IMMEDIATE
    assert system.fallback_policy is ConfigFallbackPolicy.COMPAT_WARN_FALLBACK
    assert "restart" in system.rollback_expectation

    assert runtime_control.activation_mode is ConfigActivationMode.IMMEDIATE
    assert runtime_control.fallback_policy is ConfigFallbackPolicy.FAIL_FAST
    assert "reconcile" in runtime_control.rollback_expectation

    assert business_profile.activation_mode is ConfigActivationMode.NEW_WORK_ONLY
    assert business_profile.fallback_policy is ConfigFallbackPolicy.COMPAT_WARN_FALLBACK
    assert "previous active" in business_profile.rollback_expectation


def test_config_policy_contract_declares_lifecycle_evidence_fields() -> None:
    business_profile = get_config_policy("business_profile")

    assert business_profile.activation_evidence == "settings payload is loaded and validated before new work reads profiles"
    assert business_profile.rollback_evidence == "restore previous settings/profile payload before admitting new work"
    assert business_profile.audit_evidence == "settings source and validation failures are emitted through config.runtime_settings logger"


def test_config_policy_constructor_keeps_legacy_minimal_arguments() -> None:
    policy = ConfigPolicy(
        config_class=ConfigClass.BUSINESS_PROFILE,
        validation_authority="config.runtime_settings",
        activation_mode=ConfigActivationMode.NEW_WORK_ONLY,
        fallback_policy=ConfigFallbackPolicy.COMPAT_WARN_FALLBACK,
        rollback_expectation="restore previous settings/profile payload before admitting new work",
    )

    assert policy.activation_evidence == "not specified"
    assert policy.rollback_evidence == "restore previous settings/profile payload before admitting new work"
    assert policy.audit_evidence == "not specified"


def test_config_policy_contract_rejects_unknown_class() -> None:
    with pytest.raises(ValueError, match="Unknown config class"):
        get_config_policy("unknown")


def test_get_stt_device_returns_explicit_env_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STT_DEVICE", "cuda")

    assert get_stt_device() == "cuda"


def test_get_stt_device_rejects_unknown_explicit_env_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STT_DEVICE", "tpu")

    with pytest.raises(ValueError, match="Invalid STT_DEVICE"):
        get_stt_device()


def test_get_stt_device_defaults_to_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STT_DEVICE", raising=False)

    assert get_stt_device() == "cpu"


def test_get_bool_env_parses_true_and_false_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOOL", "on")
    assert get_bool_env("TEST_BOOL", False) is True

    monkeypatch.setenv("TEST_BOOL", "off")
    assert get_bool_env("TEST_BOOL", True) is False


def test_get_bool_env_invalid_value_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOOL", "maybe")

    assert get_bool_env("TEST_BOOL", True) is True
    assert get_bool_env("TEST_BOOL", False) is False


def test_get_required_bool_env_invalid_value_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOOL", "maybe")

    with pytest.raises(ValueError, match="Invalid TEST_BOOL"):
        get_required_bool_env("TEST_BOOL", True)

def test_static_tool_helpers_read_current_env_after_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)

    assert get_ffmpeg_path() == "ffmpeg"
    assert get_ffprobe_path() == "ffprobe"

    ffmpeg_path = f"{worker_settings.ffmpeg.binary_path}.post-import"
    ffprobe_path = f"{worker_settings.ffmpeg.probe_path}.post-import"
    monkeypatch.setenv("FFMPEG_PATH", ffmpeg_path)
    monkeypatch.setenv("FFPROBE_PATH", ffprobe_path)

    assert get_ffmpeg_path() == ffmpeg_path
    assert get_ffprobe_path() == ffprobe_path


def test_static_tool_helpers_ignore_blank_env_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FFMPEG_PATH", "   ")
    monkeypatch.setenv("FFPROBE_PATH", "   ")

    assert get_ffmpeg_path() == "ffmpeg"
    assert get_ffprobe_path() == "ffprobe"


def test_runtime_log_level_ignores_blank_env_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "   ")

    assert get_runtime_log_level() == "INFO"


def test_runtime_log_level_rejects_unknown_explicit_env_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "verbose")

    with pytest.raises(ValueError, match="Invalid LOG_LEVEL"):
        get_runtime_log_level()


def test_static_fallback_policy_helpers_make_compat_and_fail_fast_paths_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPTIONAL_STATIC_SETTING", "   ")
    monkeypatch.setenv("REQUIRED_STATIC_SETTING", "   ")

    assert get_compat_fallback_env("OPTIONAL_STATIC_SETTING", "default") == "default"
    with pytest.raises(ValueError, match="Invalid REQUIRED_STATIC_SETTING"):
        get_fail_fast_env("REQUIRED_STATIC_SETTING")


def test_use_docker_browsers_reads_current_env_with_shared_bool_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("USE_DOCKER_BROWSERS", raising=False)
    assert use_docker_browsers() is False

    monkeypatch.setenv("USE_DOCKER_BROWSERS", "on")
    assert use_docker_browsers() is True

    monkeypatch.setenv("USE_DOCKER_BROWSERS", "off")
    assert use_docker_browsers() is False

    monkeypatch.setenv("USE_DOCKER_BROWSERS", "maybe")
    assert use_docker_browsers() is False


def test_feature_flags_use_shared_bool_env_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    flags = FeatureFlags()
    monkeypatch.setenv("WORKFLOW_USE_EVENT_PIPELINE", "off")
    monkeypatch.setenv("WORKFLOW_USE_RECOVERY_WORKER", "1")
    monkeypatch.setenv("WORKFLOW_USE_STARTUP_RESUME", "no")
    monkeypatch.setenv("WORKFLOW_STRICT_STATE_ENUM", "invalid")

    assert flags.use_event_pipeline is False
    assert flags.use_recovery_worker is True
    assert flags.use_startup_resume is False
    assert flags.strict_state_enum is False


@pytest.mark.parametrize(
    ("env_name", "raw_value", "reader", "expected"),
    [
        ("R1_RENDER_TIMEOUT", "720", get_render_timeout, 720),
        ("R1_RENDER_TIMEOUT", "invalid", get_render_timeout, 600),
        ("R1_RENDER_TIMEOUT", "0", get_render_timeout, 600),
        ("R2_MERGE_TIMEOUT", "2400", get_merge_timeout, 2400),
        ("R2_MERGE_TIMEOUT", "-1", get_merge_timeout, 1800),
    ],
)
def test_static_timeout_helpers_validate_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
    env_name: str,
    raw_value: str,
    reader,
    expected: int,
) -> None:
    monkeypatch.setenv(env_name, raw_value)

    assert reader() == expected


@pytest.mark.asyncio
async def test_runtime_settings_loads_from_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps(
            {
                "workers": {"SHARED_TIER_CONFIGS": [{"name": "fast"}]},
                "profiles": {"p1": {"tts": {"voice_id": "vi_female"}}},
                "render_profiles": {"0": {"font_size": 60}},
            }
        ),
    )

    settings = await get_runtime_settings()

    assert settings["workers"]["SHARED_TIER_CONFIGS"] == [{"name": "fast"}]
    assert settings["profiles"]["p1"]["tts"]["voice_id"] == "vi_female"
    assert settings["render_profiles"]["0"]["font_size"] == 60


@pytest.mark.asyncio
async def test_runtime_settings_returns_isolated_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    first = await get_runtime_settings()
    first["workers"]["BILIBILI_TIER_CONFIG"]["metadata"] = "polluted"
    first["publish"]["channels"]["youtube"] = {"enabled": True}

    second = await get_runtime_settings()

    assert second["workers"]["BILIBILI_TIER_CONFIG"]["metadata"] == "guest"
    assert second["publish"] == {"channels": {}}


def test_default_render_profile_uses_tts_dubbed_workflow() -> None:
    profile = get_default_render_profile()
    assert profile["workflow"] == {"mode": "tts_dubbed"}


def test_normalize_render_profile_preserves_workflow_mode() -> None:
    profile = _normalize_render_profile_config({"workflow": {"mode": "subtitle_only"}})
    assert profile["workflow"] == {"mode": "subtitle_only"}


@pytest.mark.asyncio
async def test_render_profile_returns_isolated_nested_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    first = await get_render_profile("missing")
    first["sync"]["pre_slow_ratio"] = 0.1
    first["logo"]["enabled"] = False
    first["lip_sync"]["enabled"] = True

    second = await get_render_profile("missing")
    default_profile = get_default_render_profile()

    assert second["sync"]["pre_slow_ratio"] == 0.95
    assert second["logo"] == default_profile["logo"]
    assert second["lip_sync"] == {"enabled": False}
    assert default_profile["sync"]["pre_slow_ratio"] == 0.95
    assert default_profile["logo"]["enabled"] is True
    assert default_profile["lip_sync"] == {"enabled": False}


@pytest.mark.asyncio
async def test_get_runtime_settings_does_not_activate_config(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """get_runtime_settings() must NOT produce activation records — only explicit user saves should activate."""
    history_path = tmp_path / "config_history.json"
    active_path = tmp_path / "config_active.json"
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {}}}))

    await get_runtime_settings()
    record = get_runtime_settings_activation_record()

    assert record is None

    history = json.loads(history_path.read_text()) if history_path.exists() else {"entries": []}
    assert len(history["entries"]) == 0
    assert not active_path.exists()

    # Multiple calls should also not activate
    for _ in range(3):
        await get_runtime_settings()

    history = json.loads(history_path.read_text()) if history_path.exists() else {"entries": []}
    assert len(history["entries"]) == 0


@pytest.mark.asyncio
async def test_business_profile_rollback_reactivates_previous_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from sever.config.activation import activate_config, rollback_config

    history_path = tmp_path / "config_history.json"
    active_path = tmp_path / "config_active.json"
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))

    activate_config(ConfigClass.BUSINESS_PROFILE, {"profiles": {"first": {}}}, source="test")
    activate_config(ConfigClass.BUSINESS_PROFILE, {"profiles": {"second": {}}}, source="test")

    target = rollback_config(ConfigClass.BUSINESS_PROFILE)

    assert target is not None
    assert target.snapshot["profiles"] == {"first": {}}

    history = json.loads(history_path.read_text())
    assert history["entries"][0]["source"].startswith("rollback:")
    assert history["entries"][0]["snapshot"]["profiles"] == {"first": {}}


@pytest.mark.asyncio
async def test_runtime_settings_activation_history_is_generic_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from sever.config.activation import activate_config

    history_path = tmp_path / "config_history.json"
    active_path = tmp_path / "config_active.json"
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))

    for index in range(12):
        activate_config(ConfigClass.BUSINESS_PROFILE, {"profiles": {f"p{index}": {}}}, source="test")

    history = json.loads(history_path.read_text())
    assert len(history["entries"]) == 10
    assert history["entries"][0]["snapshot"]["profiles"] == {"p11": {}}
    assert history["entries"][-1]["snapshot"]["profiles"] == {"p2": {}}

    active = json.loads(active_path.read_text())
    assert active["business_profile"]["version_id"] == history["entries"][0]["version_id"]


@pytest.mark.asyncio
async def test_get_runtime_settings_no_longer_emits_audit_log(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """get_runtime_settings() must not emit audit events — only explicit saves should."""
    active_path = tmp_path / "config_active.json"
    history_path = tmp_path / "config_history.json"
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {}}}))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))

    with caplog.at_level(logging.INFO, logger="sever.config.runtime_settings"):
        await get_runtime_settings()

    audit_records = [
        record
        for record in caplog.records
        if record.name == "sever.config.runtime_settings"
        and getattr(record, "audit_event", None) == "runtime_settings_activated"
    ]
    assert len(audit_records) == 0


@pytest.mark.asyncio
async def test_runtime_settings_missing_sections_keep_declared_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {}}}))

    settings = await get_runtime_settings()

    assert settings["workers"] == {
        "BILIBILI_TIER_CONFIG": {
            "metadata": "guest",
            "download": "vip",
            "source_scan": "vip",
        },
    }
    assert settings["profiles"] == {"p1": {}}
    assert settings["render_profiles"] == {}
    assert settings["publish"] == {"channels": {}}


def test_business_settings_schema_module_declares_required_contract_types() -> None:
    from sever.config import schemas

    required_names = {
        "BusinessSettings",
        "WorkerTierConfig",
        "BusinessProfile",
        "RenderProfile",
        "PublishChannel",
        "TTSConfig",
        "STTConfig",
        "TranslationTierConfig",
        "FrontendEditableSettings",
    }

    assert required_names <= set(vars(schemas))


def test_business_settings_schema_leaf_dataclasses_copy_nested_input() -> None:
    from sever.config.schemas import BusinessProfile, TTSConfig, WorkerTierConfig

    worker_input = {"tiers": [{"name": "fast", "limits": {"jobs": 2}}]}
    tts_input = {"metadata": {"vendor": ["voice-a"]}}
    profile_input = {"publish": {"channels": [{"name": "youtube"}]}}

    worker = WorkerTierConfig(values=worker_input)
    tts = TTSConfig(options=tts_input)
    profile = BusinessProfile(values=profile_input)

    worker_input["tiers"][0]["limits"]["jobs"] = 99
    tts_input["metadata"]["vendor"].append("voice-b")
    profile_input["publish"]["channels"][0]["name"] = "tiktok"

    assert worker.values["tiers"][0]["limits"]["jobs"] == 2
    assert tts.options["metadata"]["vendor"] == ["voice-a"]
    assert profile.values["publish"]["channels"][0]["name"] == "youtube"


def test_business_settings_schema_to_dict_returns_isolated_export() -> None:
    from sever.config.schemas import BusinessSettings, FrontendEditableSettings

    workers = {"tts": [{"name": "standard", "options": {"voice": "a"}}]}
    profiles = {"default": {"tts": {"voice_id": "alpha"}}}
    render_profiles = {"landscape": {"sync": {"timing": {"lead": 1}}}}
    publish = {"channels": {"youtube": {"enabled": True}}}

    frontend = FrontendEditableSettings(
        workers=workers,
        profiles=profiles,
        render_profiles=render_profiles,
        publish=publish,
    )
    settings = BusinessSettings(
        workers=workers,
        profiles=profiles,
        render_profiles=render_profiles,
        publish=publish,
    )

    workers["tts"][0]["options"]["voice"] = "mutated"
    profiles["default"]["tts"]["voice_id"] = "beta"
    render_profiles["landscape"]["sync"]["timing"]["lead"] = 5
    publish["channels"]["youtube"]["enabled"] = False

    frontend_export = frontend.to_dict()
    settings_export = settings.to_dict()
    frontend_export["workers"]["tts"][0]["options"]["voice"] = "exported"
    settings_export["publish"]["channels"]["youtube"]["enabled"] = "changed"

    assert frontend.workers["tts"][0]["options"]["voice"] == "a"
    assert frontend.profiles["default"]["tts"]["voice_id"] == "alpha"
    assert frontend.render_profiles["landscape"]["sync"]["timing"]["lead"] == 1
    assert settings.publish["channels"]["youtube"]["enabled"] is True
    assert settings.workers["tts"][0]["options"]["voice"] == "a"


def test_validate_business_settings_returns_typed_settings_copy() -> None:
    from sever.config.schemas import BusinessSettings, validate_business_settings

    raw = {
        "workers": {"TRANSLATE_TIER_CONFIGS": [{"name": "balanced"}]},
        "profiles": {"p1": {"tts": {"voice_id": "vi_female"}}},
        "render_profiles": {"0": {"orientation": "vertical"}},
        "publish": {"channels": {"youtube": {"enabled": True}}},
    }

    typed = validate_business_settings(raw, source="unit")
    raw["profiles"]["p1"]["tts"]["voice_id"] = "polluted"

    assert isinstance(typed, BusinessSettings)
    assert typed.to_dict()["profiles"]["p1"]["tts"]["voice_id"] == "vi_female"


@pytest.mark.asyncio
@pytest.mark.parametrize("section", ["workers", "profiles", "render_profiles", "publish"])
async def test_runtime_settings_rejects_invalid_top_level_section_shapes(
    monkeypatch: pytest.MonkeyPatch,
    section: str,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({section: []}))

    with pytest.raises(ValueError, match=f"Invalid env settings section '{section}'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_non_object_env_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps([]))

    with pytest.raises(ValueError, match="Invalid SEVER_SETTINGS_JSON"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_malformed_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", "{")

    with pytest.raises(ValueError, match="Invalid SEVER_SETTINGS_JSON"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_publish_channels_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"publish": {"channels": []}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'publish.channels'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_publish_channel_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"publish": {"channels": {"youtube": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'publish.channels.youtube'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": []}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_tts_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {"tts": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.tts'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_publish_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {"publish": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.publish'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_render_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {"render": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.render'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_render_profile_sync_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"render_profiles": {"0": {"sync": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'render_profiles.0.sync'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_render_profile_logo_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"render_profiles": {"0": {"logo": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'render_profiles.0.logo'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_render_profile_lip_sync_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"render_profiles": {"0": {"lip_sync": []}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'render_profiles.0.lip_sync'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_render_profile_sync_timing_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"render_profiles": {"0": {"sync": {"timing": []}}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'render_profiles.0.sync.timing'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_render_profile_logo_position_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"render_profiles": {"0": {"logo": {"position": []}}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'render_profiles.0.logo.position'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_render_profile_lip_sync_model_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"render_profiles": {"0": {"lip_sync": {"model": []}}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'render_profiles.0.lip_sync.model'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_tts_options_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {"tts": {"options": []}}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.tts.options'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_publish_channels_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {"publish": {"channels": []}}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.publish.channels'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_render_overrides_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {"render": {"overrides": []}}}}))

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.render.overrides'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_tts_options_metadata_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps({"profiles": {"p1": {"tts": {"options": {"metadata": []}}}}}),
    )

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.tts.options.metadata'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_publish_channels_youtube_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps({"profiles": {"p1": {"publish": {"channels": {"youtube": []}}}}}),
    )

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.publish.channels.youtube'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_rejects_invalid_profile_render_overrides_watermark_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps({"profiles": {"p1": {"render": {"overrides": {"watermark": []}}}}}),
    )

    with pytest.raises(ValueError, match="Invalid env settings section 'profiles.p1.render.overrides.watermark'"):
        await get_runtime_settings()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "section"),
    [
        ({"profiles": {"p1": {"tts": {"voice_id": 123}}}}, "profiles.p1.tts.voice_id"),
        ({"profiles": {"p1": {"tts": {"engine": []}}}}, "profiles.p1.tts.engine"),
        ({"render_profiles": {"0": {"font_size": "large"}}}, "render_profiles.0.font_size"),
        ({"render_profiles": {"0": {"flip": "yes"}}}, "render_profiles.0.flip"),
        ({"publish": {"channels": {"youtube": {"enabled": "yes"}}}}, "publish.channels.youtube.enabled"),
    ],
)
async def test_runtime_settings_rejects_invalid_typed_business_fields(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    section: str,
) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps(payload))

    with pytest.raises(ValueError, match=rf"Invalid env settings section '{section}'"):
        await get_runtime_settings()


@pytest.mark.asyncio
async def test_runtime_settings_allows_missing_publish_channels_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"publish": {}}))

    settings = await get_runtime_settings()

    assert settings["publish"] == {"channels": {}}


@pytest.mark.asyncio
async def test_frontend_editable_settings_masks_secret_bearing_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps(
            {
                "workers": {
                    "TRANSLATE_TIER_CONFIGS": [
                        {
                            "name": "balanced",
                            "api_key": "worker-secret",
                            "token": "worker-token",
                            "secret_ref": "vault://worker",
                            "metadata": {"region": "us-east-1"},
                        }
                    ]
                },
                "profiles": {
                    "p1": {
                        "tts": {
                            "voice_id": "vi_female",
                            "options": {
                                "api_key": "profile-secret",
                                "token": "profile-token",
                                "secret_ref": "vault://profile",
                                "metadata": {"style": "calm"},
                            },
                        }
                    }
                },
                "publish": {
                    "channels": {
                        "youtube": {
                            "enabled": True,
                            "api_key": "publish-secret",
                            "token": "publish-token",
                            "secret_ref": "vault://publish",
                            "metadata": {"playlist": "daily"},
                        }
                    }
                },
            }
        ),
    )

    editable = await get_frontend_editable_settings()

    worker = editable["workers"]["TRANSLATE_TIER_CONFIGS"][0]
    profile_tts_options = editable["profiles"]["p1"]["tts"]["options"]
    publish_channel = editable["publish"]["channels"]["youtube"]

    assert worker["api_key"] == "********"
    assert worker["token"] == "********"
    assert worker["secret_ref"] == "vault://worker"
    assert worker["metadata"] == {"region": "us-east-1"}

    assert profile_tts_options["api_key"] == "********"
    assert profile_tts_options["token"] == "********"
    assert profile_tts_options["secret_ref"] == "vault://profile"
    assert profile_tts_options["metadata"] == {"style": "calm"}

    assert publish_channel["api_key"] == "********"
    assert publish_channel["token"] == "********"
    assert publish_channel["secret_ref"] == "vault://publish"
    assert publish_channel["metadata"] == {"playlist": "daily"}


@pytest.mark.asyncio
async def test_frontend_editable_settings_returns_isolated_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps(
            {
                "workers": {"TRANSLATE_TIER_CONFIGS": [{"name": "balanced", "api_key": "worker-secret"}]},
                "profiles": {"p1": {"tts": {"options": {"token": "profile-token"}}}},
                "publish": {"channels": {"youtube": {"enabled": True, "api_key": "publish-secret"}}},
            }
        ),
    )

    first = await get_frontend_editable_settings()
    first["workers"]["TRANSLATE_TIER_CONFIGS"][0]["api_key"] = "changed"
    first["profiles"]["p1"]["tts"]["options"]["token"] = "changed"
    first["publish"]["channels"]["youtube"]["api_key"] = "changed"

    second = await get_frontend_editable_settings()

    assert second["workers"]["TRANSLATE_TIER_CONFIGS"][0]["api_key"] == "********"
    assert second["profiles"]["p1"]["tts"]["options"]["token"] == "********"
    assert second["publish"]["channels"]["youtube"]["api_key"] == "********"


@pytest.mark.asyncio
async def test_runtime_settings_helpers_share_single_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps(
            {
                "workers": {"TRANSLATE_TIER_CONFIGS": [{"name": "balanced"}]},
                "profiles": {"p2": {"tts": {"voice_id": "edge_vi"}}},
                "render_profiles": {"1": {"orientation": "vertical"}},
            }
        ),
    )

    translate_tiers = await get_worker_setting("TRANSLATE_TIER_CONFIGS")
    voice = await get_tts_voice_for_profile("p2")
    render_profile = await get_render_profile("1")

    assert translate_tiers == [{"name": "balanced"}]
    assert voice == "edge_vi"
    assert render_profile["orientation"] == "vertical"
    assert render_profile["subtitle"]["font_size"] == 48


@pytest.mark.asyncio
async def test_get_render_profile_flattens_video_section_for_render_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import RenderProfilesDB

    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)
    monkeypatch.setattr(
        RenderProfilesDB,
        "get",
        staticmethod(
            lambda profile_id: {
                "id": profile_id,
                "name": "Zoom profile",
                "enabled": True,
                "config": {
                    "video": {
                        "output_scale": 720,
                        "orientation": "horizontal",
                        "zoom": 1.3,
                        "crop_w": 720,
                        "crop_h": 1280,
                        "crop_x": 120,
                        "crop_y": 0,
                        "crop_offset_x": 12,
                        "crop_offset_y": -4,
                        "flip": True,
                        "background_blur": True,
                        "blur_regions": [{"x": 10, "y": 20, "w": 30, "h": 40, "sigma": 12}],
                    },
                    "subtitle": {"font_size": 30},
                    "sync": {"max_additional_speed": 1.15},
                },
            }
        ),
    )

    render_profile = await get_render_profile("zoom-profile")

    assert render_profile["output_scale"] == 720
    assert render_profile["orientation"] == "horizontal"
    assert render_profile["zoom"] == 1.3
    assert render_profile["crop_w"] == 720
    assert render_profile["crop_h"] == 1280
    assert render_profile["crop_x"] == 120
    assert render_profile["crop_y"] == 0
    assert render_profile["crop_offset_x"] == 12
    assert render_profile["crop_offset_y"] == -4
    assert render_profile["flip"] is True
    assert render_profile["background_blur"] is True
    assert render_profile["blur_regions"] == [{"x": 10, "y": 20, "w": 30, "h": 40, "sigma": 12}]
    assert render_profile["subtitle"]["font_size"] == 30
    assert render_profile["sync"]["max_additional_speed"] == 1.15


@pytest.mark.asyncio
async def test_bilibili_tier_config_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        json.dumps(
            {
                "workers": {
                    "BILIBILI_TIER_CONFIG": {
                        "metadata": "member",
                        "download": "master",
                        "source_scan": "vip",
                    }
                }
            }
        ),
    )

    config = await get_bilibili_tier_config()

    assert config == {
        "metadata": "member",
        "download": "master",
        "source_scan": "vip",
    }

@pytest.mark.asyncio
async def test_get_engine_for_voice_resolves_provider_from_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import TTSVoicesDB
    from sever.config.runtime_settings import get_engine_for_voice, reset_voice_engine_cache

    reset_voice_engine_cache()
    monkeypatch.setattr(
        TTSVoicesDB,
        "list",
        staticmethod(
            lambda provider=None: [
                {"voice_id": "BV074_streaming", "provider": "tiktok"},
                {"voice_id": "ngoc_huyen_omni", "provider": "omnivoice"},
                {"voice_id": "ngoc_huyen", "provider": "f5"},
            ]
        ),
    )

    assert await get_engine_for_voice("ngoc_huyen_omni") == "omnivoice"
    assert await get_engine_for_voice("BV074_streaming") == "tiktok"
    assert await get_engine_for_voice("ngoc_huyen") == "f5"
    reset_voice_engine_cache()

@pytest.mark.asyncio
async def test_get_engine_for_voice_returns_none_for_unknown_or_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import TTSVoicesDB
    from sever.config.runtime_settings import get_engine_for_voice, reset_voice_engine_cache

    reset_voice_engine_cache()
    monkeypatch.setattr(
        TTSVoicesDB,
        "list",
        staticmethod(lambda provider=None: [{"voice_id": "BV074_streaming", "provider": "tiktok"}]),
    )

    assert await get_engine_for_voice("auto") is None
    assert await get_engine_for_voice("") is None
    assert await get_engine_for_voice("voice_not_in_registry") is None
    reset_voice_engine_cache()

@pytest.mark.asyncio
async def test_get_engine_for_voice_reloads_registry_on_cache_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import TTSVoicesDB
    from sever.config.runtime_settings import get_engine_for_voice, reset_voice_engine_cache

    reset_voice_engine_cache()
    rows = [{"voice_id": "BV074_streaming", "provider": "tiktok"}]
    monkeypatch.setattr(TTSVoicesDB, "list", staticmethod(lambda provider=None: list(rows)))

    assert await get_engine_for_voice("BV074_streaming") == "tiktok"
    # A voice added after the first load should still resolve without restart.
    rows.append({"voice_id": "new_omni_voice", "provider": "omnivoice"})
    assert await get_engine_for_voice("new_omni_voice") == "omnivoice"
    reset_voice_engine_cache()
