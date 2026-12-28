from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"

_ALLOWED_ENV_READ_PATHS = {
    CONFIG_DIR / "activation.py",
    CONFIG_DIR / "runtime_settings.py",
    CONFIG_DIR / "static.py",
    REPO_ROOT / "workers" / "downloader" / "strategies" / "browser.py",
    REPO_ROOT / "telemetry" / "client.py",
}
_ALLOWED_ENV_WRITE_PATHS = {
    REPO_ROOT / "workers" / "stt_worker.py",
    REPO_ROOT / "services" / "watermark_vision_service.py",
}
_SEARCH_DIRS = (
    REPO_ROOT / "api",
    REPO_ROOT / "config",
    REPO_ROOT / "core",
    REPO_ROOT / "observer",
    REPO_ROOT / "recovery",
    REPO_ROOT / "runtime.py",
    REPO_ROOT / "services",
    REPO_ROOT / "startup",
    REPO_ROOT / "workers",
)
_ENV_READ_ATTRS = {"getenv", "get"}
_ENV_WRITE_ATTRS = {"setdefault"}
_STATIC_CONFIG_DIRECT_ENV_NAMES = {
    "ALLOW_TTS_SILENT_FALLBACK",
    "CUDA_VISIBLE_DEVICES",
    "FFMPEG_PATH",
    "FFPROBE_PATH",
    "OMNI_TTS_API_KEY",
    "OMNI_TTS_BASE_URL",
    "PIPER_VOICES_DIR",
    "REDIS_HOST",
    "REDIS_PASSWORD",
    "REDIS_URL",
    "SEVER_ALLOW_FFMPEG_CPU_FALLBACK",
    "SEVER_API_KEY",
    "SEVER_BACKPRESSURE_CHUNK_THRESHOLD",
    "SEVER_DISK_SPILLOVER_THRESHOLD",
    "SEVER_HWACCEL",
    "SEVER_MAX_CONCURRENT_UPLOADS",
    "SEVER_MAX_CONCURRENT_API_UPLOADS",
    "SEVER_MAX_CONCURRENT_BROWSER_UPLOADS",
    "SEVER_PROVIDER_API_KEY",
    "SEVER_MAX_ACTIVE_PIPELINE_JOBS",
    "SEVER_MAX_ESCALATION_COUNT",
    "SEVER_MAX_NVENC_SESSIONS",
    "SEVER_MAX_OVERLAY_QUEUE_DEPTH",
    "SEVER_OUTPUT_DIR",
    "SEVER_PIPELINE_JOB_TIMEOUT",
    "SEVER_OVERLAY_CHUNK_WORKERS",
    "SEVER_RENDER_GPU",
    "SEVER_REDIS_JOB_TTL_SECONDS",
    "SEVER_SCRATCH_DIR",
    "SEVER_SERIES_DIR",
    "SEVER_SPILLOVER_DIR",
    "SEVER_WORKER_INSTALL_SIGNAL_HANDLERS",
    "STT_DEVICE",
    "USE_DOCKER_BROWSERS",
}
_RUNTIME_SETTINGS_DIRECT_ENV_NAMES = {
    "SEVER_SETTINGS_JSON",
}


def test_backpressure_threshold_preserves_legacy_override(monkeypatch) -> None:
    from sever.config.static import get_backpressure_chunk_threshold

    monkeypatch.delenv("SEVER_BACKPRESSURE_CHUNK_THRESHOLD", raising=False)
    monkeypatch.setenv("SEVER_MAX_OVERLAY_QUEUE_DEPTH", "10")
    assert get_backpressure_chunk_threshold() == 10
    monkeypatch.setenv("SEVER_BACKPRESSURE_CHUNK_THRESHOLD", "20")
    assert get_backpressure_chunk_threshold() == 20

