#!/usr/bin/env python3
"""Generate batch-0 graph output from extract results."""
import json, math

with open("/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/tmp/ua-file-analyzer-input-0.json") as f:
    inp = json.load(f)

with open("/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/tmp/ua-file-extract-results-0.json") as f:
    ext = json.load(f)

batch_files = {f["path"]: f for f in inp["batchFiles"]}
import_data = inp["batchImportData"]
results = {r["path"]: r for r in ext["results"]}

nodes_by_id = {}
edges = []
import_edges = []  # track separately for counting

def add_node(nid, ntype, name, filepath, summary, tags, complexity, langnotes=None, linerange=None):
    if nid in nodes_by_id:
        return
    obj = {
        "id": nid,
        "type": ntype,
        "name": name,
        "summary": summary,
        "tags": tags,
        "complexity": complexity,
    }
    if linerange:
        obj["lineRange"] = linerange
    if filepath:
        obj["filePath"] = filepath
    if langnotes:
        obj["languageNotes"] = langnotes
    nodes_by_id[nid] = obj

def add_edge(src, tgt, etype, weight):
    if src == tgt:
        return
    edges.append({
        "source": src,
        "target": tgt,
        "type": etype,
        "direction": "forward",
        "weight": weight
    })

# =========== FILE SUMMARIES ===========
summaries = {
    "sever/adapters_stt.py": "Bộ chuyển đổi STT: wrapper cho faster_whisper, whisper_timestamped với xử lý segment nâng cao (merge, split, trim).",
    "sever/browser_controller/worker.py": "Worker điều khiển trình duyệt Playwright, quản lý profile browser và session TikTok qua Redis.",
    "sever/control/factory.py": "Nhà máy xây dựng worker runtime: gắn kết heartbeat, inflight, metrics, event emitter và worker class.",
    "sever/core/blackboard.py": "Client Redis blackboard - nguồn sự thật duy nhất cho trạng thái job, chunk, segment, stage.",
    "sever/core/contracts.py": "Hợp đồng pipeline: scope queue item, schema validation, builder cho job creation fields.",
    "sever/core/enums.py": "Enum định nghĩa JobStatus, StageState, WorkerRuntimeStatus cho state machine pipeline.",
    "sever/core/event_emitter.py": "Redis stream-based event emitter cho pipeline events qua consumer groups.",
    "sever/core/events.py": "Dataclass PipelineEvent và AuditTrailRecord cho event system pipeline.",
    "sever/core/heartbeat.py": "Dịch vụ heartbeat worker: renew context, busy/idle/stopping states qua Redis.",
    "sever/core/inflight.py": "Quản lý inflight claim: claim, renew, release, kiểm tra tính hợp lệ qua blackboard.",
    "sever/core/keys.py": "Quy ước key Redis: job, chunk, segment, inflight, queue, metrics, playlist keys.",
    "sever/core/lua_scripts.py": "Script Lua cho Redis atomic operations (CAS, dedup enqueue).",
    "sever/core/metrics.py": "Ghi nhận metrics Redis: duration, success/error count, latency percentiles.",
    "sever/core/queue_consumer.py": "Base consumer cho Redis queue: dequeue BLPOP, enqueue, ack, nack với dedup.",
    "sever/core/stage_readiness.py": "Kiểm tra readiness cho từng stage pipeline: artifact, segment, chunk dependencies.",
    "sever/core/stage_worker_base.py": "Base class cho mọi worker pipeline: lifecycle, inflight, error handling, event emission.",
    "sever/core/transitions.py": "Máy trạng thái: validate stage và job transitions với InvalidTransitionError.",
    "sever/core/worker_runtime.py": "Base runtime worker: start/stop, signal handlers, graceful shutdown lifecycle.",
    "sever/observer/observer_worker.py": "Worker quan sát pipeline: heartbeat timeout, queue depth, stuck jobs, event stream.",
    "sever/recovery/__init__.py": "Package init rỗng cho module recovery.",
    "sever/recovery/audit.py": "Ghi audit trail cho quyết định recovery qua BlackboardClient.",
    "sever/recovery/candidate_builder.py": "Xây dựng RecoveryCandidate từ Redis scan, kiểm tra artifact và queue state.",
    "sever/recovery/classifier.py": "Phân loại trạng thái job/stage, quyết định action recovery: retry, rollback, defer.",
    "sever/recovery/models.py": "Data model: QueueState, RuntimeState, RecoveryCandidate, RecoveryAction.",
    "sever/recovery/recovery_executor.py": "Engine thực thi recovery: rollback, retry, cleanup artifacts, profile swap.",
    "sever/recovery/recovery_worker.py": "Worker recovery orchestration: scan blackboard, build candidates, classify, execute.",
    "sever/recovery/snapshot.py": "Snapshot trạng thái job cho classifier: fields, stage state, readiness, artifacts.",
    "sever/services/audio_chunk_service.py": "Dịch vụ chunk audio: chia audio thành segment dựa trên silence detection.",
    "sever/services/stt_service.py": "Dịch vụ STT: speech-to-text pipeline, whisper integration, language detection.",
    "sever/startup/__init__.py": "Package init rỗng cho module startup.",
    "sever/startup/resume.py": "Logic resume startup: tiếp tục stage bị gián đoạn từ Redis state.",
    "sever/startup/sanitize.py": "Dọn dẹp ephemeral keys Redis khi khởi động: inflight, heartbeat cũ.",
    "sever/telemetry/delivery_worker.py": "Worker gửi telemetry: thu thập và chuyển tiếp metrics qua telemetry client.",
}

