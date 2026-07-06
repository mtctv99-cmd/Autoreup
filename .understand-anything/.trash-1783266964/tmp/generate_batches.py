#!/usr/bin/env python3
"""Generate all batch output files for file-analyzer batches 29-33."""
import json, sys
from pathlib import Path

OUT_DIR = Path("/media/reup/Data_sv4/SVRV/sever_v2/.understand-anything/intermediate")
OUT_DIR.mkdir(parents=True, exist_ok=True)

# ── Batch 33: empty ──
with open(OUT_DIR / "batch-33.json", "w") as f:
    json.dump({"nodes": [], "edges": []}, f)
print("batch-33.json: empty")

# ═══════════════════════════════════════════════════════
# Helper: file-level node
# ═══════════════════════════════════════════════════════

def file_node(path, type_, name, summary, tags, complexity, languageNotes=None, lineRange=None):
    n = {
        "id": f"{type_}:{path}",
        "type": type_,
        "name": name,
        "filePath": path,
        "summary": summary,
        "tags": tags,
        "complexity": complexity,
    }
    if languageNotes:
        n["languageNotes"] = languageNotes
    if lineRange:
        n["lineRange"] = lineRange
    return n

def func_node(path, name, summary, tags, complexity, start, end):
    return {
        "id": f"function:{path}:{name}",
        "type": "function",
        "name": name,
        "filePath": path,
        "lineRange": [start, end],
        "summary": summary,
        "tags": tags,
        "complexity": complexity,
    }

def class_node(path, name, summary, tags, complexity, start, end):
    return {
        "id": f"class:{path}:{name}",
        "type": "class",
        "name": name,
        "filePath": path,
        "lineRange": [start, end],
        "summary": summary,
        "tags": tags,
        "complexity": complexity,
    }

def edge(src, tgt, typ, weight=0.7):
    return {"source": src, "target": tgt, "type": typ, "direction": "forward", "weight": weight}


# ═══════════════════════════════════════════════════════
# BATCH 29: playwright page YAML snapshots
# ═══════════════════════════════════════════════════════
b29_files = [
    "sever/.playwright-mcp/page-2026-04-25T00-18-35-084Z.yml",
    "sever/.playwright-mcp/page-2026-04-27T15-55-22-924Z.yml",
    "sever/.playwright-mcp/page-2026-04-27T16-10-19-777Z.yml",
]
b29_pages = [
    ("sever/.playwright-mcp/page-2026-04-25T00-18-35-084Z.yml", "page-2026-04-25T00-18-35-084Z.yml",
     "Bản ghi snapshot giao diện Studio v3.0.0 dashboard — navigation, job creation form, worker status. Chụp từ Playwright MCP."),
    ("sever/.playwright-mcp/page-2026-04-27T15-55-22-924Z.yml", "page-2026-04-27T15-55-22-924Z.yml",
     "Bản ghi snapshot giao diện Settings — worker runtime controls, tiers, tabs. Chụp từ Playwright MCP."),
    ("sever/.playwright-mcp/page-2026-04-27T16-10-19-777Z.yml", "page-2026-04-27T16-10-19-777Z.yml",
     "Bản ghi snapshot giao diện Jobs — job list, system readiness checks, create job form. Chụp từ Playwright MCP."),
]
b29_nodes = [
    file_node(p, "service", n, s, ["playwright", "snapshot", "ui-state", "infrastructure"], "moderate")
    for p, n, s in b29_pages
]
b29_edges = [
    edge(
        f"service:{b29_pages[0][0]}",
        f"service:{b29_pages[1][0]}",
        "related", 0.5
    ),
    edge(
        f"service:{b29_pages[0][0]}",
        f"service:{b29_pages[2][0]}",
        "related", 0.5
    ),
]
with open(OUT_DIR / "batch-29.json", "w") as f:
    json.dump({"nodes": b29_nodes, "edges": b29_edges}, f, indent=2)
print(f"batch-29.json: {len(b29_nodes)} nodes, {len(b29_edges)} edges")


# ═══════════════════════════════════════════════════════
# BATCH 30: misc files (docs, config, code, infra)
# ═══════════════════════════════════════════════════════
b30_nodes = []
b30_edges = []

def add_file(path, type_, name, summary, tags, complexity, langNotes=None):
    n = file_node(path, type_, name, summary, tags, complexity, langNotes)
    b30_nodes.append(n)
    return n

def add_func(path, name, summary, tags, complexity, start, end):
    n = func_node(path, name, summary, tags, complexity, start, end)
    b30_nodes.append(n)
    b30_edges.append(edge(f"file:{path}", f"function:{path}:{name}", "contains", 1.0))
    b30_edges.append(edge(f"file:{path}", f"function:{path}:{name}", "exports", 0.8))
    return n

# Docs
add_file(".agents/ORIGINAL_REQUEST.md", "document", "ORIGINAL_REQUEST.md",
    "Mô tả yêu cầu gốc cho agent sentinel — nhiệm vụ giám sát kiến trúc.",
    ["documentation", "architecture", "agent-briefing"], "simple")
