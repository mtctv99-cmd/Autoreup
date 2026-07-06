#!/usr/bin/env python3
"""Phase 1 -- Graph topology analysis for tour builder."""

import json
import sys
from collections import Counter, defaultdict, deque

def main():
    if len(sys.argv) < 3:
        print("Usage: ua-tour-analyze.py <input.json> <output.json>", file=sys.stderr)
        sys.exit(1)

    input_path = sys.argv[1]
    output_path = sys.argv[2]

    with open(input_path) as f:
        data = json.load(f)

    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    layers_input = data.get("layers", [])

    # Top-level nodes only (not function, class, method)
    keep_types = {"file", "document", "config", "service", "table", "schema", "resource", "endpoint", "pipeline"}
    top_nodes = [n for n in nodes if n.get("type") in keep_types]
    top_ids = {n["id"] for n in top_nodes}

    # Build adjacency lists from top-level edges
    import_edges = [e for e in edges if e["source"] in top_ids and e["target"] in top_ids]
    fan_in_counter = Counter()
    fan_out_counter = Counter()
    adj_forward = defaultdict(list)   # source -> [targets]
    adj_backward = defaultdict(list)  # target -> [sources]

    for e in import_edges:
        src, tgt = e["source"], e["target"]
        fan_out_counter[src] += 1
        fan_in_counter[tgt] += 1
        adj_forward[src].append(tgt)
        adj_backward[tgt].append(src)

    # Node lookup
    node_map = {}
    for n in top_nodes:
        node_map[n["id"]] = n

    # A. Fan-in ranking (top 20)
    fan_in_ranking = [
        {"id": nid, "fanIn": count, "name": node_map.get(nid, {}).get("name", nid)}
        for nid, count in fan_in_counter.most_common(20)
    ]

    # B. Fan-out ranking (top 20)
    fan_out_ranking = [
        {"id": nid, "fanOut": count, "name": node_map.get(nid, {}).get("name", nid)}
        for nid, count in fan_out_counter.most_common(20)
    ]

    # C. Entry point candidates
    def score_entry_point(n):
        nid = n["id"]
        fname = n.get("name", "")
        fpath = n.get("filePath", "")
        ntype = n.get("type", "")
        score = 0

        if ntype == "document":
            if fname == "ARCHITECTURE.md" and fpath == "ARCHITECTURE.md":
                score += 5
            elif fname.endswith(".md") and fpath.count("/") <= 1:
                score += 2
        elif ntype == "file":
            entry_names = {
                "index.ts", "index.js", "main.ts", "main.js", "app.ts", "app.js",
                "server.ts", "server.js", "main.py", "app.py", "runtime.py",
                "wsgi.py", "asgi.py", "manage.py", "run.py", "__main__.py",
            }
            if fname in entry_names:
                score += 3
            # File at root or one level deep
            if fpath.count("/") <= 2 and ntype == "file":
                score += 1
            # High fan-out (top 10%)
            fo = fan_out_counter.get(nid, 0)
            if fo > 0:
                top10_threshold = sorted(fan_out_counter.values(), reverse=True)[max(len(fan_out_counter)//10, 1)]
                if fo >= top10_threshold:
                    score += 1
            # Low fan-in (bottom 25%)
            fi = fan_in_counter.get(nid, 0)
            if fi == 0:
                score += 1

        return score

    entry_scores = [(n, score_entry_point(n)) for n in top_nodes]
    entry_scores.sort(key=lambda x: -x[1])
    entry_candidates = [
        {"id": n["id"], "score": s, "name": n.get("name",""),
         "summary": n.get("summary","")[:120] if n.get("summary") else ""}
        for n, s in entry_scores[:10]
    ]

    # D. BFS traversal from top code entry point
    code_candidates = [c for c in entry_candidates if node_map.get(c["id"],{}).get("type") == "file"]

    if code_candidates:
        start_id = code_candidates[0]["id"]
    else:
        # Fallback: try runtime.py directly
        start_id = "file:sever/runtime.py"
        if start_id not in top_ids:
            start_id = top_ids[0] if top_ids else None

    bfs_order = []
    depth_map = {}
    by_depth = defaultdict(list)

    if start_id and start_id in top_ids:
        visited = {start_id}
        q = deque([(start_id, 0)])
        while q:
            nid, depth = q.popleft()
            bfs_order.append(nid)
            depth_map[nid] = depth
            by_depth[depth].append(nid)
            for neighbor in adj_forward.get(nid, []):
                if neighbor not in visited:
                    visited.add(neighbor)
                    q.append((neighbor, depth + 1))

        # Also BFS from frontend entry point
        frontend_start = "file:fontend_v3/src/main.tsx"
        if frontend_start in top_ids and frontend_start != start_id:
            bfs_order_fe = []
            depth_map_fe = {}
            by_depth_fe = defaultdict(list)
            visited_fe = {frontend_start}
            q = deque([(frontend_start, 0)])
            while q:
                nid, depth = q.popleft()
                bfs_order_fe.append(nid)
                depth_map_fe[nid] = depth
                by_depth_fe[depth].append(nid)
                for neighbor in adj_forward.get(nid, []):
                    if neighbor not in visited_fe:
                        visited_fe.add(neighbor)
                        q.append((neighbor, depth + 1))
            bfs_data = {
                "backend": {
                    "startNode": start_id,
                    "order": bfs_order,
                    "depthMap": depth_map,
                    "byDepth": {str(k): v for k, v in sorted(by_depth.items())}
                },
                "frontend": {
                    "startNode": frontend_start,
                    "order": bfs_order_fe,
                    "depthMap": depth_map_fe,
                    "byDepth": {str(k): v for k, v in sorted(by_depth_fe.items())}
                }
            }
        else:
            bfs_data = {
                "startNode": start_id,
                "order": bfs_order,
                "depthMap": depth_map,
                "byDepth": {str(k): v for k, v in sorted(by_depth.items())}
            }
    else:
        bfs_data = {"startNode": None, "order": [], "depthMap": {}, "byDepth": {}}

    # E. Non-code file inventory
    non_code = defaultdict(list)
    for n in top_nodes:
        ntype = n.get("type", "")
        nid = n["id"]
        summary = n.get("summary", "")[:150] if n.get("summary") else ""
        entry = {"id": nid, "name": n.get("name",""), "summary": summary}
        if ntype == "document":
            non_code["documentation"].append(entry)
        elif ntype in ("service", "pipeline", "resource"):
            non_code["infrastructure"].append(entry)
        elif ntype in ("table", "schema", "endpoint"):
            non_code["data"].append(entry)
        elif ntype == "config":
            non_code["config"].append(entry)

    # F. Tightly coupled clusters (bidirectional relationships)
    # Build bidirectional edge sets
    adj_set = defaultdict(set)
    for e in import_edges:
        adj_set[e["source"]].add(e["target"])

    # Find pairs with mutual connections (A->B and B->A) OR both connect to/from same
    clusters = []
    processed = set()

    # Method: find dense subgraphs via simple clustering
    # For each node, find its neighbors and look for triangles
    candidates = list(top_ids)
    for nid in candidates:
        if nid in processed:
            continue
        neighbors = adj_set.get(nid, set())
        if len(neighbors) < 2:
            continue
        # Check for mutual connections among neighbors
        for n2 in neighbors:
            if n2 == nid:
                continue
            if n2 in processed:
                continue
            # Check if they have mutual connections
            n2_neighbors = adj_set.get(n2, set())
            common = neighbors & n2_neighbors
            if len(common) >= 1:
                cluster = {nid, n2} | common
                cluster = set(list(cluster)[:5])  # limit to 5
                # count internal edges
                internal_edges = 0
                for a in cluster:
                    for b in cluster:
                        if a != b and b in adj_set.get(a, set()):
                            internal_edges += 1
                if internal_edges >= 2 and len(cluster) >= 2:
                    clusters.append({
                        "nodes": sorted(cluster),
                        "edgeCount": internal_edges
                    })
                    processed.update(cluster)
                    break
        if nid in processed:
            continue

    # Also add any high-fan-in pairs that import each other
    for e in import_edges:
        src, tgt = e["source"], e["target"]
        if tgt in adj_set.get(src, set()) and src in adj_set.get(tgt, set()):
            nid_pair = tuple(sorted([src, tgt]))
            if nid_pair not in processed:
                clusters.append({
                    "nodes": [src, tgt],
                    "edgeCount": 2
                })
                processed.add(nid_pair)

    # Sort clusters by edge count descending, take top 10
    clusters.sort(key=lambda c: -c["edgeCount"])
    clusters = clusters[:10]

    # G. Layers
    layers_list = []
    for ly in layers_input:
        layers_list.append({
            "id": ly.get("id",""),
            "name": ly.get("name",""),
            "description": ly.get("description","")
        })

    layers_output = {
        "count": len(layers_list),
        "list": layers_list
    }

    # H. Node summary index
    node_summary_index = {}
    for n in top_nodes:
        node_summary_index[n["id"]] = {
            "name": n.get("name",""),
            "type": n.get("type",""),
            "summary": n.get("summary","")[:200] if n.get("summary") else ""
        }

    result = {
        "scriptCompleted": True,
        "entryPointCandidates": entry_candidates,
        "fanInRanking": fan_in_ranking,
        "fanOutRanking": fan_out_ranking,
        "bfsTraversal": bfs_data,
        "nonCodeFiles": dict(non_code),
        "clusters": clusters,
        "layers": layers_output,
        "nodeSummaryIndex": node_summary_index,
        "totalNodes": len(top_nodes),
        "totalEdges": len(import_edges)
    }

    with open(output_path, "w") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    sys.exit(0)

if __name__ == "__main__":
    main()