tags_map = {
    "sever/adapters_stt.py": ["stt", "speech-to-text", "wrapper", "audio-processing"],
    "sever/browser_controller/worker.py": ["browser-automation", "playwright", "worker", "session-management"],
    "sever/control/factory.py": ["worker-factory", "dependency-injection", "runtime", "orchestration"],
    "sever/core/blackboard.py": ["redis", "state-management", "single-source-of-truth", "core"],
    "sever/core/contracts.py": ["contracts", "schema", "pipeline-definition", "core"],
    "sever/core/enums.py": ["enums", "state-machine", "type-definition", "core"],
    "sever/core/event_emitter.py": ["redis-streams", "events", "pubsub", "core"],
    "sever/core/events.py": ["events", "dataclass", "serialization", "core"],
    "sever/core/heartbeat.py": ["heartbeat", "worker-lifecycle", "redis", "core"],
    "sever/core/inflight.py": ["inflight", "concurrency", "claim-management", "core"],
    "sever/core/keys.py": ["redis-keys", "conventions", "utility", "core"],
    "sever/core/lua_scripts.py": ["lua", "redis", "atomic-operations", "core"],
    "sever/core/metrics.py": ["metrics", "monitoring", "redis", "core"],
    "sever/core/queue_consumer.py": ["queue", "redis", "consumer", "worker", "core"],
    "sever/core/stage_readiness.py": ["readiness", "pipeline", "artifact-check", "core"],
    "sever/core/stage_worker_base.py": ["worker-base", "pipeline", "lifecycle", "core"],
    "sever/core/transitions.py": ["state-machine", "transitions", "validation", "core"],
    "sever/core/worker_runtime.py": ["runtime", "worker", "lifecycle", "core"],
    "sever/observer/observer_worker.py": ["observer", "monitoring", "worker", "pipeline"],
    "sever/recovery/__init__.py": ["package-init", "empty"],
    "sever/recovery/audit.py": ["audit", "recovery", "logging"],
    "sever/recovery/candidate_builder.py": ["recovery", "candidate", "artifact-check"],
    "sever/recovery/classifier.py": ["classifier", "recovery", "decision"],
    "sever/recovery/models.py": ["data-model", "recovery", "type-definition"],
    "sever/recovery/recovery_executor.py": ["recovery", "executor", "rollback"],
    "sever/recovery/recovery_worker.py": ["recovery", "worker", "orchestrator"],
    "sever/recovery/snapshot.py": ["snapshot", "recovery", "state-capture"],
    "sever/services/audio_chunk_service.py": ["audio", "chunking", "service"],
    "sever/services/stt_service.py": ["stt", "speech-to-text", "pipeline", "service"],
    "sever/startup/__init__.py": ["package-init", "empty"],
    "sever/startup/resume.py": ["startup", "resume", "recovery"],
    "sever/startup/sanitize.py": ["startup", "sanitize", "ephemeral"],
    "sever/telemetry/delivery_worker.py": ["telemetry", "worker", "delivery"],
}