add_file(".agents/sentinel/BRIEFING.md", "document", "BRIEFING.md",
    "Hướng dẫn cho sentinel agent về các nguyên tắc kiến trúc cần theo dõi.",
    ["documentation", "architecture", "agent-briefing"], "simple")
add_file(".agents/sentinel/handoff.md", "document", "handoff.md",
    "Tài liệu bàn giao sentinel — trạng thái và kết luận giám sát.",
    ["documentation", "handoff", "agent-briefing"], "simple")
add_file(".mimocode/plans/1781711221477-kind-squid.md", "document", "1781711221477-kind-squid.md",
    "Kế hoạch thực thi dài — multi-phase spec cho pipeline architecture.",
    ["documentation", "plan", "architecture"], "moderate")

# Config
add_file(".understand-anything/.understandignore", "config", ".understandignore",
    "Cấu hình loại trừ file cho Understand Anything — patterns giống .gitignore.",
    ["configuration", "ignore-patterns", "code-analysis"], "simple")
add_file(".understand-anything/config.json", "config", "config.json",
    "Cấu hình Understand Anything — outputLanguage: vi.",
    ["configuration", "code-analysis"], "simple")
add_file("fontend_v3/postcss.config.js", "config", "postcss.config.js",
    "Cấu hình PostCSS với Tailwind CSS và autoprefixer.",
    ["configuration", "postcss", "build-system"], "simple")
add_file("fontend_v3/tailwind.config.js", "config", "tailwind.config.js",
    "Cấu hình Tailwind CSS với design tokens custom — dark mode, color palette, border radius, shadows.",
    ["configuration", "tailwindcss", "design-system"], "moderate",
    langNotes="CSS variables cho theme tokens giúp dark mode hoạt động không cần !important.")
add_file("fontend_v3/vite.config.ts", "config", "vite.config.ts",
    "Cấu hình Vite dev server — proxy API/WS sang backend 18001, chunk splitting cho vendor.",
    ["configuration", "vite", "build-system", "proxy"], "moderate")
add_file("Fontend/eslint.config.js", "config", "eslint.config.js",
    "Cấu hình ESLint flat config — TypeScript, React hooks, React Refresh.",
    ["configuration", "eslint", "linting"], "simple")
add_file("Fontend/postcss.config.js", "config", "postcss.config.js",
    "Cấu hình PostCSS với Tailwind và autoprefixer (Fontend).",
    ["configuration", "postcss", "build-system"], "simple")

# Infra
add_file("fontend_v3/nginx.conf", "service", "nginx.conf",
    "Nginx config cho Docker — reverse proxy API/WS/metrics sang backend host, SPA fallback, security headers.",
    ["containerization", "nginx", "reverse-proxy", "deployment"], "moderate",
    langNotes="Dùng host.docker.internal để proxy từ container tới host backend.")

# Data
add_file("fontend_v3/.gitkeep", "file", ".gitkeep",
    "File giữ thư mục fontend_v3 trong git.",
    ["empty", "placeholder"], "simple")

# Code files
add_file("audit_jobs.py", "file", "audit_jobs.py",
    "Script audit Redis — liệt kê job, stage state, running jobs.",
    ["utility", "debugging", "redis"], "simple")
add_file("audit_redis.py", "file", "audit_redis.py",
    "Script kiểm tra Redis — key patterns, queue lengths, worker heartbeats, inflight claims.",
    ["utility", "debugging", "redis", "monitoring"], "moderate")
add_file("fontend_v3/fix-frontend.mjs", "file", "fix-frontend.mjs",
    "Script multi-phase agent — audit và fix bugs frontend v3 (routing, API).",
    ["script", "automation", "bug-fix"], "moderate")
add_file("fontend_v3/src/lib/extractVideoFrame.ts", "file", "extractVideoFrame.ts",
    "Utility browser-side — extract frame từ video file, return dataUrl + dimensions.",
    ["utility", "video", "canvas", "browser"], "moderate")
add_func("fontend_v3/src/lib/extractVideoFrame.ts", "extractVideoFrameFromFile",
    "Extract single frame từ video file. Dùng canvas, hỗ trợ seek timeout 20s.",
    ["utility", "video", "canvas", "frame-extraction"], "moderate", 12, 86)
add_file("fontend_v3/src/lib/renderStudio.ts", "file", "renderStudio.ts",
    "Type definitions và helpers cho render profile. Gồm 4 hàm normalize/default profile.",
    ["type-definition", "utility", "render-profile", "serialization"], "moderate")
add_func("fontend_v3/src/lib/renderStudio.ts", "ensureTierConfigs",
    "Đảm bảo tier configs có cấu trúc chuẩn từ translation.tiers array.",
    ["utility", "translation", "configuration"], "simple", 132, 154)
add_func("fontend_v3/src/lib/renderStudio.ts", "ensureRenderProfile",
    "Normalize render profile với defaults cho mọi field (video, subtitle, logo, lip_sync, TTS).",
    ["utility", "render-profile", "serialization", "defaults"], "complex", 156, 240)
