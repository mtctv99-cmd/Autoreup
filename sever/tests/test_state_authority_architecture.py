from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
BLACKBOARD_PATH = REPO_ROOT / "core" / "blackboard.py"
HEARTBEAT_PATH = REPO_ROOT / "core" / "heartbeat.py"
METRICS_PATH = REPO_ROOT / "core" / "metrics.py"
QUEUE_CONSUMER_PATH = REPO_ROOT / "core" / "queue_consumer.py"
CONTROL_RECONCILER_PATH = REPO_ROOT / "control" / "reconciler.py"
OBSERVER_WORKER_PATH = REPO_ROOT / "observer" / "observer_worker.py"
RECOVERY_WORKER_PATH = REPO_ROOT / "recovery" / "recovery_worker.py"

_ALLOWED_DIRECT_REDIS_MUTATIONS = {
    (BLACKBOARD_PATH, "create_inflight", "BlackboardClient", "set"),
    (BLACKBOARD_PATH, "delete_inflight", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "set_job_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_job_status", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_chunk_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_segment_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "append_audit_record", "BlackboardClient", "rpush"),
    (BLACKBOARD_PATH, "enqueue_stage_item", "BlackboardClient", "rpush"),
    (REPO_ROOT / "core" / "event_emitter.py", "emit", "EventEmitter", "xadd"),
    (HEARTBEAT_PATH, "_renew_once", "HeartbeatService", "hset"),
    (METRICS_PATH, "record_queue_depth", "MetricsAdapter", "hset"),
    (QUEUE_CONSUMER_PATH, "enqueue", "QueueConsumerBase", "rpush"),
    (QUEUE_CONSUMER_PATH, "nack", "QueueConsumerBase", "lpush"),
    (CONTROL_RECONCILER_PATH, "write_worker_control_fields", None, "hset"),
    (OBSERVER_WORKER_PATH, "observe_queue_depth", "PipelineObserverWorker", "hset"),
    (RECOVERY_WORKER_PATH, "execute_recovery", "RecoveryWorker", "set"),
    (REPO_ROOT / "startup" / "sanitize.py", "_scan_and_delete", None, "delete"),
}
_MUTATION_METHODS = {
    "delete",
    "hdel",
    "hmset",
    "hset",
    "lpush",
    "rpush",
    "set",
    "xadd",
}
_SEARCH_DIRS = (
    REPO_ROOT / "api",
    REPO_ROOT / "config",
    REPO_ROOT / "control",
    REPO_ROOT / "core",
    REPO_ROOT / "observer",
    REPO_ROOT / "recovery",
    REPO_ROOT / "runtime.py",
    REPO_ROOT / "services",
    REPO_ROOT / "startup",
    REPO_ROOT / "workers",
)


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


def _ancestor_class_name(node: ast.AST) -> str | None:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, ast.ClassDef):
            return current.name
        current = getattr(current, "parent", None)
    return None


def _ancestor_function_name(node: ast.AST) -> str | None:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = getattr(current, "parent", None)
    return None


def test_direct_redis_mutation_sites_are_explicit_authority_owners() -> None:
    violations: list[tuple[str, int, str, str | None, str | None]] = []

    for path in _python_paths():
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name not in _MUTATION_METHODS:
                continue
            receiver = _call_receiver(node)
            if receiver not in {"redis", "self._redis"}:
                continue
            owner = _ancestor_class_name(node)
            function_name = _ancestor_function_name(node)
            if (path, function_name, owner, name) not in _ALLOWED_DIRECT_REDIS_MUTATIONS:
                violations.append((str(path.relative_to(REPO_ROOT)), node.lineno, name, receiver, owner))

    assert violations == []