# =========== PROCESS FILES ===========
for fp in sorted(batch_files.keys()):
    bf = batch_files[fp]
    r = results.get(fp, {})
    nel = r.get("nonEmptyLines", bf["sizeLines"])
    if isinstance(nel, str):
        nel = int(nel) if nel.isdigit() else bf["sizeLines"]
    if bf["sizeLines"] == 0:
        complexity = "simple"
    elif nel < 50:
        complexity = "simple"
    elif nel < 200:
        complexity = "moderate"
    else:
        complexity = "complex"

    tags = tags_map.get(fp, ["code"])
    summary = summaries.get(fp, "Module Python trong backend.")

    # Handle empty __init__.py
    if fp in ("sever/recovery/__init__.py", "sever/startup/__init__.py"):
        add_node(f"file:{fp}", "file", fp.split("/")[-1], fp, summary, tags, "simple")
        continue

    # Create file node
    add_node(f"file:{fp}", "file", fp.split("/")[-1], fp, summary, tags, complexity)

    # Process functions (significant: exported or >=10 lines)
    funcs = r.get("functions", [])
    classes = r.get("classes", [])
    exports = r.get("exports", [])
    export_names = {e["name"] for e in exports}

    for f in funcs:
        name = f["name"]
        start = f.get("startLine", 0)
        end = f.get("endLine", 0)
        length = end - start + 1
        exported = name in export_names
        if exported or length >= 10:
            c = "simple" if length < 20 else "moderate" if length < 50 else "complex"
            f_summary = f"Hàm {name} trong {fp.split('/')[-1]}."
            f_tags = ["function"]
            if exported:
                f_tags.append("exported")
            # Custom summaries for important functions
            if name == "check_stage_readiness":
                f_summary = "Kiểm tra readiness cho stage pipeline: artifact, segment, chunk dependencies."
            elif name == "build_worker_runtime":
                f_summary = "Xây dựng worker runtime với đầy đủ dependencies: heartbeat, inflight, queue, metrics."
            elif name == "execute_decision":
                f_summary = "Thực thi quyết định recovery: rollback, retry, promote, mark terminal failure."
            elif name == "classify":
                f_summary = "Phân loại trạng thái job và quyết định action recovery."
            elif name == "build_candidate":
                f_summary = "Xây dựng RecoveryCandidate từ Redis key, kiểm tra job active/authoritative/terminal."
            elif name == "validate_stage_transition":
                f_summary = "Validate stage state transition dựa trên VALID_STAGE_TRANSITIONS map."
            elif name == "validate_job_transition":
                f_summary = "Validate job status transition dựa trên VALID_JOB_TRANSITIONS map."
            elif name == "write_audit_trail":
                f_summary = "Ghi audit trail record cho quyết định recovery qua blackboard."
            add_node(f"function:{fp}:{name}", "function", name, fp, f_summary, f_tags, c, linerange=[start, end])
            add_edge(f"file:{fp}", f"function:{fp}:{name}", "contains", 1.0)
            if exported:
                add_edge(f"file:{fp}", f"function:{fp}:{name}", "exports", 0.8)

    # Create class nodes for significant ones
    for c in classes:
        name = c["name"]
        start = c.get("startLine", 0)
        end = c.get("endLine", 0)
        methods = c.get("methods", [])
        length = end - start + 1
        exported = name in export_names

        if exported or len(methods) >= 2 or length >= 20:
            comp = "simple" if length < 30 else "moderate" if length < 100 else "complex"
            # Custom summaries for key classes
            class_summaries = {
                "BlackboardClient": "Client Redis chính - single source of truth cho mọi trạng thái job, chunk, segment pipeline.",
                "StageWorkerBase": "Base class cho mọi worker pipeline: lifecycle, inflight claim, error handling, event emission.",
                "STTAdapter": "Adapter STT với xử lý segment nâng cao: merge, split, trim, clean segments.",
                "STTTranscriber": "Wrapper transcriber cho faster_whisper/whisper_timestamped với model management.",
                "CandidateBuilder": "Xây dựng recovery candidates: quét Redis, kiểm tra artifact, xác định queue state.",
                "RecoverySnapshotBuilder": "Xây dựng snapshot trạng thái job cho classifier recovery.",
                "QueueConsumerBase": "Base consumer cho Redis queue: dequeue BLPOP, enqueue with dedup, ack, nack.",
                "HeartbeatService": "Dịch vụ heartbeat worker: renew context định kỳ, busy/idle/stopping states.",
                "InflightService": "Quản lý inflight claim: claim, renew, release với Redis.",
                "PipelineObserverWorker": "Worker quan sát pipeline: heartbeat timeout, queue depth, stuck jobs, event stream.",
                "EventEmitter": "Redis stream event emitter với consumer group support.",
                "MetricsAdapter": "Ghi nhận metrics pipeline: duration, success, error, latency percentiles.",
                "WorkerRuntimeBase": "Base runtime worker: start/stop, signal handlers, graceful shutdown.",
                "RecoveryWorker": "Worker recovery orchestration: scan blackboard, build/builder, classify, execute.",
                "BrowserControllerWorker": "Worker điều khiển browser: xử lý command open/reserve/release/close profile.",
                "BrowserProfileProcessManager": "Quản lý process browser: open/close profile, terminate process.",
                "ControlWorkerRuntime": "Wrapper runtime cho control worker: heartbeat + wrapped worker lifecycle.",
                "PipelineEvent": "Dataclass pipeline event: job_id, stage, status, actor, timestamps.",
                "AuditTrailRecord": "Dataclass audit trail: ghi lại quyết định recovery và lý do.",
                "ClassifierDecisionType": "Enum loại quyết định classifier: skip, retry, rollback, promote, defer.",
                "ClassifierInput": "Input dataclass cho classifier: đầy đủ trạng thái job/stage/queue.",
                "ClassifierDecision": "Output dataclass classifier: decision_type, stage, reason, rollback_target.",
                "RecoveryCandidate": "Candidate recovery dataclass: job_id, item_id, stage, queue/runtime state.",
                "RecoveryAction": "Action recovery dataclass: candidate, action_type, target_stage, reason.",
                "RecoverySnapshot": "Snapshot đầy đủ trạng thái job: fields, stage state, readiness, artifacts.",
                "ArtifactSignal": "Signal artifact: phát hiện file/stream trong recovery inspection.",
                "StageNotReadyError": "Exception khi stage chưa sẵn sàng với danh sách missing artifacts.",
                "ResumeTarget": "Target resume: stage, scope, reason, source_stage cho artifact resume.",
                "StageReadiness": "Kết quả readiness: ready flag, reason, missing artifact list.",
                "InvalidTransitionError": "Exception cho state transition không hợp lệ.",
                "QueueItemScope": "Enum scope queue item: job, chunk, segment level.",
                "QueueItemSchema": "Schema queue item: scope và required fields validation.",
            }
            c_summary = class_summaries.get(name, f"Lớp {name} trong {fp.split('/')[-1]}.")

            c_tags = ["class"]
            if exported:
                c_tags.append("exported")
            if name in ("BlackboardClient", "StageWorkerBase", "CandidateBuilder", "QueueConsumerBase"):
                c_tags.append("core")
            if "Worker" in name:
                c_tags.append("worker")

            add_node(f"class:{fp}:{name}", "class", name, fp, c_summary, c_tags, comp, linerange=[start, end])
            add_edge(f"file:{fp}", f"class:{fp}:{name}", "contains", 1.0)
            if exported:
                add_edge(f"file:{fp}", f"class:{fp}:{name}", "exports", 0.8)