add_func("fontend_v3/src/lib/renderStudio.ts", "createEmptyRenderProfile",
    "Tạo render profile rỗng với đầy đủ defaults cho mọi section.",
    ["utility", "render-profile", "factory"], "complex", 242, 328)
add_file("fontend_v3/src/lib/subtitleStrokePresets.ts", "file", "subtitleStrokePresets.ts",
    "Helper chọn stroke preset cho subtitle dựa trên outline width và font size.",
    ["utility", "subtitle", "preset"], "simple")
add_func("fontend_v3/src/lib/subtitleStrokePresets.ts", "activeStrokePreset",
    "Xác định stroke preset ID gần nhất từ outline width và font size.",
    ["utility", "subtitle", "preset", "calculation"], "simple", 23, 41)

# Exports for renderStudio.ts (non-function exports)
for e_name in ["renderTranslationProviders"]:
    b30_edges.append(edge(f"file:fontend_v3/src/lib/renderStudio.ts", f"file:fontend_v3/src/lib/renderStudio.ts", "exports", 0.8))

add_file("fontend_v3/src/vite-env.d.ts", "file", "vite-env.d.ts",
    "Type reference cho Vite client types.",
    ["type-definition", "vite"], "simple")
add_file("Fontend/refactorSettings.py", "file", "refactorSettings.py",
    "Script refactor SettingsPage.tsx — update API paths từ /api/settings/ sang /api/v2/settings.",
    ["script", "refactoring", "migration", "python"], "moderate")
add_func("Fontend/refactorSettings.py", "main",
    "Thực hiện string replacement để migrate SettingsPage từ legacy API sang API v2.",
    ["script", "refactoring", "migration"], "moderate", 3, 84)

# Markup
add_file("fontend_v3/src/index.css", "file", "index.css",
    "Stylesheet chính fontend_v3 — design tokens, components (card, bento, button), utilities.",
    ["stylesheet", "design-system", "tailwind", "ui-components"], "complex",
    langNotes="CSS variables cho toàn bộ theme tokens, data-theme dark mode selector.")
add_file("fontend_v3/src/styles/fonts.css", "file", "fonts.css",
    "Font-face declarations cho Geist Sans và Geist Mono variable fonts.",
    ["stylesheet", "typography", "fonts"], "simple")
add_file("Fontend/src/index.css", "file", "index.css",
    "Stylesheet chính Fontend — design tokens, dark mode, card component.",
    ["stylesheet", "design-system", "tailwind"], "moderate")
add_file("Fontend/src/styles/fonts.css", "file", "fonts.css",
    "Font-face declarations cho Geist fonts (resolved từ npm geist package).",
    ["stylesheet", "typography", "fonts"], "simple")

# Configures edges
tailwind_configs = ["config:fontend_v3/tailwind.config.js", "config:Fontend/eslint.config.js",
                    "config:fontend_v3/postcss.config.js", "config:Fontend/postcss.config.js"]
for c in tailwind_configs:
    b30_edges.append(edge(c, "file:fontend_v3/src/index.css", "configures", 0.5))
    b30_edges.append(edge(c, "file:Fontend/src/index.css", "configures", 0.5))

b30_edges.append(edge("config:fontend_v3/vite.config.ts", "file:fontend_v3/src/lib/extractVideoFrame.ts", "configures", 0.5))
b30_edges.append(edge("config:fontend_v3/vite.config.ts", "file:fontend_v3/src/lib/renderStudio.ts", "configures", 0.5))
b30_edges.append(edge("config:fontend_v3/vite.config.ts", "file:fontend_v3/src/lib/subtitleStrokePresets.ts", "configures", 0.5))
b30_edges.append(edge("service:fontend_v3/nginx.conf", "file:fontend_v3/src/lib/extractVideoFrame.ts", "deploys", 0.6))
b30_edges.append(edge("service:fontend_v3/nginx.conf", "file:fontend_v3/src/lib/renderStudio.ts", "deploys", 0.6))
b30_edges.append(edge("service:fontend_v3/nginx.conf", "file:fontend_v3/src/index.css", "deploys", 0.5))

with open(OUT_DIR / "batch-30.json", "w") as f:
    json.dump({"nodes": b30_nodes, "edges": b30_edges}, f, indent=2)
print(f"batch-30.json: {len(b30_nodes)} nodes, {len(b30_edges)} edges")


# ═══════════════════════════════════════════════════════
# BATCH 31: 25 files (core, tests, services, config)
# ═══════════════════════════════════════════════════════
# This batch is large; need to split into parts.
# Algorithm: chunk by ceil(N/parts) files alphabetically.

b31_all = {}  # path -> {type_, name, summary, tags, complexity, ...}