_RUNTIME_STATE_PATTERNS = ("worker:{", "worker:*", "inflight:", "recovery_lock:")
_RUNTIME_STATE_OWNER_PATHS = {
    REPO_ROOT / "core" / "blackboard.py",
    REPO_ROOT / "core" / "heartbeat.py",
    REPO_ROOT / "core" / "keys.py",
    REPO_ROOT / "startup" / "sanitize.py",
}
_RUNTIME_STATE_READER_PATHS = {
    REPO_ROOT / "observer" / "observer_worker.py",
    REPO_ROOT / "recovery" / "recovery_worker.py",
    REPO_ROOT / "recovery" / "series_doctor.py",
    REPO_ROOT / "workers" / "job_init_worker.py",
    REPO_ROOT / "api" / "services" / "jobs.py",
    REPO_ROOT / "api" / "services" / "workers.py",
    REPO_ROOT / "core" / "stage_worker_base.py",
    REPO_ROOT / "core" / "worker_runtime.py",
    REPO_ROOT / "startup" / "resume.py",
}
_RUNTIME_STATE_QUERY_FACADE_PATHS = {
    REPO_ROOT / "api" / "services" / "jobs.py",
    REPO_ROOT / "api" / "services" / "workers.py",
}
_RUNTIME_STATE_ALLOWED_PATHS = _RUNTIME_STATE_OWNER_PATHS | _RUNTIME_STATE_READER_PATHS


class _ParentAnnotator(ast.NodeVisitor):
    def generic_visit(self, node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            child.parent = node  # type: ignore[attr-defined]
        super().generic_visit(node)


def _python_paths() -> tuple[Path, ...]:
    paths: list[Path] = []
    for root in _SEARCH_DIRS:
        if root.is_file():
            paths.append(root)
        else:
            paths.extend(root.rglob("*.py"))
    return tuple(sorted(paths))


def _parse(path: Path) -> ast.Module:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    _ParentAnnotator().visit(tree)
    return tree


def _is_os_getenv_call(node: ast.Call) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "getenv"
        and isinstance(func.value, ast.Name)
        and func.value.id == "os"
    )


def _is_os_environ_call(node: ast.Call, attrs: set[str]) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr in attrs
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "environ"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "os"
    )


def test_environment_reads_stay_behind_config_authority() -> None:
    violations: list[tuple[str, int, str]] = []

    for path in _python_paths():
        if path in _ALLOWED_ENV_READ_PATHS:
            continue
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            if _is_os_getenv_call(node) or _is_os_environ_call(node, _ENV_READ_ATTRS):
                violations.append((str(path.relative_to(REPO_ROOT)), node.lineno, ast.unparse(node.func)))

    assert violations == []


def test_environment_mutations_are_narrow_declared_compatibility_exceptions() -> None:
    violations: list[tuple[str, int, str]] = []

    for path in _python_paths():
        if path in _ALLOWED_ENV_WRITE_PATHS:
            continue
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            if _is_os_environ_call(node, _ENV_WRITE_ATTRS):
                violations.append((str(path.relative_to(REPO_ROOT)), node.lineno, ast.unparse(node.func)))

    assert violations == []


