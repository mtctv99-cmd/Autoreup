import json
import os

ua_dir = 'C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything'
intermediate_dir = os.path.join(ua_dir, 'intermediate')

# ----------------- BATCH 23 -----------------
batch_23 = {
    'nodes': [
        {
            'id': 'document:.agents/teamwork_preview_explorer_core_3/BRIEFING.md',
            'type': 'document',
            'name': 'BRIEFING.md',
            'filePath': '.agents/teamwork_preview_explorer_core_3/BRIEFING.md',
            'summary': 'Tài liệu tóm tắt nhiệm vụ (briefing) của explorer agent chịu trách nhiệm khảo sát, đánh giá mã nguồn và phát hiện lỗi logic trong thư mục sever/core/.',
            'tags': ['documentation', 'task-briefing', 'agent', 'code-review'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_core_3/ORIGINAL_REQUEST.md',
            'type': 'document',
            'name': 'ORIGINAL_REQUEST.md',
            'filePath': '.agents/teamwork_preview_explorer_core_3/ORIGINAL_REQUEST.md',
            'summary': 'Yêu cầu nhiệm vụ ban đầu gửi cho explorer agent về việc rà soát toàn diện state management, blackboard client và worker runtime của sever/core/.',
            'tags': ['documentation', 'requirements', 'agent', 'task-prompt'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_core_3/README.md',
            'type': 'document',
            'name': 'README.md',
            'filePath': '.agents/teamwork_preview_explorer_core_3/README.md',
            'summary': 'Tài liệu giới thiệu không gian làm việc của Explorer 3 cho Milestone 2 trong quá trình review module sever/core/.',
            'tags': ['documentation', 'workspace', 'overview'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_core_3/handoff.md',
            'type': 'document',
            'name': 'handoff.md',
            'filePath': '.agents/teamwork_preview_explorer_core_3/handoff.md',
            'summary': 'Báo cáo bàn giao chi tiết các phát hiện về bug, race condition, vấn đề hiệu năng và nợ kỹ thuật trong các thành phần cốt lõi của sever/core/.',
            'tags': ['documentation', 'audit-report', 'bug-report', 'code-review'],
            'complexity': 'complex'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_core_3/progress.md',
            'type': 'document',
            'name': 'progress.md',
            'filePath': '.agents/teamwork_preview_explorer_core_3/progress.md',
            'summary': 'Bản ghi tiến độ thực hiện các bước kiểm tra mã nguồn và tổng hợp báo cáo handoff của explorer agent.',
            'tags': ['documentation', 'progress-tracking', 'agent'],
            'complexity': 'simple'
        }
    ],
    'edges': [
        {
            'source': 'document:.agents/teamwork_preview_explorer_core_3/BRIEFING.md',
            'target': 'document:.agents/teamwork_preview_explorer_core_3/ORIGINAL_REQUEST.md',
            'type': 'depends_on',
            'direction': 'forward',
            'weight': 0.6
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_core_3/handoff.md',
            'target': 'document:.agents/teamwork_preview_explorer_core_3/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_core_3/progress.md',
            'target': 'document:.agents/teamwork_preview_explorer_core_3/handoff.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_core_3/README.md',
            'target': 'document:.agents/teamwork_preview_explorer_core_3/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        }
    ]
}

# ----------------- BATCH 24 -----------------
batch_24 = {
    'nodes': [
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_1/BRIEFING.md',
            'type': 'document',
            'name': 'BRIEFING.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_1/BRIEFING.md',
            'summary': 'Tài liệu briefing chỉ đạo nhiệm vụ cho explorer agent 1 thực hiện rà soát các worker xử lý hàng đợi, adapter và runtime của hệ thống.',
            'tags': ['documentation', 'task-briefing', 'agent', 'workers'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_1/ORIGINAL_REQUEST.md',
            'type': 'document',
            'name': 'ORIGINAL_REQUEST.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_1/ORIGINAL_REQUEST.md',
            'summary': 'Yêu cầu nhiệm vụ ban đầu yêu cầu đánh giá toàn diện mã nguồn sever/workers/, sever/adapters_*.py và sever/runtime.py cho explorer 1.',
            'tags': ['documentation', 'requirements', 'agent', 'task-prompt'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_1/README.md',
            'type': 'document',
            'name': 'README.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_1/README.md',
            'summary': 'Tài liệu mô tả không gian làm việc của Explorer Workers 1 phục vụ Milestone 4 đánh giá các worker và adapter.',
            'tags': ['documentation', 'workspace', 'overview'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_1/handoff.md',
            'type': 'document',
            'name': 'handoff.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_1/handoff.md',
            'summary': 'Báo cáo bàn giao phân tích chuyên sâu các lỗi logic, race condition và nợ kỹ thuật trong các worker và adapter của pipeline.',
            'tags': ['documentation', 'audit-report', 'bug-report', 'workers'],
            'complexity': 'complex'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_1/progress.md',
            'type': 'document',
            'name': 'progress.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_1/progress.md',
            'summary': 'Bản ghi tiến độ khảo sát các worker, adapter và biên soạn báo cáo handoff của explorer agent 1.',
            'tags': ['documentation', 'progress-tracking', 'agent'],
            'complexity': 'simple'
        }
    ],
    'edges': [
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_1/BRIEFING.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_1/ORIGINAL_REQUEST.md',
            'type': 'depends_on',
            'direction': 'forward',
            'weight': 0.6
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_1/handoff.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_1/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_1/progress.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_1/handoff.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_1/README.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_1/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        }
    ]
}

# ----------------- BATCH 25 -----------------
batch_25 = {
    'nodes': [
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_2/BRIEFING.md',
            'type': 'document',
            'name': 'BRIEFING.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_2/BRIEFING.md',
            'summary': 'Tài liệu nhiệm vụ của explorer agent 2 tập trung điều tra bug, rò rỉ tài nguyên, race condition và tính tương thích Redis trong worker và adapter.',
            'tags': ['documentation', 'task-briefing', 'agent', 'workers'],
            'complexity': 'moderate'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_2/ORIGINAL_REQUEST.md',
            'type': 'document',
            'name': 'ORIGINAL_REQUEST.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_2/ORIGINAL_REQUEST.md',
            'summary': 'Yêu cầu gốc giao phó việc khảo sát toàn diện các worker xử lý hàng đợi và runtime cho explorer agent 2.',
            'tags': ['documentation', 'requirements', 'agent', 'task-prompt'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_2/README.md',
            'type': 'document',
            'name': 'README.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_2/README.md',
            'summary': 'Tài liệu giới thiệu không gian làm việc của Explorer Workers 2 phục vụ đợt rà soát Milestone 4.',
            'tags': ['documentation', 'workspace', 'overview'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_2/handoff.md',
            'type': 'document',
            'name': 'handoff.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_2/handoff.md',
            'summary': 'Báo cáo bàn giao đánh giá chi tiết các vấn đề logic, quản lý tiến trình ffmpeg, xử lý ngoại lệ và rò rỉ bộ nhớ trong workers và adapters.',
            'tags': ['documentation', 'audit-report', 'bug-report', 'workers'],
            'complexity': 'complex'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_2/progress.md',
            'type': 'document',
            'name': 'progress.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_2/progress.md',
            'summary': 'Nhật ký theo dõi tiến trình điều tra mã nguồn và tổng hợp báo cáo handoff của explorer agent 2.',
            'tags': ['documentation', 'progress-tracking', 'agent'],
            'complexity': 'simple'
        }
    ],
    'edges': [
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_2/BRIEFING.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_2/ORIGINAL_REQUEST.md',
            'type': 'depends_on',
            'direction': 'forward',
            'weight': 0.6
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_2/handoff.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_2/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_2/progress.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_2/handoff.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_2/README.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_2/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        }
    ]
}

# ----------------- BATCH 26 -----------------
batch_26 = {
    'nodes': [
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_3/BRIEFING.md',
            'type': 'document',
            'name': 'BRIEFING.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_3/BRIEFING.md',
            'summary': 'Tài liệu định hướng nhiệm vụ điều tra độc lập mã nguồn workers, adapters và runtime cho explorer agent 3.',
            'tags': ['documentation', 'task-briefing', 'agent', 'workers'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_3/ORIGINAL_REQUEST.md',
            'type': 'document',
            'name': 'ORIGINAL_REQUEST.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_3/ORIGINAL_REQUEST.md',
            'summary': 'Yêu cầu nhiệm vụ gốc đối với explorer 3 nhằm phát hiện các sai sót logic và vi phạm quy chuẩn pipeline trong sever/workers/.',
            'tags': ['documentation', 'requirements', 'agent', 'task-prompt'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_3/README.md',
            'type': 'document',
            'name': 'README.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_3/README.md',
            'summary': 'Tài liệu chỉ dẫn không gian làm việc của Explorer Workers 3 phục vụ kiểm tra hệ thống worker.',
            'tags': ['documentation', 'workspace', 'overview'],
            'complexity': 'simple'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_3/handoff.md',
            'type': 'document',
            'name': 'handoff.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_3/handoff.md',
            'summary': 'Báo cáo bàn giao các quan sát thực tế và phân loại lỗi trong các module worker, adapter và runtime của backend.',
            'tags': ['documentation', 'audit-report', 'bug-report', 'workers'],
            'complexity': 'complex'
        },
        {
            'id': 'document:.agents/teamwork_preview_explorer_workers_3/progress.md',
            'type': 'document',
            'name': 'progress.md',
            'filePath': '.agents/teamwork_preview_explorer_workers_3/progress.md',
            'summary': 'Ghi nhận các bước thực hiện từ phân tích mã nguồn đến ghi nhận phát hiện vào handoff.md của explorer 3.',
            'tags': ['documentation', 'progress-tracking', 'agent'],
            'complexity': 'simple'
        }
    ],
    'edges': [
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_3/BRIEFING.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_3/ORIGINAL_REQUEST.md',
            'type': 'depends_on',
            'direction': 'forward',
            'weight': 0.6
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_3/handoff.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_3/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_3/progress.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_3/handoff.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:.agents/teamwork_preview_explorer_workers_3/README.md',
            'target': 'document:.agents/teamwork_preview_explorer_workers_3/BRIEFING.md',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        }
    ]
}

# ----------------- BATCH 27 -----------------
batch_27 = {
    'nodes': [
        {
            'id': 'config:.env.example',
            'type': 'config',
            'name': '.env.example',
            'filePath': '.env.example',
            'summary': 'Tập tin cấu hình mẫu định nghĩa các biến môi trường cho Redis và dịch vụ phân tích Amplitude.',
            'tags': ['configuration', 'environment', 'redis', 'analytics'],
            'complexity': 'simple'
        },
        {
            'id': 'document:AGENTS.md',
            'type': 'document',
            'name': 'AGENTS.md',
            'filePath': 'AGENTS.md',
            'summary': 'Tài liệu hướng dẫn dành cho AI agent, định nghĩa quy chuẩn lệnh dev, cấu trúc repo, bất biến pipeline và lưu ý môi trường.',
            'tags': ['documentation', 'development', 'guidelines', 'entry-point'],
            'complexity': 'moderate'
        },
        {
            'id': 'document:ARCHITECTURE.md',
            'type': 'document',
            'name': 'ARCHITECTURE.md',
            'filePath': 'ARCHITECTURE.md',
            'summary': 'Tài liệu kiến trúc tổng thể của sever-v2, mô tả miền nghiệp vụ xử lý media, triết lý overlay-only, 3 cấp độ state và thiết kế modular.',
            'tags': ['documentation', 'architecture', 'overview', 'system-design'],
            'complexity': 'complex'
        },
        {
            'id': 'document:CLAUDE.md',
            'type': 'document',
            'name': 'CLAUDE.md',
            'filePath': 'CLAUDE.md',
            'summary': 'Tài liệu hướng dẫn phát triển cho Claude Code, quy định các lệnh chạy stack, backend, frontend và nguyên tắc code.',
            'tags': ['documentation', 'development', 'claude-code', 'guidelines'],
            'complexity': 'moderate'
        },
        {
            'id': 'document:DEPENDENCY_MAP.md',
            'type': 'document',
            'name': 'DEPENDENCY_MAP.md',
            'filePath': 'DEPENDENCY_MAP.md',
            'summary': 'Bản đồ phụ thuộc và luồng logic toàn diện của sever/, chi tiết hóa các tầng kiến trúc và quan hệ import giữa các module.',
            'tags': ['documentation', 'architecture', 'dependency-map', 'code-structure'],
            'complexity': 'complex'
        },
        {
            'id': 'document:REFACTOR_PIPELINE_SPEC.md',
            'type': 'document',
            'name': 'REFACTOR_PIPELINE_SPEC.md',
            'filePath': 'REFACTOR_PIPELINE_SPEC.md',
            'summary': 'Đặc tả kỹ thuật và danh sách công việc tái cấu trúc pipeline xử lý video/audio theo các trụ cột tối ưu ffmpeg filtergraph và concat copy.',
            'tags': ['documentation', 'specification', 'refactor', 'video-pipeline'],
            'complexity': 'moderate'
        },
        {
            'id': 'file:dev_workers_terminal.sh',
            'type': 'file',
            'name': 'dev_workers_terminal.sh',
            'filePath': 'dev_workers_terminal.sh',
            'summary': 'Script shell khởi chạy pipeline workers và control workers trong các cửa sổ terminal riêng biệt phục vụ giám sát trực quan.',
            'tags': ['script', 'shell', 'workers', 'dev-tool'],
            'complexity': 'moderate'
        },
        {
            'id': 'function:dev_workers_terminal.sh:_launch_one',
            'type': 'function',
            'name': '_launch_one',
            'filePath': 'dev_workers_terminal.sh',
            'lineRange': [88, 121],
            'summary': 'Hàm shell khởi tạo một cửa sổ terminal (gnome-terminal, konsole, xfce4-terminal, xterm) để chạy một tiến trình worker cụ thể.',
            'tags': ['shell', 'process', 'terminal', 'utility'],
            'complexity': 'moderate'
        },
        {
            'id': 'service:docker-compose.yml',
            'type': 'service',
            'name': 'docker-compose.yml',
            'filePath': 'docker-compose.yml',
            'summary': 'Cấu hình Docker Compose để triển khai ứng dụng frontend sever-frontend trên cổng 15173 với cơ chế kiểm tra healthcheck.',
            'tags': ['orchestration', 'infrastructure', 'containerization', 'docker-compose'],
            'complexity': 'simple'
        },
        {
            'id': 'file:run.sh',
            'type': 'file',
            'name': 'run.sh',
            'filePath': 'run.sh',
            'summary': 'Script bash chính khởi động toàn bộ hệ thống phát triển cục bộ bao gồm Redis, backend FastAPI, workers và frontend Vite.',
            'tags': ['script', 'entry-point', 'shell', 'dev-environment'],
            'complexity': 'complex'
        },
        {
            'id': 'function:run.sh:_ensure_redis',
            'type': 'function',
            'name': '_ensure_redis',
            'filePath': 'run.sh',
            'lineRange': [62, 82],
            'summary': 'Kiểm tra Redis đang chạy qua redis-cli hoặc kết nối TCP, tự động khởi động redis-server ngầm nếu chưa hoạt động.',
            'tags': ['shell', 'redis', 'service-check', 'utility'],
            'complexity': 'moderate'
        },
        {
            'id': 'function:run.sh:_kill_port',
            'type': 'function',
            'name': '_kill_port',
            'filePath': 'run.sh',
            'lineRange': [144, 157],
            'summary': 'Tìm kiếm tiến trình đang chiếm dụng cổng mạng qua lsof và giải phóng cổng bằng tín hiệu SIGTERM hoặc SIGKILL.',
            'tags': ['shell', 'process', 'port', 'cleanup'],
            'complexity': 'simple'
        },
        {
            'id': 'function:run.sh:orphan_cleanup',
            'type': 'function',
            'name': 'orphan_cleanup',
            'filePath': 'run.sh',
            'lineRange': [177, 199],
            'summary': 'Dọn dẹp các cửa sổ terminal cũ và tiến trình worker bị mồ côi (orphan) trước khi khởi động phiên làm việc mới.',
            'tags': ['shell', 'cleanup', 'process-management', 'workers'],
            'complexity': 'moderate'
        },
        {
            'id': 'function:run.sh:cleanup',
            'type': 'function',
            'name': 'cleanup',
            'filePath': 'run.sh',
            'lineRange': [205, 242],
            'summary': 'Trap handler dọn dẹp các tiến trình backend, frontend và worker cùng các cửa sổ terminal khi script run.sh kết thúc.',
            'tags': ['shell', 'trap', 'cleanup', 'shutdown'],
            'complexity': 'moderate'
        },
        {
            'id': 'function:run.sh:_wait_for_backend',
            'type': 'function',
            'name': '_wait_for_backend',
            'filePath': 'run.sh',
            'lineRange': [246, 269],
            'summary': 'Thực hiện thăm dò HTTP lặp lại cho đến khi backend FastAPI sẵn sàng phản hồi trên cổng được cấu hình.',
            'tags': ['shell', 'healthcheck', 'polling', 'backend'],
            'complexity': 'moderate'
        },
        {
            'id': 'document:sever-deep-audit-report.md',
            'type': 'document',
            'name': 'sever-deep-audit-report.md',
            'filePath': 'sever-deep-audit-report.md',
            'summary': 'Báo cáo đánh giá bảo mật và chất lượng mã nguồn toàn diện của sever-v2, liệt kê 67 phát hiện từ mức Critical đến Low.',
            'tags': ['documentation', 'security-audit', 'code-quality', 'bug-report'],
            'complexity': 'moderate'
        }
    ],
    'edges': [
        {
            'source': 'file:dev_workers_terminal.sh',
            'target': 'function:dev_workers_terminal.sh:_launch_one',
            'type': 'contains',
            'direction': 'forward',
            'weight': 1.0
        },
        {
            'source': 'file:run.sh',
            'target': 'function:run.sh:_ensure_redis',
            'type': 'contains',
            'direction': 'forward',
            'weight': 1.0
        },
        {
            'source': 'file:run.sh',
            'target': 'function:run.sh:_kill_port',
            'type': 'contains',
            'direction': 'forward',
            'weight': 1.0
        },
        {
            'source': 'file:run.sh',
            'target': 'function:run.sh:orphan_cleanup',
            'type': 'contains',
            'direction': 'forward',
            'weight': 1.0
        },
        {
            'source': 'file:run.sh',
            'target': 'function:run.sh:cleanup',
            'type': 'contains',
            'direction': 'forward',
            'weight': 1.0
        },
        {
            'source': 'file:run.sh',
            'target': 'function:run.sh:_wait_for_backend',
            'type': 'contains',
            'direction': 'forward',
            'weight': 1.0
        },
        {
            'source': 'config:.env.example',
            'target': 'file:run.sh',
            'type': 'configures',
            'direction': 'forward',
            'weight': 0.6
        },
        {
            'source': 'file:dev_workers_terminal.sh',
            'target': 'file:run.sh',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:AGENTS.md',
            'target': 'file:run.sh',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:CLAUDE.md',
            'target': 'file:run.sh',
            'type': 'documents',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:ARCHITECTURE.md',
            'target': 'document:DEPENDENCY_MAP.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:REFACTOR_PIPELINE_SPEC.md',
            'target': 'document:ARCHITECTURE.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        },
        {
            'source': 'document:sever-deep-audit-report.md',
            'target': 'document:ARCHITECTURE.md',
            'type': 'related',
            'direction': 'forward',
            'weight': 0.5
        }
    ]
}

batches_data = {
    23: batch_23,
    24: batch_24,
    25: batch_25,
    26: batch_26,
    27: batch_27
}

allowed_node_types = {'file', 'function', 'class', 'config', 'document', 'service', 'table', 'endpoint', 'pipeline', 'schema', 'resource'}
allowed_edge_types = {'contains', 'imports', 'calls', 'inherits', 'implements', 'exports', 'depends_on', 'tested_by', 'configures', 'documents', 'deploys', 'migrates', 'triggers', 'defines_schema', 'serves', 'provisions', 'routes', 'related'}

for b_idx, data in batches_data.items():
    nodes = data['nodes']
    edges = data['edges']
    node_ids = {n['id'] for n in nodes}
    
    print(f'Validating batch {b_idx}: {len(nodes)} nodes, {len(edges)} edges')
    
    if len(node_ids) != len(nodes):
        raise ValueError(f'Batch {b_idx} has duplicate node IDs!')
        
    for n in nodes:
        assert n['type'] in allowed_node_types, f'Invalid node type: {n["type"]}'
        assert n['summary'].strip(), f'Empty summary in {n["id"]}'
        assert len(n['tags']) >= 3, f'Fewer than 3 tags in {n["id"]}'
        assert n['complexity'] in {'simple', 'moderate', 'complex'}, f'Invalid complexity in {n["id"]}'
        if n['type'] in {'file', 'config', 'document', 'service', 'pipeline', 'schema', 'resource'}:
            assert 'filePath' in n, f'Missing filePath in {n["id"]}'
        if n['type'] in {'function', 'class'}:
            assert 'lineRange' in n, f'Missing lineRange in {n["id"]}'
            
    for e in edges:
        assert e['type'] in allowed_edge_types, f'Invalid edge type: {e["type"]}'
        assert e['direction'] == 'forward', f'Invalid direction: {e["direction"]}'
        assert e['source'] in node_ids, f'Source not in batch nodes: {e["source"]}'
        assert e['target'] in node_ids, f'Target not in batch nodes: {e["target"]}'
        assert e['source'] != e['target'], f'Self loop edge in {e}'

    assert len(nodes) <= 60
    assert len(edges) <= 120
    
    out_file = os.path.join(intermediate_dir, f'batch-{b_idx}.json')
    with open(out_file, 'w', encoding='utf-8') as out_f:
        json.dump(data, out_f, indent=2, ensure_ascii=False)
    print(f'Wrote {out_file} successfully!')
