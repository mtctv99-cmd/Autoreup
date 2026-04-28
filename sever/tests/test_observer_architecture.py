from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
OBSERVER_WORKER_PATH = REPO_ROOT / "observer" / "observer_worker.py"
BLACKBOARD_PATH = REPO_ROOT / "core" / "blackboard.py"

_ALLOWED_OBSERVER_WRITES = {
    # Event stream publication/consumer bookkeeping is an approved output channel.
    ("self._event_emitter", "emit"),
    ("self._event_emitter", "ack"),
    ("self._event_emitter", "create_consumer_group"),
}

_ALLOWED_HSET_KEY_BUILDERS = {"metrics_key"}
_FORBIDDEN_HSET_KEY_PREFIXES = (
    "job:",
    "chunk:",
    "segment:",
    "stage:",
    "sv2:worker-control:",
    "worker:",
    "runtime:",
    "control:",
)

_FORBIDDEN_BLACKBOARD_MUTATION_PREFIXES = (
    "append_",
    "create_",
    "delete_",
    "enqueue_",
    "renew_",
    "set_",
)

_FORBIDDEN_REDIS_MUTATIONS = {
    "delete",
    "hdel",
    "hmset",
    "lmove",
    "lpop",
    "lpush",
    "rpop",
    "rpush",
    "set",
    "xadd",
}

_FORBIDDEN_RECOVERY_OR_CONTROL_IMPORT_PREFIXES = (
    "sever.recovery",
    "sever.control.reconciler",
    "sever.control.runtime",
)

_FORBIDDEN_ORCHESTRATION_CALLS = {
    "execute_recovery",
    "reconcile_all",
    "reconcile_once",
    "reconcile_system_action",
    "write_control_state",
}


def _observer_tree() -> ast.Module:
    return ast.parse(OBSERVER_WORKER_PATH.read_text())


def _blackboard_tree() -> ast.Module:
    return ast.parse(BLACKBOARD_PATH.read_text())


def _forbidden_blackboard_mutators() -> set[str]:
    for node in ast.walk(_blackboard_tree()):
        if isinstance(node, ast.ClassDef) and node.name == "BlackboardClient":
            return {
                item.name
                for item in node.body
                if isinstance(item, ast.AsyncFunctionDef)
                and item.name.startswith(_FORBIDDEN_BLACKBOARD_MUTATION_PREFIXES)
            }
    raise AssertionError("BlackboardClient class not found")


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
    return None


def _hset_key_arg(node: ast.Call) -> ast.AST | None:
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg in {"name", "key"}:
            return keyword.value
    return None


def _is_allowed_observer_hset(node: ast.Call) -> bool:
    key_arg = _hset_key_arg(node)
    if key_arg is None:
        return False

    literal_key = _literal_string(key_arg)
    if literal_key is not None:
        return literal_key.startswith("metrics:") and not literal_key.startswith(_FORBIDDEN_HSET_KEY_PREFIXES)

    if isinstance(key_arg, ast.Call):
        return _call_name(key_arg) in _ALLOWED_HSET_KEY_BUILDERS

    return False


def test_observer_only_uses_approved_write_channels() -> None:
    writes: list[tuple[int, str, str | None]] = []
    forbidden_blackboard_mutators = _forbidden_blackboard_mutators()

    for node in ast.walk(_observer_tree()):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        receiver = _call_receiver(node)
        if name in _FORBIDDEN_REDIS_MUTATIONS or name in forbidden_blackboard_mutators:
            writes.append((node.lineno, name, receiver))
        if receiver == "self._redis" and name == "hset":
            if not _is_allowed_observer_hset(node):
                writes.append((node.lineno, name, receiver))
            continue
        if receiver in {"self._redis", "self._event_emitter"} and name is not None:
            if (receiver, name) not in _ALLOWED_OBSERVER_WRITES and name not in {"scan", "hget", "llen", "exists", "consume"}:
                writes.append((node.lineno, name, receiver))

    assert writes == []


def test_observer_does_not_import_recovery_or_control_orchestration() -> None:
    imports: list[tuple[int, str]] = []

    for node in ast.walk(_observer_tree()):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(_FORBIDDEN_RECOVERY_OR_CONTROL_IMPORT_PREFIXES):
                    imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.startswith(_FORBIDDEN_RECOVERY_OR_CONTROL_IMPORT_PREFIXES):
                imports.append((node.lineno, module))

    assert imports == []


def test_observer_does_not_call_recovery_or_control_actions() -> None:
    calls: list[tuple[int, str]] = []

    for node in ast.walk(_observer_tree()):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name in _FORBIDDEN_ORCHESTRATION_CALLS:
            calls.append((node.lineno, name))

    assert calls == []