def reg_file(path, type_, name, summary, tags, complexity, langNotes=None):
    b31_all.setdefault("file_nodes", {})[path] = {
        "id": f"{type_}:{path}", "type": type_, "name": name,
        "filePath": path, "summary": summary, "tags": tags,
        "complexity": complexity,
        **(langNotes and {"languageNotes": langNotes} or {}),
    }
    return b31_all["file_nodes"][path]

def reg_func(path, name, summary, tags, complexity, start, end):
    key = f"function:{path}:{name}"
    b31_all.setdefault("func_nodes", {})[key] = {
        "id": key, "type": "function", "name": name,
        "filePath": path, "lineRange": [start, end],
        "summary": summary, "tags": tags, "complexity": complexity,
    }
    return b31_all["func_nodes"][key]

def reg_class(path, name, summary, tags, complexity, start, end):
    key = f"class:{path}:{name}"
    b31_all.setdefault("func_nodes", {})[key] = {
        "id": key, "type": "class", "name": name,
        "filePath": path, "lineRange": [start, end],
        "summary": summary, "tags": tags, "complexity": complexity,
    }
    return b31_all["func_nodes"][key]

b31_edges_list = []

# ── File: Fontend/tailwind.config.js ──
reg_file("Fontend/tailwind.config.js", "config", "tailwind.config.js",
    "Cấu hình Tailwind CSS Fontend — design tokens, Deep Rose accent, diffusion shadows, breathe animation.",
    ["configuration", "tailwindcss", "design-system"], "moderate",
    langNotes="Token-driven palette dùng CSS variables cho light/dark theme, không !important.")

# ── File: Fontend/vite.config.ts ──
reg_file("Fontend/vite.config.ts", "config", "vite.config.ts",
    "Cấu hình Vite Fontend — proxy /api, /jobs, /workers, /metrics, /ws sang backend 8001, vendor chunk splitting.",
    ["configuration", "vite", "build-system", "proxy"], "moderate")

# ── File: Fontend/vitest.config.ts ──
reg_file("Fontend/vitest.config.ts", "config", "vitest.config.ts",
    "Cấu hình Vitest — jsdom environment, globals, test patterns.",
    ["configuration", "vitest", "testing"], "simple")

# ── File: sever/__init__.py ──
reg_file("sever/__init__.py", "file", "__init__.py",
    "Package init sever — thêm data/ vào sys.path.",
    ["package", "init", "path-setup"], "simple")

# ── File: sever/api/__init__.py ──
reg_file("sever/api/__init__.py", "file", "__init__.py",
    "Package init API layer — FastAPI app, routes, dependency injection.",
    ["package", "init", "api"], "simple")

# ── File: sever/browser_controller/__init__.py ──
reg_file("sever/browser_controller/__init__.py", "file", "__init__.py",
    "Package init browser_controller (empty).",
    ["package", "init"], "simple")

# ── File: sever/CLAUDE.md ──
reg_file("sever/CLAUDE.md", "document", "CLAUDE.md",
    "Hướng dẫn phát triển cho Claude — commands, architecture overview, pipeline stages, recovery semantics.",
    ["documentation", "architecture", "development-guide"], "moderate")

# ── File: sever/core/__init__.py ──
reg_file("sever/core/__init__.py", "file", "__init__.py",
    "Package init core layer — enums, state machine, blackboard, base services.",
    ["package", "init", "core"], "simple")

# ── File: sever/core/redis_utils.py ──
reg_file("sever/core/redis_utils.py", "file", "redis_utils.py",
    "Shared Redis connection utility — async ping health check.",
    ["utility", "redis", "connection"], "simple")
reg_func("sever/core/redis_utils.py", "check_redis_connection",
    "Ping Redis, raise RuntimeError nếu không reachable.",
    ["utility", "redis", "health-check"], "simple", 11, 18)

# ── File: sever/data/sever.db ──
reg_file("sever/data/sever.db", "table", "sever.db",
    "SQLite database — persistent state cho pipeline jobs, render profiles, browser profiles.",
    ["database", "sqlite", "persistence"], "complex")

# ── File: sever/data/sever.db.backup-before-bilibili-cookie-* etc. ──
for backup_name, desc in [
    ("sever/data/sever.db.backup-before-bilibili-cookie-20260428-205559", "Backup SQLite trước khi thêm Bilibili cookie support."),
    ("sever/data/sever.db.backup-before-tiktok-link-20260428-163509", "Backup SQLite trước khi thêm TikTok link support."),
    ("sever/data/sever.db.backup-before-video-job-cleanup-20260505-160430", "Backup SQLite trước cleanup video jobs."),
]:
    reg_file(backup_name, "table", backup_name.split("/")[-1],
        desc, ["database", "backup", "sqlite"], "simple")

# ── File: sever/observer/__init__.py ──
reg_file("sever/observer/__init__.py", "file", "__init__.py",
    "Package init observer layer — PipelineObserverWorker read-only monitoring.",
    ["package", "init", "observer"], "simple")

# ── File: sever/services/metadata_service.py ──
reg_file("sever/services/metadata_service.py", "file", "metadata_service.py",
    "Service fetch metadata video từ Bilibili API, yt-dlp, browser scraper. Tách business logic khỏi worker.",
    ["service", "metadata", "video", "bilibili"], "moderate")
