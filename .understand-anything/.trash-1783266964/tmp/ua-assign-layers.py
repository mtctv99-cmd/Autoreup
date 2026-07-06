#!/usr/bin/env python3
import json

with open('/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/tmp/ua-arch-results.json') as f:
    arch = json.load(f)
with open('/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/tmp/ua-arch-input.json') as f:
    inp = json.load(f)

all_node_ids = [n['id'] for n in inp['fileNodes']]
print(f"Total nodes to assign: {len(all_node_ids)}")

# Build node info map
node_info = {}
for n in inp['fileNodes']:
    node_info[n['id']] = n

# Determine layer for each node id
def get_layer(node_id):
    n = node_info.get(node_id)
    if not n:
        return 'unknown'

    fp = n['filePath']
    ntype = n['type']
    name = fp.split('/')[-1]

    # Document type -> documentation
    if ntype == 'document':
        return 'layer:documentation'

    # Config type -> config
    if ntype == 'config':
        return 'layer:config'

    # Table type -> data
    if ntype == 'table':
        return 'layer:data'

    # Service type (non-code infrastructure)
    if ntype == 'service':
        # Playwright MCP recordings -> artifacts (put in runtime)
        if '.playwright-mcp' in fp:
            return 'layer:runtime'
        # Docker / nginx / compose
        if 'Dockerfile' in name or 'nginx.conf' in fp or 'docker-compose' in fp:
            return 'layer:infrastructure'
        # Other service nodes
        return 'layer:infrastructure'

    # File type - check path
    if ntype == 'file':
        # Root-level files
        if '/' not in fp:
            if name in ('run.sh', 'dev_workers_terminal.sh'):
                return 'layer:infrastructure'
            if name in ('audit_jobs.py', 'audit_redis.py'):
                return 'layer:infrastructure'
            if name in ('c.txt', 'patch.txt'):
                return 'layer:documentation'

        # sever/ backend
        if fp.startswith('sever/'):
            sec = fp.split('/')[1] if len(fp.split('/')) > 1 else ''

            # sever root files
            if sec == 'runtime.py':
                return 'layer:core'
            if sec == '__init__.py':
                return 'layer:core'
            if sec == 'CLAUDE.md':
                return 'layer:documentation'
            if sec == '.playwright-mcp':
                return 'layer:runtime'

            # sever/api -> API layer
            if sec == 'api':
                return 'layer:api'

            # sever/core -> core layer
            if sec == 'core':
                return 'layer:core'

            # sever/config -> core layer
            if sec == 'config':
                return 'layer:core'

            # sever/data -> data layer
            if sec == 'data':
                return 'layer:data'

            # sever/services -> services layer
            if sec == 'services':
                return 'layer:services'

            # Adapters at sever/ root -> services
            if sec.startswith('adapters'):
                return 'layer:services'

            # sever/browser_controller -> services
            if sec == 'browser_controller':
                return 'layer:services'

            # sever/workers -> workers
            if sec == 'workers':
                return 'layer:workers'

            # sever/upload_queue -> workers
            if sec == 'upload_queue':
                return 'layer:workers'

            # sever/control -> runtime
            if sec == 'control':
                return 'layer:runtime'

            # sever/startup -> runtime
            if sec == 'startup':
                return 'layer:runtime'

            # sever/observer -> runtime
            if sec == 'observer':
                return 'layer:runtime'

            # sever/telemetry -> runtime
            if sec == 'telemetry':
                return 'layer:runtime'

            # sever/recovery -> runtime
            if sec == 'recovery':
                return 'layer:runtime'

            # sever/tests -> tests
            if sec == 'tests':
                return 'layer:tests'

            # Anything else in sever/
            return 'layer:core'

        # fontend_v3/
        if fp.startswith('fontend_v3/'):
            sec = fp.split('/')[1] if len(fp.split('/')) > 1 else ''
            if sec == 'src':
                return 'layer:ui'
            if sec == '.gitkeep':
                return 'layer:ui'
            if sec == 'fix-frontend.mjs':
                return 'layer:infrastructure'
            if sec == 'Dockerfile':
                return 'layer:infrastructure'
            if sec == 'nginx.conf':
                return 'layer:infrastructure'
            # fontend_v3 root files (index.html, etc.) -> ui
            return 'layer:ui'

        # Fontend/ (legacy)
        if fp.startswith('Fontend/'):
            sec = fp.split('/')[1] if len(fp.split('/')) > 1 else ''
            if sec == 'src':
                return 'layer:ui'
            if sec == 'refactorSettings.py':
                return 'layer:infrastructure'
            if sec == 'index.html':
                return 'layer:ui'
            # Config files at root of Fontend/ will be caught by node type
            return 'layer:ui'

        # .agents/ -> documentation (handled by type)
        # .mimocode/ -> documentation (handled by type)

        return 'layer:infrastructure'  # Catch-all

    return 'layer:infrastructure'

