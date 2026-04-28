from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
API_ROUTES_DIR = REPO_ROOT / "api" / "routes"
API_SERVICES_DIR = REPO_ROOT / "api" / "services"
API_RUNTIME_SERVICE_PATH = API_SERVICES_DIR / "runtime.py"
API_JOBS_SERVICE_PATH = API_SERVICES_DIR / "jobs.py"
API_WORKERS_SERVICE_PATH = API_SERVICES_DIR / "workers.py"
API_METRICS_SERVICE_PATH = API_SERVICES_DIR / "metrics.py"
API_SYSTEM_SERVICE_PATH = API_SERVICES_DIR / "system.py"
API_SETTINGS_SERVICE_PATH = API_SERVICES_DIR / "settings.py"

_API_ROUTE_PATHS = (
    API_ROUTES_DIR / "jobs.py",
    API_ROUTES_DIR / "workers.py",
    API_ROUTES_DIR / "api.py",
)

_FORBIDDEN_ROUTE_IMPORT_PREFIXES = (
    "sever.recovery",
    "sever.control.reconciler",
)
_FORBIDDEN_ROUTE_CONTROL_IMPORTS = {
    "WorkerControlReconciler",
}
_ALLOWED_RUNTIME_MANAGER_IMPORTS = {
    ("sever.control.runtime", "WorkerRuntimeManager"),
}

_FORBIDDEN_ORCHESTRATION_CALLS = {
    "reconcile_all",
    "reconcile_from_control_state",
    "reconcile_system_action",
    "execute_recovery",
    "run_recovery_once",
    "recover",
}

_FORBIDDEN_REDIS_MUTATIONS = {
    "delete",
    "hdel",
    "hmset",
    "hset",
    "lpush",
    "rpush",
    "set",
    "xadd",
}
_FORBIDDEN_SERVICE_WRITES = {
    "enqueue_stage_item",
    "write_control_state",
}


class _ParentAnnotator(ast.NodeVisitor):
    def generic_visit(self, node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            child.parent = node  # type: ignore[attr-defined]
        super().generic_visit(node)


def _parse(path: Path) -> ast.Module:
    tree = ast.parse(path.read_text())
    _ParentAnnotator().visit(tree)
    return tree


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _call_receiver(node: ast.Call) -> str | None:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    receiver = func.value
    if isinstance(receiver, ast.Attribute) and isinstance(receiver.value, ast.Name):
        return f"{receiver.value.id}.{receiver.attr}"
    if isinstance(receiver, ast.Name):
        return receiver.id
    return None


def _call_contains_model_instantiation(node: ast.Call, model_name: str) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        if child is node:
            continue
        if _call_name(child) == model_name:
            return True
    return False


def _normalized_import_module(path: Path, node: ast.ImportFrom) -> str:
    module = node.module or ""
    if node.level == 0:
        return module

    relative_to = path.relative_to(REPO_ROOT).with_suffix("").parts[:-1]
    package_parts = ["sever", *relative_to]
    keep_count = max(1, len(package_parts) - node.level + 1)
    base_parts = package_parts[:keep_count]
    if module:
        base_parts.extend(module.split("."))
    return ".".join(base_parts)


def _module_matches_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in prefixes)


def _is_allowed_runtime_manager_import(module: str, alias: ast.alias) -> bool:
    return (module, alias.name) in _ALLOWED_RUNTIME_MANAGER_IMPORTS


def _ancestor_function_name(node: ast.AST) -> str | None:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = getattr(current, "parent", None)
    return None


