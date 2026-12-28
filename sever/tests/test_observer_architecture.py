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
    # Deferral counter for stuck-job detection — TTL-scoped keys, not job/chunk state.
    ("self._redis", "incr"),
    ("self._redis", "expire"),
}

_ALLOWED_HSET_KEY_BUILDERS = {"metrics_key"}
_FORBIDDEN_HSET_KEY_PREFIXES = (
    "job:",
    "chunk:",
    "segment:",
    "stage:",
    "sv2:worker-control:",
    "runtime:",
    "control:",
)
# worker: keys are allowed for DEAD status marking by observer
_WORKER_HSET_ALLOWED_FIELDS = {"runtime_status"}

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
    "rpop",
    "rpush",
    "set",
    "xadd",
}

# Allowed lpush targets for alert storage
_ALLOWED_LPUSH_KEYS = {"observer:alerts"}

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
    return ast.parse(OBSERVER_WORKER_PATH.read_text(encoding="utf-8"))


def _blackboard_tree() -> ast.Module:
    return ast.parse(BLACKBOARD_PATH.read_text(encoding="utf-8"))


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
        # Allow metrics: keys
        if literal_key.startswith("metrics:"):
            return True
        # Allow worker: keys for DEAD status marking (runtime_status field)
        if literal_key.startswith("worker:"):
            # Check if the field being set is runtime_status
            if len(node.args) >= 2:
                field_arg = node.args[1]
                field_literal = _literal_string(field_arg)
                if field_literal == "runtime_status":
                    return True
            return False
        return not any(literal_key.startswith(prefix) for prefix in _FORBIDDEN_HSET_KEY_PREFIXES)

    if isinstance(key_arg, ast.Call):
        return _call_name(key_arg) in _ALLOWED_HSET_KEY_BUILDERS

    # Allow variable references (e.g., `key` variable that holds worker key)
    # when setting runtime_status field for DEAD status marking
    if isinstance(key_arg, ast.Name):
        if len(node.args) >= 2:
            field_arg = node.args[1]
            field_literal = _literal_string(field_arg)
            if field_literal == "runtime_status":
                return True

    return False


def _is_allowed_lpush(node: ast.Call) -> bool:
    """Check if lpush is used on an allowed key (e.g. observer:alerts)."""
    if node.args:
        key_arg = node.args[0]
        literal_key = _literal_string(key_arg)
        if literal_key is not None:
            return literal_key in _ALLOWED_LPUSH_KEYS
        # Check for variable reference to allowed key constant
        if isinstance(key_arg, ast.Name):
            # Allow _ALERTS_KEY constant
            return key_arg.id == "_ALERTS_KEY"
    return False


def _is_allowed_observer_delete(node: ast.Call) -> bool:
    """Check if delete is used on an observer-owned key (e.g. observer:deferral:*)."""
    if node.args:
        key_arg = node.args[0]
        literal_key = _literal_string(key_arg)
        if literal_key is not None and literal_key.startswith("observer:"):
            return True
        if isinstance(key_arg, ast.Name) and "deferral" in key_arg.id:
            return True
        # Terminal cleanup builds the same observer-owned deferral key inline.
        if isinstance(key_arg, ast.JoinedStr) and key_arg.values:
            first = key_arg.values[0]
            if (isinstance(first, ast.FormattedValue)
                    and isinstance(first.value, ast.Name)
                    and first.value.id == "_DEFERRAL_KEY_PREFIX"):
                return True
    return False


def test_observer_only_uses_approved_write_channels() -> None:
    writes: list[tuple[int, str, str | None]] = []
    forbidden_blackboard_mutators = _forbidden_blackboard_mutators()

    for node in ast.walk(_observer_tree()):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        receiver = _call_receiver(node)
        # Special case: lpush on observer:alerts is allowed
        if name == "lpush" and receiver == "self._redis":
            if _is_allowed_lpush(node):
                continue
        # Special case: delete on observer:deferral keys is allowed
        if name == "delete" and receiver == "self._redis":
            if _is_allowed_observer_delete(node):
                continue
        # Special case: set_job_status via blackboard is allowed for
        # stuck-job auto-fail (CAS transition, not raw Redis write)
        if name == "set_job_status" and receiver == "self._blackboard":
            continue
        if name in _FORBIDDEN_REDIS_MUTATIONS or name in forbidden_blackboard_mutators:
            writes.append((node.lineno, name, receiver))
        if receiver == "self._redis" and name == "hset":
            if not _is_allowed_observer_hset(node):
                writes.append((node.lineno, name, receiver))
            continue
        if receiver in {"self._redis", "self._event_emitter"} and name is not None:
            if (receiver, name) not in _ALLOWED_OBSERVER_WRITES and name not in {"scan", "hget", "llen", "exists", "consume", "ltrim", "sismember"}:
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