# Assign all nodes
assignments = {}
for nid in all_node_ids:
    layer = get_layer(nid)
    if layer not in assignments:
        assignments[layer] = []
    assignments[layer].append(nid)

# Build layers output
layers_config = [
    {
        'id': 'layer:api',
        'name': 'Tầng API',
        'description': 'Endpoint FastAPI, route handler, và service API cho backend sever-v2',
        'nodeIds': sorted(assignments.get('layer:api', []))
    },
    {
        'id': 'layer:core',
        'name': 'Tầng Core',
        'description': 'Cấu hình hệ thống, blackboard, contracts, state machine, entrypoint runtime, và cơ sở dữ liệu SQLite',
        'nodeIds': sorted(assignments.get('layer:core', []) + assignments.get('layer:data', []))
    },
    {
        'id': 'layer:services',
        'name': 'Tầng Dịch vụ',
        'description': 'Business logic về STT, TTS, dịch thuật, metadata, download, và điều khiển trình duyệt',
        'nodeIds': sorted(assignments.get('layer:services', []))
    },
    {
        'id': 'layer:workers',
        'name': 'Tầng Worker',
        'description': 'Pipeline worker xử lý media và upload queue cho YouTube, TikTok, Facebook',
        'nodeIds': sorted(assignments.get('layer:workers', []))
    },
    {
        'id': 'layer:runtime',
        'name': 'Tầng Runtime',
        'description': 'Control plane: registry worker, reconciler, recovery, startup, telemetry, và observer',
        'nodeIds': sorted(assignments.get('layer:runtime', []))
    },
    {
        'id': 'layer:ui',
        'name': 'Tầng Giao diện',
        'description': 'React 19 + Vite + Tailwind frontend (fontend_v3 và Fontend kế thừa)',
        'nodeIds': sorted(assignments.get('layer:ui', []))
    },
    {
        'id': 'layer:infrastructure',
        'name': 'Tầng Hạ tầng & Cấu hình',
        'description': 'Docker, docker-compose, Nginx, script vận hành, và cấu hình dự án (package.json, tsconfig, vite, tailwind)',
        'nodeIds': sorted(assignments.get('layer:infrastructure', []) + assignments.get('layer:config', []))
    },
    {
        'id': 'layer:documentation',
        'name': 'Tầng Tài liệu',
        'description': 'Tài liệu kiến trúc, hướng dẫn, agent planning docs, và audit report',
        'nodeIds': sorted(assignments.get('layer:documentation', []))
    },
    {
        'id': 'layer:tests',
        'name': 'Tầng Kiểm thử',
        'description': 'Bộ test pytest cho backend sever (unit test, integration test, architecture test)',
        'nodeIds': sorted(assignments.get('layer:tests', []))
    }
]

# Filter out empty layers
layers = [l for l in layers_config if l['nodeIds']]

# Verify count
total_assigned = sum(len(l['nodeIds']) for l in layers)
print(f"Total assigned: {total_assigned}")
print(f"Total expected: {len(all_node_ids)}")
assert total_assigned == len(all_node_ids), f"MISMATCH: {total_assigned} != {len(all_node_ids)}"

# Print summary
print(f"\nLayers: {len(layers)}")
for l in layers:
    print(f"  {l['id']}: {len(l['nodeIds'])} files")

# Check for any missing
assigned_set = set()
for l in layers:
    for nid in l['nodeIds']:
        if nid in assigned_set:
            print(f"  DUPLICATE: {nid}")
        assigned_set.add(nid)

if set(all_node_ids) - assigned_set:
    print(f"MISSING: {set(all_node_ids) - assigned_set}")

if assigned_set - set(all_node_ids):
    print(f"EXTRA: {assigned_set - set(all_node_ids)}")

# Write output
output_path = '/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/intermediate/layers.json'
with open(output_path, 'w', encoding='utf-8') as f:
    json.dump(layers, f, ensure_ascii=False, indent=2)

print(f"\nWritten to {output_path}")
