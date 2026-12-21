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
RECOVERY_EXECUTOR_PATH = REPO_ROOT / "recovery" / "recovery_executor.py"
FFMPEG_PATH = REPO_ROOT / "core" / "ffmpeg.py"
SERIES_DOCTOR_PATH = REPO_ROOT / "recovery" / "series_doctor.py"
WATCHER_STATE_PATH = REPO_ROOT / "core" / "watcher_state.py"
TTS_SERVICE_PATH = REPO_ROOT / "services" / "tts_service.py"
TTS_WORKER_PATH = REPO_ROOT / "workers" / "tts_worker.py"

_ALLOWED_DIRECT_REDIS_MUTATIONS = {
    # Blackboard remains the workflow write authority: this helper uses guarded
    # Lua during revision-bound work, and HSET for ordinary unbound writes.
    (BLACKBOARD_PATH, "_revision_write", "BlackboardClient", "hset"),
    # Watcher owns its per-video activation lease (SET NX + TTL), preventing
    # simultaneous queue activation; pipeline mutations still use Blackboard.
    (REPO_ROOT / "services" / "watcher.py", "create_reup_job", "WatcherService", "set"),
    # Thumbnail owns the global AI request slot lease, separate from job state
    # and its per-job generation lock; release checks the exact owner token.
    (REPO_ROOT / "workers" / "thumbnail_worker.py", "_acquire_image_gen_slot", None, "set"),
    # Observer terminal cleanup only clears its own alert deferral counter.
    (OBSERVER_WORKER_PATH, "cleanup_failed_jobs", "PipelineObserverWorker", "delete"),
    # Thumbnail owns its renewable generation lock, claim lease and cover metadata.
    (REPO_ROOT / "workers" / "thumbnail_worker.py", "generate_ai_thumbnail_for_job", None, "set"),
    (REPO_ROOT / "workers" / "thumbnail_worker.py", "generate_ai_thumbnail_for_job", None, "hset"),
    (REPO_ROOT / "workers" / "thumbnail_worker.py", "run", "ThumbnailWorker", "set"),
    (REPO_ROOT / "workers" / "thumbnail_worker.py", "run", "ThumbnailWorker", "delete"),
    # Broker owns browser-profile leases; reconciler owns its TTL-scoped throttle.
    (REPO_ROOT / "services" / "browser_broker.py", "acquire", None, "set"),
    (REPO_ROOT / "services" / "browser_broker.py", "reconcile", None, "delete"),
    (REPO_ROOT / "recovery" / "tts_gap_reconciler.py", "reconcile_active_jobs", None, "set"),
    # NVENC OOM cooldown flag: a host-level throttle, not pipeline job state.
    (FFMPEG_PATH, "_set_nvenc_oom_cooldown", "FFmpegRunner", "set"),
    (BLACKBOARD_PATH, "create_inflight", "BlackboardClient", "set"),
    (BLACKBOARD_PATH, "delete_inflight", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "reset_series_doctor_retry_budget", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "delete_job_cascade", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "clear_job_fields", "BlackboardClient", "hdel"),
    (BLACKBOARD_PATH, "clear_chunk_fields", "BlackboardClient", "hdel"),
    (BLACKBOARD_PATH, "clear_segment_fields", "BlackboardClient", "hdel"),
    (BLACKBOARD_PATH, "clear_no_transcript_fields", "BlackboardClient", "hdel"),
    (BLACKBOARD_PATH, "clear_gap_fields", "BlackboardClient", "hdel"),
    (BLACKBOARD_PATH, "delete_key", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "reactivate_job_for_retry", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_job_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "heal_corrupt_job_status", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_job_status", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_stage_state", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "reset_stage_state_for_recovery", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_chunk_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_segment_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "set_no_transcript_fields", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "append_audit_record", "BlackboardClient", "rpush"),
    (BLACKBOARD_PATH, "enqueue_stage_item", "BlackboardClient", "rpush"),
    (BLACKBOARD_PATH, "hgetall", "BlackboardClient", "hgetall"),
    (BLACKBOARD_PATH, "hset", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "scan", "BlackboardClient", "scan"),
    (BLACKBOARD_PATH, "delete", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "exists", "BlackboardClient", "exists"),
    (BLACKBOARD_PATH, "expire", "BlackboardClient", "expire"),
    (BLACKBOARD_PATH, "llen", "BlackboardClient", "llen"),
    (BLACKBOARD_PATH, "lpush", "BlackboardClient", "lpush"),
    (BLACKBOARD_PATH, "lrem", "BlackboardClient", "lrem"),
    (BLACKBOARD_PATH, "ltrim", "BlackboardClient", "ltrim"),
    (BLACKBOARD_PATH, "sadd", "BlackboardClient", "sadd"),
    (BLACKBOARD_PATH, "smembers", "BlackboardClient", "smembers"),
    (BLACKBOARD_PATH, "srem", "BlackboardClient", "srem"),
    (BLACKBOARD_PATH, "sismember", "BlackboardClient", "sismember"),
    (BLACKBOARD_PATH, "redis_type", "BlackboardClient", "type"),
    (WATCHER_STATE_PATH, "update_scan_metadata", "WatcherStateClient", "hset"),
    (WATCHER_STATE_PATH, "update_source_scan_time", "WatcherStateClient", "hset"),
    (WATCHER_STATE_PATH, "update_source_metadata", "WatcherStateClient", "hset"),
    (WATCHER_STATE_PATH, "register_source", "WatcherStateClient", "hset"),
    (WATCHER_STATE_PATH, "delete_source", "WatcherStateClient", "delete"),
    (WATCHER_STATE_PATH, "push_to_source_queue", "WatcherStateClient", "rpush"),
    (WATCHER_STATE_PATH, "rewrite_source_queue", "WatcherStateClient", "delete"),
    (WATCHER_STATE_PATH, "rewrite_source_queue", "WatcherStateClient", "rpush"),
    (WATCHER_STATE_PATH, "mark_as_seen", "WatcherStateClient", "set"),
    (WATCHER_STATE_PATH, "push_queue_items", "WatcherStateClient", "rpush"),
    (WATCHER_STATE_PATH, "rewrite_queue", "WatcherStateClient", "delete"),
    (WATCHER_STATE_PATH, "rewrite_queue", "WatcherStateClient", "rpush"),
    (WATCHER_STATE_PATH, "send_command", "WatcherStateClient", "rpush"),
    # Local TikTok TTS engine removed — no TikTokSessionPool mutation entries.
    (REPO_ROOT / "core" / "event_emitter.py", "emit", "EventEmitter", "xadd"),
    (HEARTBEAT_PATH, "_renew_once", "HeartbeatService", "hset"),
    (METRICS_PATH, "record_queue_depth", "MetricsAdapter", "hset"),
    (QUEUE_CONSUMER_PATH, "enqueue", "QueueConsumerBase", "rpush"),
    (QUEUE_CONSUMER_PATH, "nack", "QueueConsumerBase", "lpush"),
    (QUEUE_CONSUMER_PATH, "dequeue", "QueueConsumerBase", "rpush"),
    (QUEUE_CONSUMER_PATH, "dequeue", "QueueConsumerBase", "lpush"),
    (CONTROL_RECONCILER_PATH, "write_worker_control_fields", None, "hset"),
    (OBSERVER_WORKER_PATH, "observe_queue_depth", "PipelineObserverWorker", "hset"),
    (OBSERVER_WORKER_PATH, "observe_worker_heartbeats", "PipelineObserverWorker", "hset"),
    (OBSERVER_WORKER_PATH, "observe_stuck_jobs", "PipelineObserverWorker", "delete"),
    (OBSERVER_WORKER_PATH, "store_alert", "PipelineObserverWorker", "lpush"),
    (RECOVERY_WORKER_PATH, "execute_recovery", "RecoveryWorker", "set"),
    (RECOVERY_WORKER_PATH, "execute_recovery", "RecoveryWorker", "delete"),
    # RecoveryWorker owns its transient scan cursor and pending-slice checkpoint keys.
    (RECOVERY_WORKER_PATH, "_execute_candidate_batch", "RecoveryWorker", "set"),
    (RECOVERY_WORKER_PATH, "_execute_candidate_batch", "RecoveryWorker", "hdel"),
    (RECOVERY_WORKER_PATH, "scan_blackboard", "RecoveryWorker", "set"),
    (RECOVERY_WORKER_PATH, "scan_blackboard", "RecoveryWorker", "hset"),
    (RECOVERY_WORKER_PATH, "scan_blackboard", "RecoveryWorker", "hdel"),
    (REPO_ROOT / "startup" / "sanitize.py", "_scan_and_delete", None, "delete"),
    (REPO_ROOT / "startup" / "resume.py", "startup_resume", None, "set"),
    (REPO_ROOT / "startup" / "resume.py", "startup_resume", None, "delete"),
    (REPO_ROOT / "api" / "routes" / "crud.py", "enqueue_browser_controller_command", None, "rpush"),
    (REPO_ROOT / "api" / "routes" / "crud.py", "delete_browser_profile", None, "delete"),
    (REPO_ROOT / "api" / "routes" / "crud.py", "delete_browser_profile", None, "srem"),
    (BLACKBOARD_PATH, "acquire_lock", "BlackboardClient", "set"),
    (BLACKBOARD_PATH, "renew_lock", "BlackboardClient", "set"),
    (BLACKBOARD_PATH, "release_lock", "BlackboardClient", "delete"),
    (BLACKBOARD_PATH, "set_series_title", "BlackboardClient", "hset"),
    (BLACKBOARD_PATH, "sync_playlist_source_title", "BlackboardClient", "exists"),
    (BLACKBOARD_PATH, "sync_playlist_source_title", "BlackboardClient", "hset"),
    (REPO_ROOT / "workers" / "watcher_worker.py", "_scan_source", "WatcherWorker", "set"),
    (REPO_ROOT / "workers" / "watcher_worker.py", "_scan_source", "WatcherWorker", "exists"),
    (REPO_ROOT / "workers" / "watcher_worker.py", "_tracked_source_identities", "WatcherWorker", "set"),
    (REPO_ROOT / "workers" / "watcher_worker.py", "_tracked_source_identities", "WatcherWorker", "exists"),
    (REPO_ROOT / "api" / "services" / "jobs.py", "create_job_payload", None, "set"),
    (REPO_ROOT / "api" / "services" / "jobs.py", "prune_orphan_job_payload", None, "delete"),
    (REPO_ROOT / "services" / "translation_service.py", "_start_tier_cooldown", "TranslationService", "set"),
    (RECOVERY_EXECUTOR_PATH, "_execute_recovery", None, "set"),
    (RECOVERY_EXECUTOR_PATH, "_execute_recovery", None, "delete"),
    (RECOVERY_EXECUTOR_PATH, "_execute_recovery", None, "lpush"),
    (RECOVERY_EXECUTOR_PATH, "_execute_recovery", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_execute_recovery", None, "rpush"),
    (RECOVERY_EXECUTOR_PATH, "_mark_candidate_terminal_failure", None, "delete"),
    (RECOVERY_EXECUTOR_PATH, "_mark_candidate_terminal_failure", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_cleanup_chunk_rollback", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_cleanup_segment_rollback", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_cleanup_job_rollback", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_handle_profile_swap", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_handle_profile_swap", None, "hdel"),
    (RECOVERY_EXECUTOR_PATH, "_increment_candidate_retry_count", None, "hincrby"),
    (RECOVERY_EXECUTOR_PATH, "_clear_candidate_fields", None, "hdel"),
    (RECOVERY_EXECUTOR_PATH, "_set_candidate_fields", None, "hset"),
    (RECOVERY_EXECUTOR_PATH, "_emit_audit_record", None, "rpush"),
    (SERIES_DOCTOR_PATH, "heal_series_blocker", None, "set"),
    (SERIES_DOCTOR_PATH, "heal_series_blocker", None, "delete"),
    (SERIES_DOCTOR_PATH, "heal_series_blocker", None, "hset"),
    # Ephemeral NVENC encoder-slot lock (SET NX + TTL, same class as the
    # recovery/sanitize/resume locks above). FFmpegRunner owns it because it
    # is constructed without a BlackboardClient in every worker; the lock
    # holds no workflow state, only caps concurrent hardware sessions.
    (REPO_ROOT / "core" / "ffmpeg.py", "_acquire_nvenc_slot", "FFmpegRunner", "set"),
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
    tree = ast.parse(path.read_text(encoding="utf-8"))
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