# =========== IMPORT EDGES (1:1 with batchImportData) ===========
for fp in sorted(import_data.keys()):
    imports = import_data[fp]
    for target_path in imports:
        add_edge(f"file:{fp}", f"file:{target_path}", "imports", 0.7)

# =========== CROSS-FILE DEPENDS_ON EDGES ===========
# Key dependency relationships between files in this batch
deps = [
    # startup/resume -> sanitize
    ("file:sever/startup/resume.py", "file:sever/startup/sanitize.py", "depends_on", 0.6),
    # startup/resume -> core
    ("file:sever/startup/resume.py", "file:sever/core/contracts.py", "depends_on", 0.6),
    ("file:sever/startup/resume.py", "file:sever/core/keys.py", "depends_on", 0.6),
    ("file:sever/startup/resume.py", "file:sever/core/blackboard.py", "depends_on", 0.6),
    # startup/sanitize -> keys
    ("file:sever/startup/sanitize.py", "file:sever/core/keys.py", "depends_on", 0.6),
    # recovery -> core
    ("file:sever/recovery/recovery_executor.py", "file:sever/core/contracts.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_executor.py", "file:sever/core/keys.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_executor.py", "file:sever/recovery/snapshot.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_worker.py", "file:sever/recovery/candidate_builder.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_worker.py", "file:sever/recovery/classifier.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_worker.py", "file:sever/recovery/recovery_executor.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_worker.py", "file:sever/core/keys.py", "depends_on", 0.6),
    ("file:sever/recovery/recovery_worker.py", "file:sever/core/blackboard.py", "depends_on", 0.6),
    ("file:sever/recovery/snapshot.py", "file:sever/core/keys.py", "depends_on", 0.6),
    ("file:sever/recovery/snapshot.py", "file:sever/core/contracts.py", "depends_on", 0.6),
    ("file:sever/recovery/audit.py", "file:sever/recovery/models.py", "depends_on", 0.6),
    ("file:sever/recovery/candidate_builder.py", "file:sever/recovery/models.py", "depends_on", 0.6),
    ("file:sever/recovery/candidate_builder.py", "file:sever/core/keys.py", "depends_on", 0.6),
    ("file:sever/recovery/classifier.py", "file:sever/recovery/models.py", "depends_on", 0.6),
    ("file:sever/recovery/classifier.py", "file:sever/core/contracts.py", "depends_on", 0.6),
    # services -> core
    ("file:sever/services/stt_service.py", "file:sever/services/audio_chunk_service.py", "depends_on", 0.6),
    ("file:sever/services/stt_service.py", "file:sever/core/contracts.py", "depends_on", 0.6),
    ("file:sever/services/audio_chunk_service.py", "file:sever/core/contracts.py", "depends_on", 0.6),
    # observer -> event_emitter
    ("file:sever/observer/observer_worker.py", "file:sever/core/event_emitter.py", "depends_on", 0.6),
    # events -> event_emitter
    ("file:sever/core/events.py", "file:sever/core/event_emitter.py", "depends_on", 0.6),
]

