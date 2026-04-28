from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
WORKERS_DIR = REPO_ROOT / "workers"

_WORKER_PATHS = tuple(
    sorted(
        path
        for path in WORKERS_DIR.glob("*_worker.py")
        if path.name != "watcher_worker.py"
    )
)

_FORBIDDEN_SUPERVISORY_IMPORT_PREFIXES = (
    "sever.recovery",
    "sever.observer",
    "sever.control.reconciler",
    "sever.control.runtime",
)
_FORBIDDEN_API_QUERY_IMPORT_PREFIXES = (
    "sever.api.routes",
    "sever.api.services",
)
_FORBIDDEN_SUPERVISORY_IMPORT_NAMES = {
    "RecoveryWorker",
    "WorkerControlReconciler",
    "WorkerRuntimeManager",
}
_FORBIDDEN_SUPERVISORY_CALLS = {
    "execute_recovery",
    "reconcile_all",
    "reconcile_from_control_state",
    "reconcile_once",
    "recover",
    "run_recovery_once",
    "write_control_state",
}

_WORKER_RESPONSIBILITY_MATRIX: dict[str, dict[str, str]] = {
    "audio_chunk_worker.py": {
        "business_logic": "stage lifecycle, audio-chunk preconditions, job/chunk state handoff",
        "storage_query_glue": "job reader helper plus BlackboardClient job/chunk writes",
        "adapter_bridge": "AudioChunkAdapter owns extraction/chunking mechanics",
        "config_resolution": "none in worker",
        "supervisory_recovery": "forbidden",
    },
    "download_worker.py": {
        "business_logic": "stage lifecycle, URL/output/cookie preconditions, download result persistence",
        "storage_query_glue": "job reader helper plus BlackboardClient job writes",
        "adapter_bridge": "DownloadAdapter owns concrete download tools and media probing",
        "config_resolution": "adapter/static helpers own tool and cookie lookup",
        "supervisory_recovery": "forbidden",
    },
    "job_init_worker.py": {
        "business_logic": "execution-job gate, root-status transition, metadata handoff",
        "storage_query_glue": "job reader helper plus BlackboardClient job status/stage writes",
        "adapter_bridge": "none",
        "config_resolution": "none in worker",
        "supervisory_recovery": "forbidden",
    },
    "merge_worker.py": {
        "business_logic": "readiness/idempotency checks, chunk/final merge coordination, publish handoff",
        "storage_query_glue": "job/chunk/segment reader helpers plus BlackboardClient chunk/job writes",
        "adapter_bridge": "MergeAdapter owns ffmpeg concat and final path normalization",
        "config_resolution": "none in worker",
        "supervisory_recovery": "forbidden",
    },
    "metadata_worker.py": {
        "business_logic": "URL precondition, metadata result persistence, download handoff",
        "storage_query_glue": "job reader helper plus BlackboardClient job writes",
        "adapter_bridge": "MetadataAdapter owns metadata/title/thumbnail mechanics",
        "config_resolution": "adapter owns profile/tier config lookup",
        "supervisory_recovery": "forbidden",
    },
    "publish_worker.py": {
        "business_logic": "final-video preconditions, manifest publication, terminal job persistence",
        "storage_query_glue": "job reader helper plus BlackboardClient job writes",
        "adapter_bridge": "publish_bridge owns legacy manifest/drop-folder bridge",
        "config_resolution": "publish bridge owns publish target lookup",
        "supervisory_recovery": "forbidden",
    },
    "qc_worker.py": {
        "business_logic": "audio-file preconditions, QC result persistence, segment-render handoff",
        "storage_query_glue": "segment reader helper plus BlackboardClient segment writes",
        "adapter_bridge": "QCAdapter owns audio quality and trim mechanics",
        "config_resolution": "none in worker",
        "supervisory_recovery": "forbidden",
    },
    "segment_render_worker.py": {
        "business_logic": "media preconditions, render result persistence, merge handoff",
        "storage_query_glue": "segment/job reader helpers plus BlackboardClient segment writes",
        "adapter_bridge": "SegmentRenderAdapter owns render mechanics",
        "config_resolution": "render profile config loaded through adapter boundary",
        "supervisory_recovery": "forbidden",
    },
    "stt_worker.py": {
        "business_logic": "audio precondition, STT result persistence, video_clip/translate fork",
        "storage_query_glue": "chunk/job reader helpers plus BlackboardClient chunk writes",
        "adapter_bridge": "STTAdapter owns transcription mechanics",
        "config_resolution": "STT adapter/transcriber owns device/model lookup",
        "supervisory_recovery": "forbidden",
    },
    "translate_worker.py": {
        "business_logic": "batch cadence, translation validation, segment persistence, TTS fan-out",
        "storage_query_glue": "chunk/job reader helpers plus BlackboardClient segment/chunk writes",
        "adapter_bridge": "TranslateAdapter owns translator construction and legacy batch models",
        "config_resolution": "TranslateAdapter owns tier config lookup",
        "supervisory_recovery": "forbidden",
    },
    "tts_worker.py": {
        "business_logic": "translated-text/output preconditions, audio path persistence, QC handoff",
        "storage_query_glue": "segment/job reader helpers plus BlackboardClient segment writes",
        "adapter_bridge": "TTSAdapter owns engine dispatch bridge",
        "config_resolution": "voice/profile fields are loaded as job/segment input only",
        "supervisory_recovery": "forbidden",
    },
    "video_clip_worker.py": {
        "business_logic": "segment/video preconditions, clip persistence, segment readiness accounting",
        "storage_query_glue": "chunk/job reader helpers plus BlackboardClient segment/chunk writes",
        "adapter_bridge": "VideoClipAdapter owns clipping mechanics",
        "config_resolution": "none in worker",
        "supervisory_recovery": "forbidden",
    },
    "watcher_worker.py": {
        "business_logic": "watcher queue/periodic command handling and job creation trigger",
        "storage_query_glue": "BlackboardClient job creation/enqueue for CREATE_JOB",
        "adapter_bridge": "LegacyWatcherAdapter remains explicit compatibility bridge",
        "config_resolution": "legacy watcher backend owns source config",
        "supervisory_recovery": "not a StageWorker; no recovery/control ownership",
    },
}