def test_api_routes_do_not_import_recovery_or_control_reconciler_orchestrators() -> None:
    imports: list[tuple[str, int, str]] = []

    for path in _API_ROUTE_PATHS:
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _module_matches_prefix(alias.name, _FORBIDDEN_ROUTE_IMPORT_PREFIXES):
                        imports.append((path.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                module = _normalized_import_module(path, node)
                if _module_matches_prefix(module, _FORBIDDEN_ROUTE_IMPORT_PREFIXES):
                    imports.append((path.name, node.lineno, module))
                for alias in node.names:
                    if alias.name in _FORBIDDEN_ROUTE_CONTROL_IMPORTS:
                        imports.append((path.name, node.lineno, f"{module}.{alias.name}"))
                    if module.startswith("sever.control") and not _is_allowed_runtime_manager_import(module, alias):
                        imports.append((path.name, node.lineno, f"{module}.{alias.name}"))

    assert imports == []


def test_api_routes_do_not_call_orchestration_entrypoints() -> None:
    calls: list[tuple[str, int, str, str | None]] = []

    for path in _API_ROUTE_PATHS:
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name in _FORBIDDEN_ORCHESTRATION_CALLS:
                calls.append((path.name, node.lineno, name, _call_receiver(node)))

    assert calls == []


def test_api_route_handlers_do_not_mutate_redis_directly() -> None:
    calls: list[tuple[str, int, str, str | None, str | None]] = []

    for path in _API_ROUTE_PATHS:
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            receiver = _call_receiver(node)
            if name in _FORBIDDEN_REDIS_MUTATIONS and receiver == "redis":
                calls.append((path.name, node.lineno, name, receiver, _ancestor_function_name(node)))

    assert calls == []


def test_api_runtime_query_service_does_not_own_action_writes() -> None:
    writes: list[tuple[str, int, str, str | None, str | None]] = []

    for service_path in (
        API_RUNTIME_SERVICE_PATH,
        API_WORKERS_SERVICE_PATH,
        API_METRICS_SERVICE_PATH,
        API_SYSTEM_SERVICE_PATH,
    ):
        for node in ast.walk(_parse(service_path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            receiver = _call_receiver(node)
            if name in _FORBIDDEN_REDIS_MUTATIONS and receiver == "redis":
                writes.append((service_path.name, node.lineno, name, receiver, _ancestor_function_name(node)))
            elif name in _FORBIDDEN_SERVICE_WRITES:
                writes.append((service_path.name, node.lineno, name, receiver, _ancestor_function_name(node)))

    assert writes == []


def _function_names(path: Path) -> set[str]:
    return {
        node.name
        for node in ast.walk(_parse(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_api_job_read_model_helpers_live_outside_runtime_service() -> None:
    runtime_names = _function_names(API_RUNTIME_SERVICE_PATH)
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)

    assert "build_job_list_payload" not in runtime_names
    assert "read_job_detail_payload" not in runtime_names
    assert "build_job_list_payload" in jobs_names
    assert "read_job_detail_payload" in jobs_names


def test_api_worker_read_model_helpers_live_outside_runtime_service() -> None:
    runtime_names = _function_names(API_RUNTIME_SERVICE_PATH)
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)

    assert "list_worker_summaries" not in runtime_names
    assert "build_worker_detail_payload" not in runtime_names
    assert "list_worker_summaries" in workers_names
    assert "build_worker_detail_payload" in workers_names


def test_api_metrics_read_model_helpers_live_outside_runtime_service() -> None:
    runtime_names = _function_names(API_RUNTIME_SERVICE_PATH)
    metrics_names = _function_names(API_METRICS_SERVICE_PATH)

    assert "build_metrics_snapshot" not in runtime_names
    assert "build_queue_metrics_snapshot" not in runtime_names
    assert "build_metrics_snapshot" in metrics_names
    assert "build_queue_metrics_snapshot" in metrics_names


def test_api_runtime_remains_compatibility_reexport_surface() -> None:
    runtime_tree = _parse(API_RUNTIME_SERVICE_PATH)
    runtime_function_names = _function_names(API_RUNTIME_SERVICE_PATH)
    allowed_local_functions = {"decode_hash"}
    import_modules: set[str] = set()

    for node in ast.walk(runtime_tree):
        if isinstance(node, ast.ImportFrom):
            import_modules.add(_normalized_import_module(API_RUNTIME_SERVICE_PATH, node))

    assert runtime_function_names <= allowed_local_functions
    assert {
        "sever.api.services.jobs",
        "sever.api.services.workers",
        "sever.api.services.metrics",
        "sever.api.services.system",
    } <= import_modules


def _imported_names_from_module(path: Path, module_name: str) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(_parse(path)):
        if not isinstance(node, ast.ImportFrom):
            continue
        if _normalized_import_module(path, node) != module_name:
            continue
        imported.update(alias.name for alias in node.names)
    return imported


def _import_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add(_normalized_import_module(path, node))
    return modules


def _function_calls(path: Path) -> set[str]:
    return {
        name
        for node in ast.walk(_parse(path))
        if isinstance(node, ast.Call)
        for name in [_call_name(node)]
        if name is not None
    }


def _imported_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _import_aliases_from_modules(path: Path, module_names: set[str]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(_parse(path)):
        if not isinstance(node, ast.ImportFrom):
            continue
        if _normalized_import_module(path, node) not in module_names:
            continue
        for alias in node.names:
            aliases[alias.asname or alias.name] = alias.name
    return aliases


def test_api_system_helpers_live_outside_runtime_service() -> None:
    runtime_names = _function_names(API_RUNTIME_SERVICE_PATH)
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)

    assert "build_system_status_payload" not in runtime_names
    assert "build_system_control_response_payload" not in runtime_names
    assert "build_system_status_payload" in system_names
    assert "build_system_control_response_payload" in system_names


def test_api_route_imports_system_helpers_from_system_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.runtime",
    )
    system_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.system",
    )
    system_helper_names = {
        "build_system_capabilities_payload",
        "build_system_control_response_payload_or_error",
        "system_control_response_from_payload",
        "build_system_status_payload",
        "system_status_response_from_payload",
    }

    assert runtime_imports.isdisjoint(system_helper_names)
    assert system_helper_names <= system_imports


def test_api_settings_policy_lives_in_settings_service() -> None:
    route_path = API_ROUTES_DIR / "api.py"
    forbidden_modules = {
        "sever.config.activation",
        "sever.config.schemas",
    }
    forbidden_policy_names = {
        "activate_config",
        "rollback_config",
        "get_config_history",
        "get_active_config",
        "validate_business_settings",
        "frontend_editable_settings",
    }
    route_imports = _import_modules(route_path)
    route_imported_names = _imported_names(route_path)
    route_calls = _function_calls(route_path)
    route_aliases = _import_aliases_from_modules(route_path, forbidden_modules)

    assert "sever.api.services.settings" in route_imports
    assert forbidden_modules.isdisjoint(route_imports)
    assert forbidden_policy_names.isdisjoint(route_imported_names)
    assert forbidden_policy_names.isdisjoint(route_calls)
    assert route_aliases == {}
    assert set(route_aliases).isdisjoint(route_calls)
    assert set(route_aliases.values()).isdisjoint(route_calls)






def test_api_settings_service_owns_activation_and_schema_boundary() -> None:
    service_imports = _import_modules(API_SETTINGS_SERVICE_PATH)
    service_calls = _function_calls(API_SETTINGS_SERVICE_PATH)

    assert "sever.config.activation" in service_imports
    assert "sever.config.schemas" in service_imports
    assert "activate_config" in service_calls
    assert "rollback_config" in service_calls
    assert "validate_business_settings" in service_calls



def test_api_route_imports_metrics_helpers_from_metrics_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.runtime",
    )
    metrics_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.metrics",
    )
    metrics_helper_names = {
        "metrics_snapshot_response_from_payload",
        "build_metrics_snapshot",
        "queue_metrics_snapshot_response_from_payload",
        "build_queue_metrics_snapshot",
        "worker_metrics_snapshot_response_from_payload",
        "build_worker_metrics_snapshot",
    }

    assert runtime_imports.isdisjoint(metrics_helper_names)
    assert metrics_helper_names <= metrics_imports


def test_api_route_imports_job_helpers_from_jobs_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.runtime",
    )
    jobs_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.jobs",
    )
    job_helper_names = {
        "build_job_list_payload",
        "cancel_job_or_error",
        "create_job_payload",
        "job_audit_response_from_payloads",
        "job_detail_response_from_payload",
        "job_list_response_from_payload",
        "job_summary_response_from_payload",
        "normalize_pagination_limit",
        "normalize_pagination_offset",
        "normalize_status_filters",
        "read_job_audit_response_payloads",
        "read_job_detail_payload_or_error",
    }

    assert runtime_imports.isdisjoint(job_helper_names)
    assert job_helper_names <= jobs_imports