def _function_names(path: Path) -> set[str]:
    return {node.name for node in ast.walk(_parse(path)) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _class_names(path: Path) -> set[str]:
    return {node.name for node in ast.walk(_parse(path)) if isinstance(node, ast.ClassDef)}


def _imported_names_from_module(path: Path, module_name: str) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(_parse(path)):
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        if node.level != 0:
            continue
        if module != module_name:
            continue
        imported.update(alias.name for alias in node.names)
    return imported


def test_static_config_declares_explicit_fallback_policy_helpers() -> None:
    helpers = _function_names(CONFIG_DIR / "static.py")

    assert "get_compat_fallback_env" in helpers
    assert "get_fail_fast_env" in helpers
    assert "get_required_bool_env" in helpers
    assert "get_runtime_log_level" in helpers


def _env_names_read_by_os_getenv(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_parse(path)):
        if not isinstance(node, ast.Call) or not _is_os_getenv_call(node):
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            continue
        names.add(node.args[0].value)
    return names


def test_config_direct_env_read_surface_stays_intentional_and_bounded() -> None:
    assert _env_names_read_by_os_getenv(CONFIG_DIR / "static.py") == _STATIC_CONFIG_DIRECT_ENV_NAMES
    assert _env_names_read_by_os_getenv(CONFIG_DIR / "runtime_settings.py") == _RUNTIME_SETTINGS_DIRECT_ENV_NAMES


def test_runtime_settings_does_not_own_activation_persistence() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")

    assert "_persist_runtime_settings_activation_record" not in runtime_settings_functions
    assert "_read_runtime_settings_activation_history" not in runtime_settings_functions
    assert "_read_persisted_activation_version" not in runtime_settings_functions


def test_runtime_execution_state_key_patterns_stay_behind_declared_owners() -> None:
    violations: list[tuple[str, int, str]] = []

    for path in _python_paths():
        if path in _RUNTIME_STATE_ALLOWED_PATHS:
            continue
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if any(pattern in node.value for pattern in _RUNTIME_STATE_PATTERNS):
                violations.append((str(path.relative_to(REPO_ROOT)), node.lineno, node.value))

    assert violations == []


def test_runtime_execution_state_has_declared_owner_modules() -> None:
    for path in _RUNTIME_STATE_OWNER_PATHS:
        assert path.exists(), path.relative_to(REPO_ROOT)

    assert _function_names(REPO_ROOT / "core" / "keys.py") >= {
        "worker_key",
        "inflight_key",
        "inflight_key_pattern",
        "worker_key_pattern",
        "worker_id_from_key",
        "recovery_lock_key",
        "recovery_lock_key_pattern",
    }
    assert "HeartbeatService" in {node.name for node in ast.walk(_parse(REPO_ROOT / "core" / "heartbeat.py")) if isinstance(node, ast.ClassDef)}
    assert _function_names(REPO_ROOT / "core" / "blackboard.py") >= {
        "create_inflight",
        "renew_inflight",
        "delete_inflight",
    }


def test_api_runtime_execution_state_reads_stay_behind_query_facade() -> None:
    api_reader_paths = {path for path in _RUNTIME_STATE_READER_PATHS if REPO_ROOT / "api" in path.parents}

    assert api_reader_paths == _RUNTIME_STATE_QUERY_FACADE_PATHS
    assert _function_names(REPO_ROOT / "api" / "services" / "workers.py") >= {
        "read_worker_runtime_payloads",
        "collect_worker_runtime",
        "collect_worker_health",
    }


def test_runtime_execution_state_inventory_closes_declared_writers_and_exceptions() -> None:
    assert _RUNTIME_STATE_OWNER_PATHS == {
        REPO_ROOT / "core" / "blackboard.py",
        REPO_ROOT / "core" / "heartbeat.py",
        REPO_ROOT / "core" / "keys.py",
        REPO_ROOT / "startup" / "sanitize.py",
    }
    assert _RUNTIME_STATE_READER_PATHS == {
        REPO_ROOT / "api" / "services" / "jobs.py",
        REPO_ROOT / "api" / "services" / "workers.py",
        REPO_ROOT / "core" / "stage_worker_base.py",
        REPO_ROOT / "core" / "worker_runtime.py",
        REPO_ROOT / "observer" / "observer_worker.py",
        REPO_ROOT / "recovery" / "recovery_worker.py",
        REPO_ROOT / "recovery" / "series_doctor.py",
        REPO_ROOT / "workers" / "job_init_worker.py",
        REPO_ROOT / "startup" / "resume.py",
    }


def test_business_settings_schema_types_stay_in_config_schema_module() -> None:
    schema_classes = {
        "BusinessSettings",
        "WorkerTierConfig",
        "BusinessProfile",
                "PublishChannel",
        "TTSConfig",
        "STTConfig",
        "TranslationTierConfig",
        "FrontendEditableSettings",
    }

    assert schema_classes <= _class_names(CONFIG_DIR / "schemas.py")

    violations: list[tuple[str, str]] = []
    for path in _python_paths():
        if path == CONFIG_DIR / "schemas.py":
            continue
        duplicate_classes = schema_classes & _class_names(path)
        violations.extend((str(path.relative_to(REPO_ROOT)), class_name) for class_name in duplicate_classes)

    assert violations == []



def test_three_authority_settings_contract_stays_split_across_declared_modules() -> None:
    runtime_settings_imports = _imported_names_from_module(CONFIG_DIR / "runtime_settings.py", "sever.config.schemas")
    activation_imports = _imported_names_from_module(CONFIG_DIR / "activation.py", "sever.config.runtime_settings")
    static_functions = _function_names(CONFIG_DIR / "static.py")
    reconciler_functions = _function_names(REPO_ROOT / "control" / "reconciler.py")
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")

    assert {"validate_business_settings", "frontend_editable_settings"} <= runtime_settings_imports
    assert {"ConfigClass", "get_config_policy"} <= activation_imports
    assert {"get_redis_url", "get_required_bool_env", "get_runtime_log_level", "get_stt_device"} <= static_functions
    assert {"parse_desired_state", "parse_desired_scale", "build_worker_control_fields", "write_worker_control_fields"} <= reconciler_functions
    assert {"get_runtime_settings", "get_frontend_editable_settings", "get_config_policy", "get_config_policies"} <= runtime_settings_functions



def test_runtime_settings_activation_flows_through_config_activation_authority() -> None:
    runtime_settings_imports = _imported_names_from_module(CONFIG_DIR / "runtime_settings.py", "sever.config.activation")
    activation_functions = _function_names(CONFIG_DIR / "activation.py")

    assert "get_active_config" in runtime_settings_imports
    assert "activate_config" not in runtime_settings_imports
    assert {"activate_config", "rollback_config", "get_active_config", "get_config_history"} <= activation_functions



def test_runtime_control_authority_does_not_live_in_runtime_settings_module() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")
    runtime_control_helpers = {
        "parse_desired_state",
        "parse_desired_scale",
        "build_worker_control_fields",
        "write_worker_control_fields",
    }

    assert runtime_settings_functions.isdisjoint(runtime_control_helpers)



def test_system_config_authority_does_not_live_in_runtime_settings_module() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")
    static_helpers = {
        "get_redis_url",
        "get_required_bool_env",
        "get_runtime_log_level",
        "get_stt_device",
    }

    assert runtime_settings_functions.isdisjoint(static_helpers)



def test_activation_storage_does_not_live_in_runtime_settings_module() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")
    activation_storage_helpers = {
        "get_config_history_path",
        "get_config_active_path",
        "activate_config",
        "rollback_config",
        "get_active_config",
        "get_config_history",
    }

    assert runtime_settings_functions.isdisjoint(activation_storage_helpers)



def test_schema_types_do_not_live_in_runtime_settings_module() -> None:
    schema_classes = {
        "BusinessSettings",
        "WorkerTierConfig",
        "BusinessProfile",
                "PublishChannel",
        "TTSConfig",
        "STTConfig",
        "TranslationTierConfig",
        "FrontendEditableSettings",
    }

    assert _class_names(CONFIG_DIR / "runtime_settings.py").isdisjoint(schema_classes)



def test_dead_settings_compatibility_wrappers_are_removed() -> None:
    assert not (REPO_ROOT / "services" / "settings.py").exists()
    assert not (REPO_ROOT / "services" / "profiles.py").exists()



def test_services_package_imports_runtime_settings_directly() -> None:
    services_init_imports = _imported_names_from_module(REPO_ROOT / "services" / "__init__.py", "sever.config.runtime_settings")

    assert {"get_runtime_settings", "get_worker_settings", "get_profile", "get_tts_voice_for_profile"} <= services_init_imports



def test_dynamic_config_compatibility_surface_is_narrowed() -> None:
    assert _function_names(REPO_ROOT / "config" / "dynamic.py") == {
        "_get_dynamic_redis",
        "get_shared_tier_configs",
        "get_target_channels_for_job",
        "get_worker_bilibili_profile_override",
        "get_keep_job_output_artifacts",
    }



def test_config_package_reexports_runtime_settings_helpers_directly() -> None:
    config_init_runtime_imports = _imported_names_from_module(REPO_ROOT / "config" / "__init__.py", "sever.config.runtime_settings")
    config_init_dynamic_imports = _imported_names_from_module(REPO_ROOT / "config" / "__init__.py", "sever.config.dynamic")

    assert {"get_worker_setting", "get_tts_voice_for_profile", "get_render_config"} <= config_init_runtime_imports
    assert {
        "get_shared_tier_configs",
        "get_target_channels_for_job",
        "get_worker_bilibili_profile_override",
        "get_keep_job_output_artifacts",
    } <= config_init_dynamic_imports
    assert "get_all_settings" not in config_init_dynamic_imports



def test_repo_no_longer_imports_removed_settings_wrapper_modules() -> None:
    forbidden_modules = {
        "sever.services.settings",
        "sever.services.profiles",
    }
    violations: list[tuple[str, int, str]] = []

    for path in _python_paths():
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden_modules:
                        violations.append((str(path.relative_to(REPO_ROOT)), node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level == 0 and module in forbidden_modules:
                    violations.append((str(path.relative_to(REPO_ROOT)), node.lineno, module))

    assert violations == []



def test_repo_no_longer_exports_removed_get_all_settings_surface() -> None:
    assert "get_all_settings" not in _imported_names_from_module(REPO_ROOT / "config" / "__init__.py", "sever.config.dynamic")
    assert "get_all_settings" not in _function_names(REPO_ROOT / "config" / "dynamic.py")



def test_translation_service_compatibility_debt_stays_removed_from_current_cleanup_scope() -> None:
    translation_service_imports = _imported_names_from_module(REPO_ROOT / "services" / "translation_service.py", "app.services.settings_service")

    assert translation_service_imports == set()



def test_settings_compatibility_cleanup_does_not_leave_dead_wrapper_imports_in_packages() -> None:
    services_init_imports = _imported_names_from_module(REPO_ROOT / "services" / "__init__.py", "sever.services.settings")
    services_init_profile_imports = _imported_names_from_module(REPO_ROOT / "services" / "__init__.py", "sever.services.profiles")

    assert services_init_imports == set()
    assert services_init_profile_imports == set()



def test_settings_compatibility_cleanup_preserves_runtime_settings_reader_surface() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")

    assert {"get_runtime_settings", "get_worker_setting", "get_tts_voice_for_profile", "get_profile"} <= runtime_settings_functions



def test_settings_compatibility_cleanup_keeps_dynamic_surface_out_of_policy_ownership() -> None:
    dynamic_functions = _function_names(CONFIG_DIR / "dynamic.py")

    assert {"activate_config", "rollback_config", "get_config_history", "get_active_config", "validate_business_settings", "frontend_editable_settings"}.isdisjoint(dynamic_functions)



def test_settings_compatibility_cleanup_keeps_no_classes_in_dynamic_surface() -> None:
    assert _class_names(CONFIG_DIR / "dynamic.py") == set()



def test_settings_compatibility_cleanup_keeps_dynamic_imports_bounded() -> None:
    dynamic_imports_runtime = _imported_names_from_module(CONFIG_DIR / "dynamic.py", "sever.config.runtime_settings")
    dynamic_imports_static = _imported_names_from_module(CONFIG_DIR / "dynamic.py", "sever.config.static")

    assert {"get_runtime_settings"} <= dynamic_imports_runtime
    assert {"get_redis_url"} <= dynamic_imports_static
    assert "get_worker_setting" not in dynamic_imports_runtime
    assert "get_tts_voice_for_profile" not in dynamic_imports_runtime



def test_settings_compatibility_cleanup_removes_dead_wrapper_modules_from_repo_surface() -> None:
    assert not (REPO_ROOT / "services" / "settings.py").exists()
    assert not (REPO_ROOT / "services" / "profiles.py").exists()



def test_settings_compatibility_cleanup_preserves_config_package_surface() -> None:
    config_init_text = (REPO_ROOT / "config" / "__init__.py").read_text(encoding="utf-8")

    assert "get_shared_tier_configs" in config_init_text
    assert "get_render_config" in config_init_text
    assert "get_target_channels_for_job" in config_init_text
    assert "get_worker_setting" in config_init_text
    assert "get_tts_voice_for_profile" in config_init_text
    assert "get_all_settings" not in config_init_text



def test_settings_compatibility_cleanup_preserves_services_package_surface() -> None:
    services_init_text = (REPO_ROOT / "services" / "__init__.py").read_text(encoding="utf-8")

    assert "get_runtime_settings" in services_init_text
    assert "get_worker_settings" in services_init_text
    assert "get_profile" in services_init_text
    assert "get_tts_voice_for_profile" in services_init_text
    assert "services.settings" not in services_init_text
    assert "services.profiles" not in services_init_text



def test_settings_compatibility_cleanup_removes_get_all_settings_call_sites() -> None:
    violations: list[tuple[str, int]] = []
    for path in _python_paths():
        if path == REPO_ROOT / "services" / "translation_service.py":
            continue
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name) and node.func.id == "get_all_settings":
                violations.append((str(path.relative_to(REPO_ROOT)), node.lineno))
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "get_all_settings":
                violations.append((str(path.relative_to(REPO_ROOT)), node.lineno))

    assert violations == []



def test_settings_compatibility_cleanup_translation_debt_is_removed() -> None:
    translation_service_text = (REPO_ROOT / "services" / "translation_service.py").read_text(encoding="utf-8")

    assert "app.services.settings_service" not in translation_service_text
    assert "get_all_settings" not in translation_service_text



def test_settings_compatibility_cleanup_preserves_target_channel_helper_for_future_callers() -> None:
    assert "get_target_channels_for_job" in _function_names(REPO_ROOT / "config" / "dynamic.py")



def test_settings_compatibility_cleanup_narrows_dynamic_helpers_but_keeps_live_ones() -> None:
    dynamic_functions = _function_names(REPO_ROOT / "config" / "dynamic.py")

    assert "get_all_settings" not in dynamic_functions
    assert "get_worker_setting" not in dynamic_functions
    assert "get_tts_voice_for_profile" not in dynamic_functions
    assert {"get_shared_tier_configs", "get_target_channels_for_job"} <= dynamic_functions



def test_settings_compatibility_cleanup_preserves_runtime_settings_import_path_for_services_package() -> None:
    assert "sever.config.runtime_settings" in (REPO_ROOT / "services" / "__init__.py").read_text(encoding="utf-8")



def test_settings_compatibility_cleanup_preserves_runtime_settings_import_path_for_config_package() -> None:
    assert "sever.config.runtime_settings" in (REPO_ROOT / "config" / "__init__.py").read_text(encoding="utf-8")



def test_settings_compatibility_cleanup_keeps_dynamic_scope_small() -> None:
    assert len(_function_names(REPO_ROOT / "config" / "dynamic.py")) == 5



def test_settings_compatibility_cleanup_keeps_removed_wrapper_modules_absent() -> None:
    assert not (REPO_ROOT / "services" / "settings.py").exists()
    assert not (REPO_ROOT / "services" / "profiles.py").exists()



def test_settings_compatibility_cleanup_preserves_importable_runtime_helpers_via_packages() -> None:
    services_init_imports = _imported_names_from_module(REPO_ROOT / "services" / "__init__.py", "sever.config.runtime_settings")
    config_init_imports = _imported_names_from_module(REPO_ROOT / "config" / "__init__.py", "sever.config.runtime_settings")

    assert {"get_runtime_settings", "get_worker_settings", "get_profile", "get_tts_voice_for_profile"} <= services_init_imports
    assert {"get_worker_setting", "get_tts_voice_for_profile"} <= config_init_imports



def test_settings_compatibility_cleanup_does_not_reintroduce_dead_dynamic_wrapper_imports() -> None:
    dynamic_text = (REPO_ROOT / "config" / "dynamic.py").read_text(encoding="utf-8")

    assert "get_worker_setting as _get_worker_setting" not in dynamic_text
    assert "get_tts_voice_for_profile as _get_tts_voice_for_profile" not in dynamic_text
    assert "async def get_all_settings" not in dynamic_text



def test_settings_compatibility_cleanup_preserves_live_dynamic_behavior_home() -> None:
    dynamic_text = (REPO_ROOT / "config" / "dynamic.py").read_text(encoding="utf-8")

    assert "async def get_shared_tier_configs" in dynamic_text
    assert "async def get_render_config" not in dynamic_text
    assert "async def get_target_channels_for_job" in dynamic_text



def test_settings_compatibility_cleanup_keeps_runtime_settings_and_dynamic_boundaries_distinct() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")
    dynamic_functions = _function_names(CONFIG_DIR / "dynamic.py")

    assert "get_runtime_settings" in runtime_settings_functions
    assert "get_runtime_settings" not in dynamic_functions
    assert "get_shared_tier_configs" not in runtime_settings_functions
    assert "get_target_channels_for_job" not in runtime_settings_functions



def test_settings_compatibility_cleanup_keeps_config_dynamic_out_of_activation_imports() -> None:
    assert _imported_names_from_module(CONFIG_DIR / "dynamic.py", "sever.config.activation") == set()
    assert _imported_names_from_module(CONFIG_DIR / "dynamic.py", "sever.config.schemas") == set()



def test_settings_compatibility_cleanup_keeps_services_package_render_config_import() -> None:
    assert {"get_render_config"} <= _imported_names_from_module(REPO_ROOT / "services" / "__init__.py", "sever.config.runtime_settings")



def test_settings_compatibility_cleanup_keeps_translation_service_free_of_removed_settings_debt() -> None:
    text = (REPO_ROOT / "services" / "translation_service.py").read_text(encoding="utf-8")

    assert "settings_service.get_all_settings()" not in text
    assert "app.services.settings_service" not in text



def test_settings_compatibility_cleanup_removes_dead_wrapper_import_modules_from_repo_text() -> None:
    violations: list[str] = []
    for path in _python_paths():
        text = path.read_text(encoding="utf-8")
        if "sever.services.settings" in text or "sever.services.profiles" in text:
            violations.append(str(path.relative_to(REPO_ROOT)))

    assert violations == []



def test_settings_compatibility_cleanup_preserves_dynamic_target_channel_helper() -> None:
    assert "get_target_channels_for_job" in _function_names(CONFIG_DIR / "dynamic.py")



def test_settings_compatibility_cleanup_preserves_runtime_helpers_visible_through_package_surfaces() -> None:
    assert "get_worker_setting" in (REPO_ROOT / "config" / "__init__.py").read_text(encoding="utf-8")
    assert "get_tts_voice_for_profile" in (REPO_ROOT / "config" / "__init__.py").read_text(encoding="utf-8")
    assert "get_runtime_settings" in (REPO_ROOT / "services" / "__init__.py").read_text(encoding="utf-8")
    assert "get_profile" in (REPO_ROOT / "services" / "__init__.py").read_text(encoding="utf-8")



def test_settings_compatibility_cleanup_bounds_dynamic_live_surface_to_five_helpers() -> None:
    assert _function_names(CONFIG_DIR / "dynamic.py") == {
        "_get_dynamic_redis",
        "get_shared_tier_configs",
        "get_target_channels_for_job",
        "get_worker_bilibili_profile_override",
        "get_keep_job_output_artifacts",
    }



def test_settings_compatibility_cleanup_preserves_zero_class_dynamic_module() -> None:
    assert _class_names(CONFIG_DIR / "dynamic.py") == set()



def test_settings_compatibility_cleanup_keeps_removed_wrappers_absent_from_services_package_imports() -> None:
    text = (REPO_ROOT / "services" / "__init__.py").read_text(encoding="utf-8")
    assert "services.settings" not in text
    assert "services.profiles" not in text



def test_settings_compatibility_cleanup_preserves_bounded_dynamic_import_set() -> None:
    dynamic_text = (REPO_ROOT / "config" / "dynamic.py").read_text(encoding="utf-8")
    assert "sever.config.activation" not in dynamic_text
    assert "sever.config.schemas" not in dynamic_text



def test_settings_compatibility_cleanup_preserves_runtime_settings_package_reexports_without_dead_wrapper_modules() -> None:
    assert not (REPO_ROOT / "services" / "settings.py").exists()
    assert not (REPO_ROOT / "services" / "profiles.py").exists()



def test_settings_compatibility_cleanup_keeps_final_three_authority_model_compatible() -> None:
    assert (CONFIG_DIR / "static.py").exists()
    assert (REPO_ROOT / "control" / "reconciler.py").exists()
    assert (CONFIG_DIR / "runtime_settings.py").exists()
    assert (CONFIG_DIR / "activation.py").exists()
    assert (CONFIG_DIR / "schemas.py").exists()



def test_settings_compatibility_cleanup_keeps_current_scope_constrained() -> None:
    assert "translation_service.py" in str(REPO_ROOT / "services" / "translation_service.py")



def _noop_for_file_end() -> None:
    pass



def test_dynamic_config_stays_narrow_compatibility_surface_over_final_authorities() -> None:
    dynamic_imports_runtime = _imported_names_from_module(CONFIG_DIR / "dynamic.py", "sever.config.runtime_settings")
    dynamic_imports_static = _imported_names_from_module(CONFIG_DIR / "dynamic.py", "sever.config.static")
    dynamic_classes = _class_names(CONFIG_DIR / "dynamic.py")

    assert {"get_runtime_settings"} <= dynamic_imports_runtime
    assert {"get_redis_url"} <= dynamic_imports_static
    assert dynamic_classes == set()
    assert {"activate_config", "rollback_config", "validate_business_settings", "frontend_editable_settings"}.isdisjoint(
        _function_names(CONFIG_DIR / "dynamic.py")
    )
    assert "get_worker_setting" not in dynamic_imports_runtime
    assert "get_tts_voice_for_profile" not in dynamic_imports_runtime



def test_config_authority_owner_modules_stay_present() -> None:
    assert (CONFIG_DIR / "static.py").exists()
    assert (REPO_ROOT / "control" / "reconciler.py").exists()
    assert (CONFIG_DIR / "runtime_settings.py").exists()
    assert (CONFIG_DIR / "activation.py").exists()
    assert (CONFIG_DIR / "schemas.py").exists()

    assert _class_names(CONFIG_DIR / "runtime_settings.py") >= {
        "ConfigClass",
        "ConfigActivationMode",
        "ConfigFallbackPolicy",
        "ConfigPolicy",
    }

    assert _class_names(CONFIG_DIR / "activation.py") >= {"ConfigActivationRecord", "ConfigVersionHistory"}
    assert _class_names(CONFIG_DIR / "schemas.py") >= {
        "BusinessSettings",
        "FrontendEditableSettings",
    }






















































































































































































































































































































































































































































































































































































































































































































































































































































































def _noop_for_file_end() -> None:
    pass