reg_class("sever/services/metadata_service.py", "MetadataResult",
    "Data class chứa kết quả metadata (title, video_id, duration, thumbnail...).",
    ["data-model", "metadata", "dto"], "simple", 25, 46)
reg_func("sever/services/metadata_service.py", "fetch_metadata",
    "Fetch metadata qua 3 tầng: Bilibili API -> yt-dlp -> Browser scraper.",
    ["service", "metadata", "fetch", "bilibili", "yt-dlp"], "moderate", 49, 78)
reg_func("sever/services/metadata_service.py", "_try_bilibili_api",
    "Thử Bilibili public API /x/web-interface/view. Xử lý multi-part URLs (?p=N).",
    ["service", "metadata", "bilibili", "api"], "moderate", 81, 138)
reg_func("sever/services/metadata_service.py", "_extract_bvid",
    "Extract BVID từ URL Bilibili.",
    ["utility", "bilibili", "extraction"], "simple", 141, 147)
reg_func("sever/services/metadata_service.py", "_try_ytdlp",
    "Thử yt-dlp với cookie và proxy support.",
    ["service", "metadata", "yt-dlp"], "moderate", 150, 185)
reg_func("sever/services/metadata_service.py", "_try_browser_scraper",
    "Thử Browser scraper dùng BilibiliScraper với profile directory.",
    ["service", "metadata", "browser", "scraper"], "simple", 188, 209)
reg_func("sever/services/metadata_service.py", "resolve_cookie_path",
    "Tìm cookie file theo platform và profile name.",
    ["utility", "cookie", "authentication"], "simple", 212, 232)
reg_func("sever/services/metadata_service.py", "download_thumbnail",
    "Download thumbnail từ URL về output_dir/cover.jpg.",
    ["utility", "thumbnail", "download"], "simple", 235, 271)

# ── File: sever/telemetry/__init__.py ──
reg_file("sever/telemetry/__init__.py", "file", "__init__.py",
    "Package init telemetry module — Amplitude analytics integration.",
    ["package", "init", "telemetry"], "simple")

# ── File: sever/tests/__init__.py ──
reg_file("sever/tests/__init__.py", "file", "__init__.py",
    "Package init test suite.",
    ["package", "init", "testing"], "simple")

# ── Test helper functions ──
# For the large test files, I include only the key classes and exported test functions
# to keep graph size manageable.

def add_test_func(path, name, summary, complexity, start, end, tags=None):
    if tags is None:
        tags = ["test", "architecture"]
    reg_func(path, name, summary, tags, complexity, start, end)

def add_test_class(path, name, summary, complexity, start, end, tags=None):
    if tags is None:
        tags = ["test", "architecture"]
    reg_class(path, name, summary, tags, complexity, start, end)

# ── File: sever/tests/test_api_architecture.py ──
reg_file("sever/tests/test_api_architecture.py", "file", "test_api_architecture.py",
    "1087 dòng — architectural tests cho API layer. Kiểm tra route imports, service boundaries, response instantiation delegation.",
    ["test", "architecture", "api", "constitution"], "complex")
add_test_class("sever/tests/test_api_architecture.py", "_ParentAnnotator",
    "AST visitor gắn parent reference cho architecture tests.", "simple", 59, 64)
# Key test functions (representative subset — ~10 most important)
key_api_tests = [
    ("test_api_routes_do_not_import_recovery_or_control_reconciler_orchestrators", "API routes không import recovery/control modules.", 135, 154),
    ("test_api_routes_do_not_call_orchestration_entrypoints", "API routes không gọi orchestration functions.", 157, 168),
    ("test_api_route_handlers_do_not_mutate_redis_directly", "Route handlers không mutate Redis trực tiếp.", 171, 183),
    ("test_api_runtime_query_service_does_not_own_action_writes", "Runtime query service không sở hữu writes.", 186, 204),
    ("test_api_settings_service_owns_activation_and_schema_boundary", "Settings service sở hữu activation và schema boundary.", 351, 360),
    ("test_api_route_imports_system_helpers_from_system_service", "Route imports helpers từ system service.", 303, 316),
    ("test_api_route_does_not_own_metrics_response_instantiation", "Route không tự tạo metrics response.", 711, 726),
    ("test_api_action_service_imports_system_helpers_from_system_service", "Action service imports helpers từ system service.", 864, 875),
    ("test_legacy_job_route_imports_job_helpers_from_job_service", "Legacy job route imports từ job service.", 905, 921),
    ("test_legacy_workers_route_does_not_own_manual_retry_response_instantiation", "Legacy workers route không tự tạo retry response.", 952, 966),
]
for fn, desc, start, end in key_api_tests:
    add_test_func("sever/tests/test_api_architecture.py", fn, desc, "simple" if (end-start) < 20 else "moderate", start, end)

