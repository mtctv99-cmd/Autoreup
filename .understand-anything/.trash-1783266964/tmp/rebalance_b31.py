#!/usr/bin/env python3
"""Regenerate batch-31 with balanced parts."""
import json
from pathlib import Path

OUT_DIR = Path("/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/intermediate")

# Re-read the generated parts
with open(OUT_DIR / "batch-31-part-1.json") as f:
    p1 = json.load(f)
with open(OUT_DIR / "batch-31-part-2.json") as f:
    p2 = json.load(f)

print(f"Part 1: {len(p1['nodes'])} nodes, {len(p1['edges'])} edges")
print(f"Part 2: {len(p2['nodes'])} nodes, {len(p2['edges'])} edges")

# Build file->nodes mapping
file_nodes = {}  # filePath -> list of nodes (including sub-nodes)
for n in p1["nodes"] + p2["nodes"]:
    fp = n.get("filePath", "")
    file_nodes.setdefault(fp, []).append(n)

# Calculate sizes per file
file_sizes = {}
for fp, nodes in file_nodes.items():
    file_sizes[fp] = len(nodes)

# Print sorted by size
for fp in sorted(file_sizes, key=file_sizes.get, reverse=True):
    print(f"  {file_sizes[fp]:3d} nodes: {fp}")

# Target: ~40-50 nodes per part
# Key: distribute the big files evenly
big_files = [fp for fp, sz in sorted(file_sizes.items(), key=lambda x: -x[1]) if sz >= 5]
small_files = [fp for fp, sz in sorted(file_sizes.items(), key=lambda x: -x[1]) if sz < 5]

print(f"\nBig files ({len(big_files)}): {big_files}")
print(f"Small files ({len(small_files)}): {small_files}")

# Try a split: put the two biggest files in one part, balance the rest
# Biggest: test_tts_video_alignment.py (7+8+4=19 nodes), test_config_architecture.py (1+8=9 nodes),
# test_api_architecture.py (1+10=11 nodes), metadata_service.py (1+1+6=8 nodes)

# Manual balanced split
part1_files = [
    "sever/tests/test_api_architecture.py",
    "sever/tests/test_config_architecture.py",
    "sever/core/redis_utils.py",
    "sever/tests/__init__.py",
    "sever/browser_controller/__init__.py",
    "sever/core/__init__.py",
    "sever/data/sever.db",
    "sever/data/sever.db.backup-before-bilibili-cookie-20260428-205559",
    "sever/data/sever.db.backup-before-tiktok-link-20260428-163509",
    "sever/data/sever.db.backup-before-video-job-cleanup-20260505-160430",
    "sever/observer/__init__.py",
    "sever/telemetry/__init__.py",
    "sever/api/__init__.py",
]  # ~11 (api) + 9 (config) + 16 (others) = ~36 nodes

part2_files = [
    "sever/tests/test_tts_video_alignment.py",
    "sever/services/metadata_service.py",
    "sever/tests/test_observer_architecture.py",
    "sever/tests/test_recovery_architecture.py",
    "sever/tests/test_run_script.py",
    "sever/tests/test_state_authority_architecture.py",
    "sever/tests/test_metadata_service.py",
    "sever/__init__.py",
    "sever/CLAUDE.md",
    "Fontend/tailwind.config.js",
    "Fontend/vite.config.ts",
    "Fontend/vitest.config.ts",
]  # ~19 + 8 + 4 + 5 + 3 + 2 + 2 + 1 + 1 + 1 + 1 + 1 = ~48 nodes

def get_file_edges(file_list, all_edges):
    """Get edges where source file is in file_list."""
    fp_set = set(file_list)
    result = []
    for e in all_edges:
        src = e["source"]
        # Check if source is a file node in our list
        if src.startswith("file:"):
            fpath = src[5:]
            if fpath in fp_set:
                result.append(e)
        elif src.startswith("config:") or src.startswith("document:"):
            # For config/document edges, check if the target file is in our set
            tgt = e["target"]
            if tgt.startswith("file:"):
                fpath = tgt[5:]
                if fpath in fp_set:
                    result.append(e)
            else:
                result.append(e)  # Include cross-edges always
        elif src.startswith("function:") or src.startswith("class:"):
            fpath = src.split(":", 1)[1].rsplit(":", 1)[0]
            if fpath in fp_set:
                result.append(e)
        else:
            result.append(e)
    return result

all_edges = p1["edges"] + p2["edges"]

def build_part(file_list, all_edges, all_nodes):
    pt_nodes = []
    pt_nodes_ids = set()
    for n in all_nodes:
        fp = n.get("filePath", "")
        if fp in file_list:
            pt_nodes.append(n)
            pt_nodes_ids.add(n["id"])

    pt_edges = []
    for e in all_edges:
        if e["source"] in pt_nodes_ids:
            pt_edges.append(e)

    return pt_nodes, pt_edges

# Build from all nodes
all_nodes = p1["nodes"] + p2["nodes"]

p1_nodes, p1_edges = build_part(part1_files, all_edges, all_nodes)
p2_nodes, p2_edges = build_part(part2_files, all_edges, all_nodes)

print(f"\nRedistributed:")
print(f"  Part 1: {len(p1_nodes)} nodes, {len(p1_edges)} edges")
print(f"  Part 2: {len(p2_nodes)} nodes, {len(p2_edges)} edges")

# Validate no overlap
p1_fps = {n.get("filePath","") for n in p1_nodes if n.get("filePath")}
p2_fps = {n.get("filePath","") for n in p2_nodes if n.get("filePath")}
assert p1_fps.isdisjoint(p2_fps), f"Overlap: {p1_fps & p2_fps}"

# Check all node IDs are unique
p1_ids = {n["id"] for n in p1_nodes}
p2_ids = {n["id"] for n in p2_nodes}
assert p1_ids.isdisjoint(p2_ids), f"Overlap IDs: {p1_ids & p2_ids}"

with open(OUT_DIR / "batch-31-part-1.json", "w") as f:
    json.dump({"nodes": p1_nodes, "edges": p1_edges}, f, indent=2)
with open(OUT_DIR / "batch-31-part-2.json", "w") as f:
    json.dump({"nodes": p2_nodes, "edges": p2_edges}, f, indent=2)

print("Done. Batch 31 parts rewritten.")
