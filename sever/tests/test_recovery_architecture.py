from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
RECOVERY_DIR = REPO_ROOT / "recovery"
RECOVERY_WORKER_PATH = RECOVERY_DIR / "recovery_worker.py"
RECOVERY_EXECUTOR_PATH = RECOVERY_DIR / "recovery_executor.py"
RECOVERY_AUDIT_PATH = RECOVERY_DIR / "audit.py"

_RECOVERY_PATHS = (RECOVERY_WORKER_PATH, RECOVERY_EXECUTOR_PATH, RECOVERY_AUDIT_PATH)

_FORBIDDEN_AUDIT_MUTATIONS = {"lpush", "rpush", "xadd"}
_FORBIDDEN_QUEUE_MUTATIONS = {"lpush", "rpush"}
_QUEUE_METHODS = {
    "enqueue",
    "enqueue_stage_item",
    "lpush",
    "rpush",
}

_FORBIDDEN_IMPORT_PREFIXES = (
    "sever.api",
    "sever.services",
    "sever.control.runtime",
)

_FORBIDDEN_CONTROL_CALLS = {
    "reconcile",
    "reconcile_all",
    "reconcile_from_control_state",
    "reconcile_once",
    "reconcile_system_action",
    "scale",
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


def _literal_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            for value in node.values
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        )
    return None


def _first_arg_or_keyword(node: ast.Call, names: set[str]) -> ast.AST | None:
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg in names:
            return keyword.value
    return None


def _is_audit_key_arg(node: ast.Call) -> bool:
    key_arg = _first_arg_or_keyword(node, {"name", "key"})
    if key_arg is None:
        return False

    if isinstance(key_arg, ast.Call):
        return _call_name(key_arg) == "audit_key"

    key_text = _literal_string(key_arg)
    return key_text is not None and (
        key_text.startswith("audit:") or key_text.startswith("job:") and ":audit" in key_text
    )


def _is_queue_key_arg(node: ast.Call) -> bool:
    key_arg = _first_arg_or_keyword(node, {"name", "key"})
    if key_arg is None:
        return False

    if isinstance(key_arg, ast.Call):
        return _call_name(key_arg) == "queue_key"

    key_text = _literal_string(key_arg)
    return key_text is not None and key_text.startswith("queue:")


def _ancestor_function_name(node: ast.AST) -> str | None:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = getattr(current, "parent", None)
    return None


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


def _module_matches_forbidden_prefix(module: str) -> bool:
    return any(
        module == prefix or module.startswith(f"{prefix}.")
        for prefix in _FORBIDDEN_IMPORT_PREFIXES
    )


def _is_forbidden_worker_runtime_manager_import(module: str, node: ast.ImportFrom) -> bool:
    imports_worker_runtime_manager = any(
        alias.name == "WorkerRuntimeManager" for alias in node.names
    )
    return imports_worker_runtime_manager and module in {
        "sever.control",
        "sever.control.runtime",
    }


def test_recovery_audit_writes_only_through_audit_helper_or_blackboard() -> None:
    violations: list[tuple[str, int, str, str | None]] = []

    for path in _RECOVERY_PATHS:
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            receiver = _call_receiver(node)

            if name in _FORBIDDEN_AUDIT_MUTATIONS and _is_audit_key_arg(node):
                violations.append((path.name, node.lineno, name, receiver))
                continue

            if path == RECOVERY_WORKER_PATH and name == "append_audit_record":
                violations.append((path.name, node.lineno, name, receiver))
            elif path == RECOVERY_WORKER_PATH and name == "write_audit_trail":
                continue
            elif path == RECOVERY_AUDIT_PATH and name == "append_audit_record":
                continue

    assert violations == []


def test_recovery_requeues_only_through_validated_blackboard_helper() -> None:
    violations: list[tuple[str, int, str, str | None]] = []

    for path in _RECOVERY_PATHS:
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            receiver = _call_receiver(node)

            if name in _FORBIDDEN_QUEUE_MUTATIONS and _is_queue_key_arg(node):
                violations.append((path.name, node.lineno, name, receiver))
                continue

            if name in _QUEUE_METHODS and name != "enqueue_stage_item":
                violations.append((path.name, node.lineno, name, receiver))

    assert violations == []


def test_recovery_does_not_import_api_services_or_runtime_manager() -> None:
    imports: list[tuple[str, int, str]] = []

    for path in _RECOVERY_PATHS:
        tree = _parse(path)
        for node in ast.walk(tree):
            if _ancestor_function_name(node):
                continue
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(_FORBIDDEN_IMPORT_PREFIXES):
                        imports.append((path.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                module = _normalized_import_module(path, node)
                if _module_matches_forbidden_prefix(module):
                    imports.append((path.name, node.lineno, module))
                if _is_forbidden_worker_runtime_manager_import(module, node):
                    imports.append((path.name, node.lineno, module))

    assert imports == []


def test_recovery_does_not_call_control_plane_reconcile_or_system_actions() -> None:
    calls: list[tuple[str, int, str, str | None]] = []

    for path in _RECOVERY_PATHS:
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            receiver = _call_receiver(node)
            if name in _FORBIDDEN_CONTROL_CALLS:
                calls.append((path.name, node.lineno, name, receiver))

    assert calls == []


def test_recovery_runtime_worker_uses_shared_audit_and_validates_requeue_payloads() -> None:
    trees = [_parse(p) for p in (RECOVERY_WORKER_PATH, RECOVERY_EXECUTOR_PATH)]
    audit_calls: list[int] = []
    enqueue_payloads: list[tuple[int, str | None]] = []
    validate_calls_by_function: dict[str | None, list[int]] = {}

    for tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name == "write_audit_trail":
                audit_calls.append(node.lineno)
            elif name == "enqueue_stage_item":
                payload_arg = node.args[1] if len(node.args) > 1 else None
                if payload_arg is None:
                    for keyword in node.keywords:
                        if keyword.arg == "payload":
                            payload_arg = keyword.value
                            break
                payload_origin: str | None = None
                if isinstance(payload_arg, ast.Name):
                    function_node = getattr(node, "parent", None)
                    while function_node is not None and not isinstance(
                        function_node, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ):
                        function_node = getattr(function_node, "parent", None)
                    if function_node is not None:
                        for candidate in ast.walk(function_node):
                            if not isinstance(candidate, ast.Assign):
                                continue
                            if not any(
                                isinstance(target, ast.Name) and target.id == payload_arg.id
                                for target in candidate.targets
                            ):
                                continue
                            value = candidate.value
                            if isinstance(value, ast.Await):
                                value = value.value
                            if isinstance(value, ast.Call):
                                payload_origin = _call_name(value)
                elif isinstance(payload_arg, ast.Call):
                    payload_origin = _call_name(payload_arg)
                enqueue_payloads.append((node.lineno, payload_origin))
            elif name == "validate_queue_item":
                validate_calls_by_function.setdefault(_ancestor_function_name(node), []).append(node.lineno)

    assert audit_calls
    assert enqueue_payloads
    assert all(origin == "_build_queue_payload" for _, origin in enqueue_payloads)
    assert validate_calls_by_function.get("_build_queue_payload")