# ── File: sever/tests/test_config_architecture.py ──
reg_file("sever/tests/test_config_architecture.py", "file", "test_config_architecture.py",
    "1608 dòng — architectural tests cho config authority. Kiểm tra env reads, schema boundaries, activation flows, dead module cleanup.",
    ["test", "architecture", "configuration", "constitution"], "complex")
add_test_class("sever/tests/test_config_architecture.py", "_ParentAnnotator",
    "AST visitor gắn parent reference.", "simple", 70, 75)
key_cfg_tests = [
    ("test_environment_reads_stay_behind_config_authority", "Environment reads chỉ trong config authority.", 115, 127),
    ("test_config_direct_env_read_surface_stays_intentional_and_bounded", "Config direct env reads bounded.", 187, 189),
    ("test_runtime_execution_state_key_patterns_stay_behind_declared_owners", "Runtime state keys chỉ ở declared owners.", 200, 212),
    ("test_settings_compatibility_cleanup_removes_dead_wrapper_modules_from_repo_surface", "Dead wrapper modules đã xoá.", 489, 492),
    ("test_config_authority_owner_modules_stay_present", "Config authority owner modules còn tồn tại.", 734, 752),
    ("test_dynamic_config_stays_narrow_compatibility_surface_over_final_authorities", "Dynamic config là compatibility surface hẹp.", 718, 731),
    ("test_three_authority_settings_contract_stays_split_across_declared_modules", "Ba authority settings contract split đúng module.", 291, 302),
    ("test_business_settings_schema_types_stay_in_config_schema_module", "Schema types chỉ trong config/schemas.py.", 265, 288),
]
for fn, desc, start, end in key_cfg_tests:
    add_test_func("sever/tests/test_config_architecture.py", fn, desc, "simple" if (end-start) < 20 else "moderate", start, end)

# ── File: sever/tests/test_metadata_service.py ──
reg_file("sever/tests/test_metadata_service.py", "file", "test_metadata_service.py",
    "Tests cho metadata_service — extract BVID, Bilibili API response parsing.",
    ["test", "metadata", "bilibili"], "simple")
add_test_func("sever/tests/test_metadata_service.py", "test_extract_bvid_from_bilibili_url",
    "Test extract BVID từ URL.", "simple", 8, 9)
add_test_func("sever/tests/test_metadata_service.py", "test_try_bilibili_api_uses_public_view_endpoint",
    "Test Bilibili API gọi đúng endpoint.", "moderate", 13, 58)

# ── File: sever/tests/test_observer_architecture.py ──
reg_file("sever/tests/test_observer_architecture.py", "file", "test_observer_architecture.py",
    "Architectural tests cho observer — write channels, import restrictions, orchestration calls.",
    ["test", "architecture", "observer", "constitution"], "moderate")
add_test_func("sever/tests/test_observer_architecture.py", "test_observer_only_uses_approved_write_channels",
    "Observer chỉ dùng write channels được phép.", "moderate", 176, 199)
add_test_func("sever/tests/test_observer_architecture.py", "test_observer_does_not_import_recovery_or_control_orchestration",
    "Observer không import recovery/control.", "simple", 202, 215)
add_test_func("sever/tests/test_observer_architecture.py", "test_observer_does_not_call_recovery_or_control_actions",
    "Observer không gọi recovery/control actions.", "simple", 218, 228)

# ── File: sever/tests/test_recovery_architecture.py ──
reg_file("sever/tests/test_recovery_architecture.py", "file", "test_recovery_architecture.py",
    "Architectural tests cho recovery — audit writes, requeue validation, import restrictions.",
    ["test", "architecture", "recovery", "constitution"], "moderate")
add_test_func("sever/tests/test_recovery_architecture.py", "test_recovery_audit_writes_only_through_audit_helper_or_blackboard",
    "Recovery audit writes chỉ qua helper.", "moderate", 162, 183)
add_test_func("sever/tests/test_recovery_architecture.py", "test_recovery_requeues_only_through_validated_blackboard_helper",
    "Recovery requeue chỉ qua blackboard helper.", "moderate", 186, 203)
add_test_func("sever/tests/test_recovery_architecture.py", "test_recovery_does_not_import_api_services_or_runtime_manager",
    "Recovery không import API services.", "simple", 206, 225)
add_test_func("sever/tests/test_recovery_architecture.py", "test_recovery_does_not_call_control_plane_reconcile_or_system_actions",
    "Recovery không gọi control plane actions.", "simple", 228, 240)
add_test_func("sever/tests/test_recovery_architecture.py", "test_recovery_runtime_worker_uses_shared_audit_and_validates_requeue_payloads",
    "Recovery worker dùng shared audit.", "moderate", 243, 291)
add_test_class("sever/tests/test_recovery_architecture.py", "_ParentAnnotator",
    "AST visitor gắn parent reference.", "simple", 41, 46)

# ── File: sever/tests/test_run_script.py ──
reg_file("sever/tests/test_run_script.py", "file", "test_run_script.py",
    "Tests kiểm tra run.sh script — backend stack mode, venv bootstrap, dependencies.",
    ["test", "script", "build-system"], "simple")