_RESPONSIBILITY_COLUMNS = frozenset({
    "business_logic",
    "storage_query_glue",
    "adapter_bridge",
    "config_resolution",
    "supervisory_recovery",
})


class _ParentAnnotator(ast.NodeVisitor):
    def generic_visit(self, node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            child.parent = node  # type: ignore[attr-defined]
        super().generic_visit(node)


def _parse(path: Path) -> ast.Module:
    tree = ast.parse(path.read_text())
    _ParentAnnotator().visit(tree)
    return tree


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


def _ancestor_function_name(node: ast.AST) -> str | None:
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = getattr(current, "parent", None)
    return None


def _imported_or_called_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if name is not None:
                names.add(name)
    return names


def test_worker_responsibility_matrix_covers_current_worker_files() -> None:
    current_worker_files = {path.name for path in WORKERS_DIR.glob("*_worker.py")}

    assert set(_WORKER_RESPONSIBILITY_MATRIX) == current_worker_files
    assert all(
        set(responsibilities) == _RESPONSIBILITY_COLUMNS
        for responsibilities in _WORKER_RESPONSIBILITY_MATRIX.values()
    )


def test_business_workers_do_not_import_supervisory_or_control_plane_owners() -> None:
    imports: list[tuple[str, int, str]] = []

    for path in _WORKER_PATHS:
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _module_matches_prefix(alias.name, _FORBIDDEN_SUPERVISORY_IMPORT_PREFIXES):
                        imports.append((path.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                module = _normalized_import_module(path, node)
                if _module_matches_prefix(module, _FORBIDDEN_SUPERVISORY_IMPORT_PREFIXES):
                    imports.append((path.name, node.lineno, module))
                for alias in node.names:
                    if alias.name in _FORBIDDEN_SUPERVISORY_IMPORT_NAMES:
                        imports.append((path.name, node.lineno, f"{module}.{alias.name}"))

    assert imports == []


def test_business_workers_do_not_call_supervisory_or_control_actions() -> None:
    calls: list[tuple[str, int, str, str | None]] = []

    for path in _WORKER_PATHS:
        for node in ast.walk(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name in _FORBIDDEN_SUPERVISORY_CALLS:
                calls.append((path.name, node.lineno, name, _call_receiver(node)))

    assert calls == []


def test_workers_do_not_import_api_route_or_query_service_layers() -> None:
    imports: list[tuple[str, int, str]] = []

    for path in (*_WORKER_PATHS, WORKERS_DIR / "watcher_worker.py"):
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if _module_matches_prefix(alias.name, _FORBIDDEN_API_QUERY_IMPORT_PREFIXES):
                        imports.append((path.name, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                module = _normalized_import_module(path, node)
                if _module_matches_prefix(module, _FORBIDDEN_API_QUERY_IMPORT_PREFIXES):
                    imports.append((path.name, node.lineno, module))

    assert imports == []


def test_video_clip_worker_reader_helpers_do_not_keep_local_redis_aliases() -> None:
    tree = _parse(WORKERS_DIR / "video_clip_worker.py")
    local_aliases: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name not in {"_read_chunk_fields", "_read_job_fields"}:
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Assign):
                continue
            if any(isinstance(target, ast.Name) and target.id == "redis" for target in child.targets):
                local_aliases.append((child.lineno, node.name))

    assert local_aliases == []


def test_watcher_worker_creates_pipeline_jobs_through_blackboard_owner() -> None:
    tree = _parse(WORKERS_DIR / "watcher_worker.py")
    forbidden_calls: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _ancestor_function_name(node) != "_drip_feed_source":
            continue
        name = _call_name(node)
        receiver = _call_receiver(node)
        if receiver == "self._redis" and name == "rpush":
            forbidden_calls.append((node.lineno, name))
        elif receiver == "self._redis" and name == "hset" and node.args:
            first_arg = node.args[0]
            if isinstance(first_arg, ast.JoinedStr):
                forbidden_calls.append((node.lineno, name))

    assert forbidden_calls == []
    assert {"BlackboardClient", "create_job_record", "enqueue_stage_item"} <= set(_imported_or_called_names(tree))



def test_stt_worker_reader_helpers_do_not_keep_local_redis_aliases() -> None:
    tree = _parse(WORKERS_DIR / "stt_worker.py")
    local_aliases: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name not in {"_read_chunk_fields", "_read_job_fields"}:
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Assign):
                continue
            if any(isinstance(target, ast.Name) and target.id == "redis" for target in child.targets):
                local_aliases.append((child.lineno, node.name))

    assert local_aliases == []


def test_segment_render_worker_reader_helpers_do_not_keep_local_redis_aliases() -> None:
    tree = _parse(WORKERS_DIR / "segment_render_worker.py")
    local_aliases: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name not in {"_read_segment_fields", "_read_job_fields"}:
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Assign):
                continue
            if any(isinstance(target, ast.Name) and target.id == "redis" for target in child.targets):
                local_aliases.append((child.lineno, node.name))

    assert local_aliases == []


def test_translate_worker_reader_helpers_do_not_keep_local_redis_aliases() -> None:
    tree = _parse(WORKERS_DIR / "translate_worker.py")
    local_aliases: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name not in {"_read_chunk_fields", "_read_job_fields"}:
            continue
        for child in ast.walk(node):
            if not isinstance(child, ast.Assign):
                continue
            if any(isinstance(target, ast.Name) and target.id == "redis" for target in child.targets):
                local_aliases.append((child.lineno, node.name))

    assert local_aliases == []


def test_worker_hash_decoders_have_explicit_reader_coverage() -> None:
    readers_without_decode_guard: list[tuple[str, int, str]] = []

    for path in _WORKER_PATHS:
        tree = _parse(path)
        class_nodes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
        for class_node in class_nodes:
            methods = {
                node.name: node
                for node in class_node.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            decode_method = methods.get("_decode_hash")
            if decode_method is None:
                continue
            for method_name, method_node in methods.items():
                if not method_name.startswith("_read_") or not method_name.endswith("_fields"):
                    continue
                calls_decode = any(
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "_decode_hash"
                    for call in ast.walk(method_node)
                )
                if not calls_decode:
                    readers_without_decode_guard.append(
                        (path.name, method_node.lineno, method_name)
                    )

    assert readers_without_decode_guard == []