for src, tgt, typ, w in deps:
    add_edge(src, tgt, typ, w)

# =========== OUTPUT ===========
output = {"nodes": list(nodes_by_id.values()), "edges": edges}

outdir = "/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/intermediate"

# Determine split
node_count = len(output["nodes"])
edge_count = len(output["edges"])

if node_count <= 60 and edge_count <= 120:
    # Single file
    outfile = f"{outdir}/batch-0.json"
    with open(outfile, "w") as f:
        json.dump(output, f, ensure_ascii=False)
    print(f"Wrote {outfile}: {node_count} nodes, {edge_count} edges")
else:
    parts = max(1, math.ceil(max(node_count / 60, edge_count / 120)))
    all_files = sorted(batch_files.keys())
    fpc = math.ceil(len(all_files) / parts)
    file_chunks = [all_files[i:i+fpc] for i in range(0, len(all_files), fpc)]

    for pidx, fchunk in enumerate(file_chunks):
        fset = set(fchunk)
        part_node_ids = set()
        part_nodes = []

        # Include all file-type nodes from this chunk
        for nid, n in nodes_by_id.items():
            fp = n.get("filePath", "")
            if fp in fset:
                part_node_ids.add(nid)
                part_nodes.append(n)

        # Include function/class nodes belonging to files in this chunk
        for nid, n in nodes_by_id.items():
            if n["type"] in ("function", "class"):
                fp = n.get("filePath", "")
                if fp in fset:
                    if nid not in part_node_ids:
                        part_node_ids.add(nid)
                        part_nodes.append(n)

        # Only include edges whose SOURCE is in this part (no double counting)
        part_edges = [e for e in edges if e["source"] in part_node_ids]

        part_file = f"{outdir}/batch-0-part-{pidx+1}.json"
        with open(part_file, "w") as f:
            json.dump({"nodes": part_nodes, "edges": part_edges}, f, ensure_ascii=False)
        print(f"Wrote {part_file}: {len(part_nodes)} nodes, {len(part_edges)} edges")

# Verify import counts
print("\n===== VERIFICATION =====")
total_imports_actual = sum(1 for e in edges if e["type"] == "imports")
total_expected = sum(len(v) for v in import_data.values())
print(f"Total import edges: {total_imports_actual} (expected: {total_expected})")

all_ne = sum(1 for n in output["nodes"] if n["type"] in ("function", "class"))
print(f"Total function/class nodes: {all_ne}")
print(f"Total file nodes: {sum(1 for n in output['nodes'] if n['type']=='file')}")