add_test_func("sever/tests/test_run_script.py", "test_run_script_starts_backend_stack_mode",
    "run.sh start stack mode.", "simple", 9, 13)
add_test_func("sever/tests/test_run_script.py", "test_run_script_bootstraps_backend_python_environment",
    "run.sh bootstrap Python env.", "simple", 16, 23)
add_test_func("sever/tests/test_run_script.py", "test_run_script_backend_environment_includes_stt_and_api_dependencies",
    "run.sh có dependencies.", "simple", 33, 57)

# ── File: sever/tests/test_state_authority_architecture.py ──
reg_file("sever/tests/test_state_authority_architecture.py", "file", "test_state_authority_architecture.py",
    "Architectural tests cho state authority — Redis mutation ownership mapping.",
    ["test", "architecture", "state-authority", "constitution"], "moderate")
add_test_func("sever/tests/test_state_authority_architecture.py", "test_direct_redis_mutation_sites_are_explicit_authority_owners",
    "Redis mutation sites khai báo owner rõ ràng.", "complex", 189, 207)
add_test_class("sever/tests/test_state_authority_architecture.py", "_ParentAnnotator",
    "AST visitor gắn parent reference.", "simple", 127, 132)

# ── File: sever/tests/test_tts_video_alignment.py ──
reg_file("sever/tests/test_tts_video_alignment.py", "file", "test_tts_video_alignment.py",
    "811 dòng — property-based tests với Hypothesis cho TTS-video alignment bug. Overlay pipeline fix validation.",
    ["test", "tts", "video", "alignment", "hypothesis"], "complex")
add_test_class("sever/tests/test_tts_video_alignment.py", "TestBugConditionTTSAlignment",
    "Property tests xác nhận bug cumulative drift khi TTS duration != source window.", "complex", 212, 325)
add_test_class("sever/tests/test_tts_video_alignment.py", "TestOverlayPipelineAlignment",
    "Property tests xác nhận overlay pipeline fix bug alignment.", "moderate", 361, 428)
add_test_class("sever/tests/test_tts_video_alignment.py", "TestOverlayPreservationProperties",
    "Property tests xác nhận overlay pipeline giữ nguyên total duration và timeline order.", "moderate", 619, 670)
add_test_class("sever/tests/test_tts_video_alignment.py", "TestPreservationProperties",
    "Property tests xác nhận preservation properties (gap, subtitle, no-speech, order).", "moderate", 673, 812)
add_test_func("sever/tests/test_tts_video_alignment.py", "simulate_current_pipeline",
    "Simulate current pipeline render logic (cut + speed_ratio + concat).", "moderate", 57, 110)
add_test_func("sever/tests/test_tts_video_alignment.py", "simulate_overlay_pipeline",
    "Simulate overlay pipeline render logic (no cut, video kept original duration).", "moderate", 333, 353)
add_test_func("sever/tests/test_tts_video_alignment.py", "simulate_subtitle_pipeline",
    "Simulate subtitle content pipeline — text passes through unchanged.", "simple", 541, 553)

# Data classes as simple nodes
for dc_name, dc_desc in [
    ("SpeechSegment", "Speech segment với abs position và TTS duration."),
    ("RenderResult", "Kết quả render simulation."),
    ("SubtitleSegment", "Segment với subtitle text."),
]:
    reg_class(f"sever/tests/test_tts_video_alignment.py", dc_name, dc_desc, ["test", "data-model", "dataclass"], "simple", 0, 0)

# ── contains edges for all func/class nodes ──
for node_id, node_data in b31_all.get("func_nodes", {}).items():
    fpath = node_data["filePath"]
    # contains edge
    b31_edges_list.append(edge(f"file:{fpath}", node_id, "contains", 1.0))
    # exports edge (all test functions/classes are exported in Python)
    b31_edges_list.append(edge(f"file:{fpath}", node_id, "exports", 0.8))

# ── structural edges ──
b31_edges_list.append(edge("config:Fontend/tailwind.config.js", "file:Fontend/src/index.css", "configures", 0.6))
b31_edges_list.append(edge("config:Fontend/vite.config.ts", "file:Fontend/src/index.css", "configures", 0.5))
b31_edges_list.append(edge("config:Fontend/vitest.config.ts", "file:Fontend/src/index.css", "configures", 0.5))
b31_edges_list.append(edge("document:sever/CLAUDE.md", "file:sever/services/metadata_service.py", "documents", 0.5))
b31_edges_list.append(edge("document:sever/CLAUDE.md", "file:sever/tests/test_tts_video_alignment.py", "documents", 0.5))
b31_edges_list.append(edge("document:sever/CLAUDE.md", "file:sever/core/redis_utils.py", "documents", 0.5))

# ── Now split batch 31 into parts ──
all_paths = sorted(b31_all["file_nodes"].keys())
node_count = len(b31_all["file_nodes"]) + len(b31_all.get("func_nodes", {}))
edge_count = len(b31_edges_list)