def test_api_route_imports_worker_read_helpers_from_workers_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.runtime",
    )
    workers_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.workers",
    )
    worker_helper_names = {
        "list_worker_summaries",
        "workers_list_response_from_payloads",
    }

    assert runtime_imports.isdisjoint(worker_helper_names)
    assert worker_helper_names <= workers_imports


def test_api_route_imports_worker_control_helpers_from_system_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.runtime",
    )
    system_imports = _imported_names_from_module(
        API_ROUTES_DIR / "api.py",
        "sever.api.services.system",
    )
    worker_control_helper_names = {
        "build_worker_scale_detail_payload_or_error",
        "build_worker_start_detail_payload_or_error",
        "build_worker_stop_detail_payload_or_error",
        "get_worker_detail_payload_or_error",
    }

    assert runtime_imports.isdisjoint(worker_control_helper_names)
    assert worker_control_helper_names <= system_imports


def test_api_route_does_not_own_worker_error_adapters() -> None:
    route_names = _function_names(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    worker_error_adapter_names = {
        "build_invalid_scale_error",
        "build_missing_worker_error",
        "build_unsupported_system_action_error",
    }

    assert route_names.isdisjoint(worker_error_adapter_names)
    assert worker_error_adapter_names <= system_names


def test_api_route_does_not_own_worker_response_adapters() -> None:
    route_names = _function_names(API_ROUTES_DIR / "api.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    worker_response_adapter_names = {
        "worker_detail_from_payload",
        "worker_detail_response_from_payload",
        "worker_instances_from_payload",
    }

    assert route_names.isdisjoint(worker_response_adapter_names)
    assert worker_response_adapter_names <= workers_names


def test_api_route_imports_only_used_service_helpers() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    imported_names = {
        alias.asname or alias.name
        for node in ast.walk(route_tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    used_names = {
        node.id
        for node in ast.walk(route_tree)
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Store)
    }

    unused_forbidden_names = {
        "HTTPException",
        "build_invalid_scale_error",
        "build_missing_worker_error",
        "build_unsupported_system_action_error",
        "worker_detail_from_payload",
    }

    assert imported_names & unused_forbidden_names <= used_names


def test_api_route_does_not_own_job_detail_error_translation() -> None:
    route_names = _function_names(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)

    assert "read_job_detail_payload_or_error" not in route_names
    assert "read_job_detail_payload_or_error" in jobs_names
    assert "build_missing_job_error" in jobs_names


def test_api_route_does_not_own_cancel_job_error_translation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "cancel_job":
            continue
        name = _call_name(node)
        if name == "build_missing_job_error":
            handler_calls.append((node.lineno, name))

    assert handler_calls == []
    assert "cancel_job_or_error" in jobs_names


def test_api_route_does_not_own_worker_detail_error_translation() -> None:
    route_names = _function_names(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)

    assert "_worker_detail_payload_or_404" not in route_names
    assert "get_worker_detail_payload_or_error" in system_names


def test_api_route_does_not_own_worker_start_error_translation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "start_worker":
            continue
        name = _call_name(node)
        if name == "build_missing_worker_error":
            handler_calls.append((node.lineno, name))

    assert handler_calls == []
    assert "build_worker_start_detail_payload_or_error" in system_names


def test_api_route_does_not_own_worker_stop_error_translation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "stop_worker":
            continue
        name = _call_name(node)
        if name == "build_missing_worker_error":
            handler_calls.append((node.lineno, name))

    assert handler_calls == []
    assert "build_worker_stop_detail_payload_or_error" in system_names


def test_api_route_does_not_own_worker_scale_error_translation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "scale_worker":
            continue
        name = _call_name(node)
        if name in {"build_missing_worker_error", "build_invalid_scale_error"}:
            handler_calls.append((node.lineno, name))

    assert handler_calls == []
    assert "build_worker_scale_detail_payload_or_error" in system_names


def test_api_route_does_not_own_system_control_error_translation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "control_system":
            continue
        name = _call_name(node)
        if name == "build_unsupported_system_action_error":
            handler_calls.append((node.lineno, name))

    assert handler_calls == []
    assert "build_system_control_response_payload_or_error" in system_names


def test_api_route_does_not_own_workers_list_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "list_workers":
            continue
        if _call_contains_model_instantiation(node, "WorkersList"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "workers_list_response_from_payloads" in workers_names


def test_api_route_does_not_own_job_summary_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "create_job":
            continue
        if _call_contains_model_instantiation(node, "JobSummary"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "job_summary_response_from_payload" in jobs_names


def test_api_route_does_not_own_create_job_payload_arguments() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    route_owned_inputs: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "create_job":
            continue
        if _call_name(node) in {"uuid4", "isoformat", "__import__"}:
            route_owned_inputs.append((node.lineno, _call_name(node) or ""))

    assert route_owned_inputs == []
    assert "create_job_payload" in jobs_names


def test_api_route_does_not_own_job_list_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "list_jobs":
            continue
        if _call_contains_model_instantiation(node, "JobList"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "job_list_response_from_payload" in jobs_names


def test_api_route_does_not_own_job_detail_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_job":
            continue
        if _call_contains_model_instantiation(node, "JobDetail"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "job_detail_response_from_payload" in jobs_names


def test_api_route_does_not_own_job_audit_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_job_audit":
            continue
        if _call_contains_model_instantiation(node, "AuditRecord"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "job_audit_response_from_payloads" in jobs_names


def test_api_route_does_not_own_metrics_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    metrics_names = _function_names(API_METRICS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_metrics":
            continue
        if _call_contains_model_instantiation(node, "MetricsSnapshot"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "metrics_snapshot_response_from_payload" in metrics_names


def test_api_route_does_not_own_queue_metrics_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    metrics_names = _function_names(API_METRICS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_queue_metrics":
            continue
        if _call_contains_model_instantiation(node, "QueueMetricsSnapshot"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "queue_metrics_snapshot_response_from_payload" in metrics_names


def test_api_route_does_not_own_worker_metrics_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    metrics_names = _function_names(API_METRICS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_worker_metrics":
            continue
        if _call_contains_model_instantiation(node, "WorkerMetricsSnapshot"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "worker_metrics_snapshot_response_from_payload" in metrics_names


def test_api_route_does_not_own_system_status_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_system_status":
            continue
        if _call_contains_model_instantiation(node, "SystemStatus"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "system_status_response_from_payload" in system_names


def test_api_route_does_not_own_system_control_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    system_names = _function_names(API_SYSTEM_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "control_system":
            continue
        if _call_contains_model_instantiation(node, "SystemControlResponse"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "system_control_response_from_payload" in system_names


def test_api_route_does_not_own_worker_detail_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_worker":
            continue
        if _call_contains_model_instantiation(node, "WorkerDetail"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "worker_detail_response_from_payload" in workers_names


def test_api_route_does_not_own_worker_start_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "start_worker":
            continue
        if _call_contains_model_instantiation(node, "WorkerDetail"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "worker_detail_response_from_payload" in workers_names


def test_api_route_does_not_own_worker_stop_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "stop_worker":
            continue
        if _call_contains_model_instantiation(node, "WorkerDetail"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "worker_detail_response_from_payload" in workers_names


def test_api_route_does_not_own_worker_scale_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "api.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "scale_worker":
            continue
        if _call_contains_model_instantiation(node, "WorkerDetail"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "worker_detail_response_from_payload" in workers_names


def test_api_action_service_imports_system_helpers_from_system_service() -> None:
    runtime_imports = _imported_names_from_module(
        REPO_ROOT / "api" / "services" / "actions.py",
        "sever.api.services.runtime",
    )
    system_imports = _imported_names_from_module(
        REPO_ROOT / "api" / "services" / "actions.py",
        "sever.api.services.system",
    )

    assert "desired_state_for_scale" not in runtime_imports
    assert "desired_state_for_scale" in system_imports


def test_api_tests_import_focused_services_instead_of_runtime_compatibility_surface() -> None:
    runtime_imports = _imported_names_from_module(
        REPO_ROOT / "tests" / "test_api_routes.py",
        "sever.api.services.runtime",
    )
    jobs_imports = _imported_names_from_module(
        REPO_ROOT / "tests" / "test_api_routes.py",
        "sever.api.services.jobs",
    )
    system_imports = _imported_names_from_module(
        REPO_ROOT / "tests" / "test_api_routes.py",
        "sever.api.services.system",
    )

    assert runtime_imports == set()
    assert {
        "audit_record_from_payload",
        "build_create_job_fields",
        "build_missing_job_error",
        "job_audit_records_from_payload",
        "job_detail_from_payload",
        "job_list_from_payload",
        "job_summary_from_payload",
    } <= jobs_imports
    assert {"worker_scale_target", "worker_start_target", "worker_stop_target"} <= system_imports


def test_legacy_job_route_imports_job_helpers_from_job_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "jobs.py",
        "sever.api.services.runtime",
    )
    jobs_imports = _imported_names_from_module(
        API_ROUTES_DIR / "jobs.py",
        "sever.api.services.jobs",
    )
    legacy_job_helper_names = {
        "create_legacy_job_payload",
        "read_legacy_job_audit_payloads",
        "read_legacy_job_detail_payload",
    }

    assert runtime_imports.isdisjoint(legacy_job_helper_names)
    assert legacy_job_helper_names <= jobs_imports


def test_legacy_metrics_route_imports_metrics_helpers_from_metrics_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "metrics.py",
        "sever.api.services.runtime",
    )
    metrics_imports = _imported_names_from_module(
        API_ROUTES_DIR / "metrics.py",
        "sever.api.services.metrics",
    )

    assert "build_legacy_metrics_payload" not in runtime_imports
    assert "build_legacy_metrics_payload" in metrics_imports


def test_legacy_workers_route_imports_worker_helpers_from_workers_service() -> None:
    runtime_imports = _imported_names_from_module(
        API_ROUTES_DIR / "workers.py",
        "sever.api.services.runtime",
    )
    workers_imports = _imported_names_from_module(
        API_ROUTES_DIR / "workers.py",
        "sever.api.services.workers",
    )

    assert "read_worker_runtime_payloads" not in runtime_imports
    assert "read_worker_runtime_payloads" in workers_imports


def test_legacy_workers_route_does_not_own_manual_retry_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "workers.py")
    action_names = _function_names(REPO_ROOT / "api" / "services" / "actions.py")
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "manual_retry":
            continue
        if _call_contains_model_instantiation(node, "RetryResponse"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "manual_retry_response_from_payload" in action_names


def test_legacy_metrics_route_does_not_own_metrics_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "metrics.py")
    metrics_names = _function_names(API_METRICS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_metrics":
            continue
        if _call_contains_model_instantiation(node, "MetricsResponse"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "legacy_metrics_response_from_payload" in metrics_names


def test_legacy_workers_route_does_not_own_worker_list_payload_adaptation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "workers.py")
    workers_names = _function_names(API_WORKERS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "list_workers":
            continue
        if _call_name(node) == "dict":
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "legacy_worker_runtime_list_from_payloads" in workers_names


def test_legacy_job_route_does_not_own_job_detail_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "jobs.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_job":
            continue
        if _call_contains_model_instantiation(node, "JobDetailResponse"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "legacy_job_detail_response_from_payload" in jobs_names


def test_legacy_job_route_does_not_own_audit_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "jobs.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "get_job_audit":
            continue
        if _call_contains_model_instantiation(node, "AuditTrailResponse"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "legacy_job_audit_response_from_payloads" in jobs_names


def test_legacy_job_route_does_not_own_create_job_response_instantiation() -> None:
    route_tree = _parse(API_ROUTES_DIR / "jobs.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    handler_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "create_job":
            continue
        if _call_contains_model_instantiation(node, "JobResponse"):
            handler_calls.append((node.lineno, _call_name(node) or ""))

    assert handler_calls == []
    assert "legacy_job_response_from_payload" in jobs_names


def test_legacy_job_route_uses_job_service_for_create_job_write() -> None:
    route_tree = _parse(API_ROUTES_DIR / "jobs.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    forbidden_route_calls: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "create_job":
            continue
        name = _call_name(node)
        receiver = _call_receiver(node)
        if name in {"create_job_record", "build_create_job_fields"}:
            forbidden_route_calls.append((node.lineno, f"{receiver}.{name}" if receiver else name))

    assert forbidden_route_calls == []
    assert "create_job_payload" in jobs_names


def test_legacy_job_route_does_not_own_create_job_payload_arguments() -> None:
    route_tree = _parse(API_ROUTES_DIR / "jobs.py")
    jobs_names = _function_names(API_JOBS_SERVICE_PATH)
    route_owned_inputs: list[tuple[int, str]] = []

    for node in ast.walk(route_tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "create_job":
            continue
        if _call_name(node) in {"uuid4", "isoformat"}:
            route_owned_inputs.append((node.lineno, _call_name(node) or ""))

    assert route_owned_inputs == []
    assert "create_job_payload" in jobs_names