parts_needed = max((node_count + 59) // 60, (edge_count + 119) // 120)
parts_needed = max(1, parts_needed)
print(f"  batch-31: {node_count} nodes, {edge_count} edges -> {parts_needed} parts")

chunk_size = (len(all_paths) + parts_needed - 1) // parts_needed
for pi in range(parts_needed):
    part_paths = all_paths[pi * chunk_size : (pi + 1) * chunk_size]
    part_nodes = []
    part_nodes_ids = set()

    for p in part_paths:
        part_nodes.append(b31_all["file_nodes"][p])
        part_nodes_ids.add(f"file:{p}")

    for nid, nd in b31_all.get("func_nodes", {}).items():
        if nd["filePath"] in part_paths:
            part_nodes.append(nd)
            part_nodes_ids.add(nid)

    part_edges = []
    for e in b31_edges_list:
        src_path = e["source"].split(":", 1)[1] if e["source"].startswith("file:") else None
        # Include edge if source is in this part
        if e["source"] in part_nodes_ids:
            part_edges.append(e)
        elif src_path and src_path in part_paths:
            part_edges.append(e)

    fname = f"batch-31-part-{pi+1}.json" if parts_needed > 1 else "batch-31.json"
    with open(OUT_DIR / fname, "w") as f:
        json.dump({"nodes": part_nodes, "edges": part_edges}, f, indent=2)
    print(f"  -> {fname}: {len(part_nodes)} nodes, {len(part_edges)} edges")


# ═══════════════════════════════════════════════════════
# BATCH 32: 5 python files
# ═══════════════════════════════════════════════════════
b32_nodes = []
b32_edges = []

# ── File: sever/tests/test_worker_architecture.py ──
b32_nodes.append(file_node("sever/tests/test_worker_architecture.py", "file", "test_worker_architecture.py",
    "361 dòng — architectural tests cho workers. Responsibility matrix, import restrictions, reader helpers.",
    ["test", "architecture", "workers", "constitution"], "complex"))
add_test_class = lambda path, name, summary, tags, complexity, start, end: (
    b32_nodes.append(class_node(path, name, summary, tags, complexity, start, end))
)

# Key functions for test_worker_architecture
worker_tests = [
    ("test_worker_responsibility_matrix_covers_current_worker_files", "Responsibility matrix bao phủ worker files.", 212, 219, "simple"),
    ("test_business_workers_do_not_import_supervisory_or_control_plane_owners", "Workers không import supervisory/control.", 222, 239, "moderate"),
    ("test_business_workers_do_not_call_supervisory_or_control_actions", "Workers không gọi control actions.", 242, 253, "moderate"),
    ("test_workers_do_not_import_api_route_or_query_service_layers", "Workers không import API layers.", 256, 270, "moderate"),
    ("test_watcher_worker_creates_pipeline_jobs_through_blackboard_owner", "Watcher worker tạo job qua blackboard.", 273, 292, "moderate"),
    ("test_stt_worker_reader_helpers_do_not_keep_local_redis_aliases", "STT reader helpers không giữ local redis.", 296, 311, "simple"),
    ("test_worker_hash_decoders_have_explicit_reader_coverage", "Worker hash decoders có reader coverage.", 332, 361, "moderate"),
]
for fn, desc, start, end, compl in worker_tests:
    n = func_node("sever/tests/test_worker_architecture.py", fn, desc, ["test", "architecture", "worker"], compl, start, end)
    b32_nodes.append(n)
    b32_edges.append(edge(f"file:sever/tests/test_worker_architecture.py", n["id"], "contains", 1.0))
    b32_edges.append(edge(f"file:sever/tests/test_worker_architecture.py", n["id"], "exports", 0.8))

# ── File: sever/upload_queue/__init__.py ──
b32_nodes.append(file_node("sever/upload_queue/__init__.py", "file", "__init__.py",
    "Package init upload queue consumer.",
    ["package", "init", "upload-queue"], "simple"))

# ── File: sever/workers/__init__.py ──
b32_nodes.append(file_node("sever/workers/__init__.py", "file", "__init__.py",
    "Package init stage workers — một worker mỗi pipeline stage.",
    ["package", "init", "workers"], "simple"))

# ── File: sever/workers/downloader/__init__.py ──
b32_nodes.append(file_node("sever/workers/downloader/__init__.py", "file", "__init__.py",
    "Package init downloader worker (empty).",
    ["package", "init", "downloader"], "simple"))

# ── File: sever/workers/downloader/strategies/__init__.py ──
b32_nodes.append(file_node("sever/workers/downloader/strategies/__init__.py", "file", "__init__.py",
    "Package init download strategies (empty).",
    ["package", "init", "download-strategies"], "simple"))

with open(OUT_DIR / "batch-32.json", "w") as f:
    json.dump({"nodes": b32_nodes, "edges": b32_edges}, f, indent=2)
print(f"batch-32.json: {len(b32_nodes)} nodes, {len(b32_edges)} edges")

print("\nDone. All batch files written.")
