import json

# Load actual line numbers from extract results
with open('C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/tmp/ua-file-extract-results-30.json', 'r', encoding='utf-8') as f:
    extract_data = json.load(f)

res_by_path = {r['path']: r for r in extract_data['results']}

def get_fn_range(path, fn_name):
    r = res_by_path.get(path, {})
    for fn in r.get('functions', []):
        if fn['name'] == fn_name:
            return [fn['startLine'], fn['endLine']]
    return None

def get_cls_range(path, cls_name):
    r = res_by_path.get(path, {})
    for cls in r.get('classes', []):
        if cls['name'] == cls_name:
            return [cls['startLine'], cls['endLine']]
    return None

nodes = [
    {
        'id': 'file:sever/telemetry/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/telemetry/__init__.py',
        'summary': 'Tệp khởi tạo package telemetry phục vụ thu thập và đo kiểm số liệu vận hành hệ thống.',
        'tags': ['barrel', 'telemetry', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/tests/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/tests/__init__.py',
        'summary': 'Tệp khởi tạo package kiểm thử cho toàn bộ test suite của backend sever.',
        'tags': ['barrel', 'test', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/tests/test_api_architecture.py',
        'type': 'file',
        'name': 'test_api_architecture.py',
        'filePath': 'sever/tests/test_api_architecture.py',
        'summary': 'Kiểm thử kiến trúc tầng API qua phân tích AST nhằm kiểm soát chặt chẽ ranh giới module, cấm gọi trực tiếp orchestration hoặc ghi đè Redis.',
        'tags': ['test', 'architecture', 'ast-analysis', 'api-boundary'],
        'complexity': 'complex'
    },
    {
        'id': 'function:sever/tests/test_api_architecture.py:test_api_routes_do_not_import_recovery_or_control_reconciler_orchestrators',
        'type': 'function',
        'name': 'test_api_routes_do_not_import_recovery_or_control_reconciler_orchestrators',
        'filePath': 'sever/tests/test_api_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_api_architecture.py', 'test_api_routes_do_not_import_recovery_or_control_reconciler_orchestrators'),
        'summary': 'Kiểm tra AST để đảm bảo các route API không import trực tiếp các module recovery hoặc control reconciler.',
        'tags': ['test', 'ast-analysis', 'architecture-rule'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_api_architecture.py:test_api_route_handlers_do_not_mutate_redis_directly',
        'type': 'function',
        'name': 'test_api_route_handlers_do_not_mutate_redis_directly',
        'filePath': 'sever/tests/test_api_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_api_architecture.py', 'test_api_route_handlers_do_not_mutate_redis_directly'),
        'summary': 'Xác thực các hàm xử lý endpoint trong router không gọi các phương thức ghi đè Redis trực tiếp.',
        'tags': ['test', 'ast-analysis', 'redis', 'api-boundary'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_api_architecture.py:test_api_runtime_query_service_does_not_own_action_writes',
        'type': 'function',
        'name': 'test_api_runtime_query_service_does_not_own_action_writes',
        'filePath': 'sever/tests/test_api_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_api_architecture.py', 'test_api_runtime_query_service_does_not_own_action_writes'),
        'summary': 'Đảm bảo dịch vụ truy vấn runtime query chỉ phục vụ đọc dữ liệu và không sở hữu các phương thức ghi trạng thái.',
        'tags': ['test', 'ast-analysis', 'cqrs', 'api-architecture'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_config_architecture.py',
        'type': 'file',
        'name': 'test_config_architecture.py',
        'filePath': 'sever/tests/test_config_architecture.py',
        'summary': 'Kiểm thử cấu trúc cấu hình và biến môi trường, đảm bảo mọi truy cập cấu hình đều qua config authority chuyên trách.',
        'tags': ['test', 'architecture', 'config', 'ast-analysis'],
        'complexity': 'complex'
    },
    {
        'id': 'function:sever/tests/test_config_architecture.py:test_environment_reads_stay_behind_config_authority',
        'type': 'function',
        'name': 'test_environment_reads_stay_behind_config_authority',
        'filePath': 'sever/tests/test_config_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_config_architecture.py', 'test_environment_reads_stay_behind_config_authority'),
        'summary': 'Quét AST toàn bộ dự án để đảm bảo các lệnh os.getenv hoặc os.environ chỉ được gọi bên trong các module quản trị cấu hình.',
        'tags': ['test', 'config-authority', 'ast-analysis'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_config_architecture.py:test_environment_mutations_are_narrow_declared_compatibility_exceptions',
        'type': 'function',
        'name': 'test_environment_mutations_are_narrow_declared_compatibility_exceptions',
        'filePath': 'sever/tests/test_config_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_config_architecture.py', 'test_environment_mutations_are_narrow_declared_compatibility_exceptions'),
        'summary': 'Giới hạn các vị trí ghi đè biến môi trường runtime trong danh sách ngoại lệ tương thích hẹp đã khai báo trước.',
        'tags': ['test', 'config-authority', 'environment'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_config_architecture.py:test_runtime_execution_state_key_patterns_stay_behind_declared_owners',
        'type': 'function',
        'name': 'test_runtime_execution_state_key_patterns_stay_behind_declared_owners',
        'filePath': 'sever/tests/test_config_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_config_architecture.py', 'test_runtime_execution_state_key_patterns_stay_behind_declared_owners'),
        'summary': 'Kiểm tra quy ước đặt tên và quyền sở hữu các key lưu trữ trạng thái thực thi runtime trong Redis.',
        'tags': ['test', 'redis', 'state-ownership'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_metadata_service.py',
        'type': 'file',
        'name': 'test_metadata_service.py',
        'filePath': 'sever/tests/test_metadata_service.py',
        'summary': 'Kiểm thử đơn vị trích xuất metadata video Bilibili, kiểm tra trích xuất BVID và gọi API public view.',
        'tags': ['test', 'unit-test', 'metadata', 'bilibili'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_metadata_service.py:test_extract_bvid_from_bilibili_url',
        'type': 'function',
        'name': 'test_extract_bvid_from_bilibili_url',
        'filePath': 'sever/tests/test_metadata_service.py',
        'lineRange': get_fn_range('sever/tests/test_metadata_service.py', 'test_extract_bvid_from_bilibili_url'),
        'summary': 'Kiểm tra hàm trích xuất mã định danh BVID từ các định dạng URL Bilibili khác nhau.',
        'tags': ['test', 'unit-test', 'regex', 'bilibili'],
        'complexity': 'simple'
    },
    {
        'id': 'function:sever/tests/test_metadata_service.py:test_try_bilibili_api_uses_public_view_endpoint',
        'type': 'function',
        'name': 'test_try_bilibili_api_uses_public_view_endpoint',
        'filePath': 'sever/tests/test_metadata_service.py',
        'lineRange': get_fn_range('sever/tests/test_metadata_service.py', 'test_try_bilibili_api_uses_public_view_endpoint'),
        'summary': 'Kiểm thử gọi API Bilibili view công khai với mock dữ liệu phản hồi JSON.',
        'tags': ['test', 'unit-test', 'mock', 'api-client'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_observer_architecture.py',
        'type': 'file',
        'name': 'test_observer_architecture.py',
        'filePath': 'sever/tests/test_observer_architecture.py',
        'summary': 'Kiểm thử kiến trúc observer, xác nhận module observer chỉ sử dụng kênh ghi được phê duyệt và không can thiệp recovery.',
        'tags': ['test', 'architecture', 'observer', 'boundary-check'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_observer_architecture.py:test_observer_only_uses_approved_write_channels',
        'type': 'function',
        'name': 'test_observer_only_uses_approved_write_channels',
        'filePath': 'sever/tests/test_observer_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_observer_architecture.py', 'test_observer_only_uses_approved_write_channels'),
        'summary': 'Xác thực observer chỉ ghi sự kiện qua các hàm helper blackboard và logging đã được định nghĩa.',
        'tags': ['test', 'observer', 'write-channel'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_observer_architecture.py:test_observer_does_not_import_recovery_or_control_orchestration',
        'type': 'function',
        'name': 'test_observer_does_not_import_recovery_or_control_orchestration',
        'filePath': 'sever/tests/test_observer_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_observer_architecture.py', 'test_observer_does_not_import_recovery_or_control_orchestration'),
        'summary': 'Đảm bảo module observer không phụ thuộc ngược vào recovery hoặc orchestrator điều khiển.',
        'tags': ['test', 'observer', 'dependency-rule'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_recovery_architecture.py',
        'type': 'file',
        'name': 'test_recovery_architecture.py',
        'filePath': 'sever/tests/test_recovery_architecture.py',
        'summary': 'Kiểm thử kiến trúc phục hồi lỗi (recovery), bảo vệ cơ chế requeue và audit log qua blackboard.',
        'tags': ['test', 'architecture', 'recovery', 'fault-tolerance'],
        'complexity': 'complex'
    },
    {
        'id': 'function:sever/tests/test_recovery_architecture.py:test_recovery_audit_writes_only_through_audit_helper_or_blackboard',
        'type': 'function',
        'name': 'test_recovery_audit_writes_only_through_audit_helper_or_blackboard',
        'filePath': 'sever/tests/test_recovery_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_recovery_architecture.py', 'test_recovery_audit_writes_only_through_audit_helper_or_blackboard'),
        'summary': 'Xác nhận mọi bản ghi nhật ký kiểm toán recovery đều đi qua helper audit hợp lệ.',
        'tags': ['test', 'recovery', 'audit', 'ast-check'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_recovery_architecture.py:test_recovery_requeues_only_through_validated_blackboard_helper',
        'type': 'function',
        'name': 'test_recovery_requeues_only_through_validated_blackboard_helper',
        'filePath': 'sever/tests/test_recovery_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_recovery_architecture.py', 'test_recovery_requeues_only_through_validated_blackboard_helper'),
        'summary': 'Đảm bảo tác vụ requeue thất bại chỉ được đẩy lại vào hàng đợi qua blackboard đã kiểm định.',
        'tags': ['test', 'recovery', 'queue', 'blackboard'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_run_script.py',
        'type': 'file',
        'name': 'test_run_script.py',
        'filePath': 'sever/tests/test_run_script.py',
        'summary': 'Kiểm thử kịch bản chạy run_script.sh/run_backend.sh, xác minh các chế độ stack mode và môi trường Python.',
        'tags': ['test', 'integration-test', 'runner', 'bootstrap'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_run_script.py:test_run_script_starts_backend_stack_mode',
        'type': 'function',
        'name': 'test_run_script_starts_backend_stack_mode',
        'filePath': 'sever/tests/test_run_script.py',
        'lineRange': get_fn_range('sever/tests/test_run_script.py', 'test_run_script_starts_backend_stack_mode'),
        'summary': 'Kiểm tra script khởi động kích hoạt đúng chế độ stack backend và truyền biến cấu hình chuẩn.',
        'tags': ['test', 'script-test', 'stack-mode'],
        'complexity': 'simple'
    },
    {
        'id': 'function:sever/tests/test_run_script.py:test_run_script_backend_environment_includes_stt_and_api_dependencies',
        'type': 'function',
        'name': 'test_run_script_backend_environment_includes_stt_and_api_dependencies',
        'filePath': 'sever/tests/test_run_script.py',
        'lineRange': get_fn_range('sever/tests/test_run_script.py', 'test_run_script_backend_environment_includes_stt_and_api_dependencies'),
        'summary': 'Kiểm tra môi trường Python thực thi backend có đủ các package cần thiết cho STT và FastAPI.',
        'tags': ['test', 'environment-check', 'dependencies'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/tests/test_state_authority_architecture.py',
        'type': 'file',
        'name': 'test_state_authority_architecture.py',
        'filePath': 'sever/tests/test_state_authority_architecture.py',
        'summary': 'Kiểm tra các điểm ghi dữ liệu Redis trong mã nguồn để đảm bảo tuân thủ quyền kiểm soát trạng thái.',
        'tags': ['test', 'architecture', 'state-authority', 'redis'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_state_authority_architecture.py:test_direct_redis_mutation_sites_are_explicit_authority_owners',
        'type': 'function',
        'name': 'test_direct_redis_mutation_sites_are_explicit_authority_owners',
        'filePath': 'sever/tests/test_state_authority_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_state_authority_architecture.py', 'test_direct_redis_mutation_sites_are_explicit_authority_owners'),
        'summary': 'Xác thực chỉ các lớp và hàm thuộc quyền sở hữu trạng thái được phép thực hiện ghi dữ liệu Redis.',
        'tags': ['test', 'state-authority', 'redis-mutation'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_tts_video_alignment.py',
        'type': 'file',
        'name': 'test_tts_video_alignment.py',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'summary': 'Kiểm thử mô phỏng và kiểm tra thuộc tính (Hypothesis) cho thuật toán căn chỉnh thời gian audio TTS và phụ đề video.',
        'tags': ['test', 'property-testing', 'tts', 'alignment', 'video-pipeline'],
        'complexity': 'complex'
    },
    {
        'id': 'class:sever/tests/test_tts_video_alignment.py:SpeechSegment',
        'type': 'class',
        'name': 'SpeechSegment',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'lineRange': get_cls_range('sever/tests/test_tts_video_alignment.py', 'SpeechSegment'),
        'summary': 'Cấu trúc dữ liệu đại diện cho một phân đoạn giọng nói gồm thời điểm bắt đầu, kết thúc và nội dung văn bản.',
        'tags': ['data-model', 'dataclass', 'speech', 'segment'],
        'complexity': 'simple'
    },
    {
        'id': 'class:sever/tests/test_tts_video_alignment.py:SubtitleSegment',
        'type': 'class',
        'name': 'SubtitleSegment',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'lineRange': get_cls_range('sever/tests/test_tts_video_alignment.py', 'SubtitleSegment'),
        'summary': 'Cấu trúc dữ liệu biểu diễn phân đoạn phụ đề với mốc thời gian hiển thị và chuỗi văn bản phụ đề.',
        'tags': ['data-model', 'dataclass', 'subtitle', 'segment'],
        'complexity': 'simple'
    },
    {
        'id': 'class:sever/tests/test_tts_video_alignment.py:TestBugConditionTTSAlignment',
        'type': 'class',
        'name': 'TestBugConditionTTSAlignment',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'lineRange': get_cls_range('sever/tests/test_tts_video_alignment.py', 'TestBugConditionTTSAlignment'),
        'summary': 'Lớp kiểm thử tái hiện điều kiện lỗi lệch pha (drift) giữa âm thanh TTS và hình ảnh video trong pipeline gốc.',
        'tags': ['test', 'bug-reproduction', 'tts', 'drift'],
        'complexity': 'moderate'
    },
    {
        'id': 'class:sever/tests/test_tts_video_alignment.py:TestOverlayPipelineAlignment',
        'type': 'class',
        'name': 'TestOverlayPipelineAlignment',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'lineRange': get_cls_range('sever/tests/test_tts_video_alignment.py', 'TestOverlayPipelineAlignment'),
        'summary': 'Lớp kiểm thử xác minh giải pháp căn chỉnh overlay mới duy trì đồng bộ audio/phụ đề trong ngưỡng sai số.',
        'tags': ['test', 'overlay', 'alignment-verification'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_tts_video_alignment.py:simulate_current_pipeline',
        'type': 'function',
        'name': 'simulate_current_pipeline',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'lineRange': get_fn_range('sever/tests/test_tts_video_alignment.py', 'simulate_current_pipeline'),
        'summary': 'Hàm mô phỏng pipeline ghép nối âm thanh ban đầu để phát hiện hiện tượng dồn tích sai số thời gian.',
        'tags': ['test-helper', 'simulation', 'pipeline-simulator'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_tts_video_alignment.py:simulate_overlay_pipeline',
        'type': 'function',
        'name': 'simulate_overlay_pipeline',
        'filePath': 'sever/tests/test_tts_video_alignment.py',
        'lineRange': get_fn_range('sever/tests/test_tts_video_alignment.py', 'simulate_overlay_pipeline'),
        'summary': 'Hàm mô phỏng pipeline căn chỉnh overlay mới có tính năng chèn khoảng lặng đệm (padding) để giữ nhịp.',
        'tags': ['test-helper', 'simulation', 'overlay-pipeline'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/tests/test_worker_architecture.py',
        'type': 'file',
        'name': 'test_worker_architecture.py',
        'filePath': 'sever/tests/test_worker_architecture.py',
        'summary': 'Kiểm thử kiến trúc các worker xử lý nền, đảm bảo tính đóng gói và không gọi chéo giữa các tầng giám sát/nghiệp vụ.',
        'tags': ['test', 'architecture', 'worker', 'separation-of-concerns'],
        'complexity': 'complex'
    },
    {
        'id': 'function:sever/tests/test_worker_architecture.py:test_business_workers_do_not_import_supervisory_or_control_plane_owners',
        'type': 'function',
        'name': 'test_business_workers_do_not_import_supervisory_or_control_plane_owners',
        'filePath': 'sever/tests/test_worker_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_worker_architecture.py', 'test_business_workers_do_not_import_supervisory_or_control_plane_owners'),
        'summary': 'Đảm bảo các worker nghiệp vụ không import module thuộc control plane hoặc giám sát hệ thống.',
        'tags': ['test', 'architecture-rule', 'worker-boundary'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/tests/test_worker_architecture.py:test_watcher_worker_creates_pipeline_jobs_through_blackboard_owner',
        'type': 'function',
        'name': 'test_watcher_worker_creates_pipeline_jobs_through_blackboard_owner',
        'filePath': 'sever/tests/test_worker_architecture.py',
        'lineRange': get_fn_range('sever/tests/test_worker_architecture.py', 'test_watcher_worker_creates_pipeline_jobs_through_blackboard_owner'),
        'summary': 'Xác thực watcher worker khởi tạo job xử lý mới thông qua blackboard owner thay vì tạo trực tiếp.',
        'tags': ['test', 'worker', 'job-creation', 'blackboard'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/upload_queue/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/upload_queue/__init__.py',
        'summary': 'Tệp khởi tạo package quản lý hàng đợi xuất bản video lên các nền tảng mạng xã hội.',
        'tags': ['barrel', 'upload-queue', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/workers/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/workers/__init__.py',
        'summary': 'Tệp khởi tạo package chứa các worker xử lý đa luồng cho pipeline chuyển đổi media.',
        'tags': ['barrel', 'worker', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/workers/downloader/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/workers/downloader/__init__.py',
        'summary': 'Tệp khởi tạo package worker tải nội dung media từ các link video đầu vào.',
        'tags': ['barrel', 'downloader', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/workers/downloader/strategies/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/workers/downloader/strategies/__init__.py',
        'summary': 'Tệp khởi tạo package các chiến lược tải video chuyên biệt cho từng dịch vụ trực tuyến.',
        'tags': ['barrel', 'strategy', 'downloader', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:telemetry_service.py',
        'type': 'file',
        'name': 'telemetry_service.py',
        'filePath': 'telemetry_service.py',
        'summary': 'Dịch vụ HTTP độc lập đo kiểm thời gian thực (CPU, RAM, GPU, trạng thái job ở các stage) từ Redis.',
        'tags': ['service', 'telemetry', 'http-server', 'monitoring'],
        'complexity': 'complex'
    },
    {
        'id': 'function:telemetry_service.py:get_telemetry_data',
        'type': 'function',
        'name': 'get_telemetry_data',
        'filePath': 'telemetry_service.py',
        'lineRange': get_fn_range('telemetry_service.py', 'get_telemetry_data'),
        'summary': 'Hàm thu thập thông số hệ thống, mức độ sử dụng tài nguyên phần cứng và trạng thái các job theo từng stage từ Redis.',
        'tags': ['telemetry', 'metrics', 'psutil', 'redis'],
        'complexity': 'complex'
    },
    {
        'id': 'class:telemetry_service.py:TelemetryHandler',
        'type': 'class',
        'name': 'TelemetryHandler',
        'filePath': 'telemetry_service.py',
        'lineRange': get_cls_range('telemetry_service.py', 'TelemetryHandler'),
        'summary': 'Lớp xử lý HTTP request (BaseHTTPRequestHandler) cung cấp endpoint /metrics và CORS headers cho giao diện frontend.',
        'tags': ['api-handler', 'http-server', 'telemetry'],
        'complexity': 'simple'
    }
]

edges = [
    # 1:1 imports edge required by batchImportData
    {
        'source': 'file:sever/tests/test_metadata_service.py',
        'target': 'file:sever/services/metadata_service.py',
        'type': 'imports',
        'direction': 'forward',
        'weight': 0.7
    },

    # contains edges for test_api_architecture
    {'source': 'file:sever/tests/test_api_architecture.py', 'target': 'function:sever/tests/test_api_architecture.py:test_api_routes_do_not_import_recovery_or_control_reconciler_orchestrators', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_api_architecture.py', 'target': 'function:sever/tests/test_api_architecture.py:test_api_route_handlers_do_not_mutate_redis_directly', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_api_architecture.py', 'target': 'function:sever/tests/test_api_architecture.py:test_api_runtime_query_service_does_not_own_action_writes', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains edges for test_config_architecture
    {'source': 'file:sever/tests/test_config_architecture.py', 'target': 'function:sever/tests/test_config_architecture.py:test_environment_reads_stay_behind_config_authority', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_config_architecture.py', 'target': 'function:sever/tests/test_config_architecture.py:test_environment_mutations_are_narrow_declared_compatibility_exceptions', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_config_architecture.py', 'target': 'function:sever/tests/test_config_architecture.py:test_runtime_execution_state_key_patterns_stay_behind_declared_owners', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains & calls edges for test_metadata_service
    {'source': 'file:sever/tests/test_metadata_service.py', 'target': 'function:sever/tests/test_metadata_service.py:test_extract_bvid_from_bilibili_url', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_metadata_service.py', 'target': 'function:sever/tests/test_metadata_service.py:test_try_bilibili_api_uses_public_view_endpoint', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    # cross-batch call to neighbor symbol _try_bilibili_api
    {
        'source': 'function:sever/tests/test_metadata_service.py:test_try_bilibili_api_uses_public_view_endpoint',
        'target': 'function:sever/services/metadata_service.py:_try_bilibili_api',
        'type': 'calls',
        'direction': 'forward',
        'weight': 0.8
    },

    # contains edges for test_observer_architecture
    {'source': 'file:sever/tests/test_observer_architecture.py', 'target': 'function:sever/tests/test_observer_architecture.py:test_observer_only_uses_approved_write_channels', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_observer_architecture.py', 'target': 'function:sever/tests/test_observer_architecture.py:test_observer_does_not_import_recovery_or_control_orchestration', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains edges for test_recovery_architecture
    {'source': 'file:sever/tests/test_recovery_architecture.py', 'target': 'function:sever/tests/test_recovery_architecture.py:test_recovery_audit_writes_only_through_audit_helper_or_blackboard', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_recovery_architecture.py', 'target': 'function:sever/tests/test_recovery_architecture.py:test_recovery_requeues_only_through_validated_blackboard_helper', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains edges for test_run_script
    {'source': 'file:sever/tests/test_run_script.py', 'target': 'function:sever/tests/test_run_script.py:test_run_script_starts_backend_stack_mode', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_run_script.py', 'target': 'function:sever/tests/test_run_script.py:test_run_script_backend_environment_includes_stt_and_api_dependencies', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains edges for test_state_authority_architecture
    {'source': 'file:sever/tests/test_state_authority_architecture.py', 'target': 'function:sever/tests/test_state_authority_architecture.py:test_direct_redis_mutation_sites_are_explicit_authority_owners', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains & calls edges for test_tts_video_alignment
    {'source': 'file:sever/tests/test_tts_video_alignment.py', 'target': 'class:sever/tests/test_tts_video_alignment.py:SpeechSegment', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_tts_video_alignment.py', 'target': 'class:sever/tests/test_tts_video_alignment.py:SubtitleSegment', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_tts_video_alignment.py', 'target': 'class:sever/tests/test_tts_video_alignment.py:TestBugConditionTTSAlignment', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_tts_video_alignment.py', 'target': 'class:sever/tests/test_tts_video_alignment.py:TestOverlayPipelineAlignment', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_tts_video_alignment.py', 'target': 'function:sever/tests/test_tts_video_alignment.py:simulate_current_pipeline', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_tts_video_alignment.py', 'target': 'function:sever/tests/test_tts_video_alignment.py:simulate_overlay_pipeline', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'class:sever/tests/test_tts_video_alignment.py:TestBugConditionTTSAlignment', 'target': 'function:sever/tests/test_tts_video_alignment.py:simulate_current_pipeline', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'class:sever/tests/test_tts_video_alignment.py:TestOverlayPipelineAlignment', 'target': 'function:sever/tests/test_tts_video_alignment.py:simulate_overlay_pipeline', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},

    # contains edges for test_worker_architecture
    {'source': 'file:sever/tests/test_worker_architecture.py', 'target': 'function:sever/tests/test_worker_architecture.py:test_business_workers_do_not_import_supervisory_or_control_plane_owners', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/tests/test_worker_architecture.py', 'target': 'function:sever/tests/test_worker_architecture.py:test_watcher_worker_creates_pipeline_jobs_through_blackboard_owner', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},

    # contains & exports edges for telemetry_service.py
    {'source': 'file:telemetry_service.py', 'target': 'function:telemetry_service.py:get_telemetry_data', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:telemetry_service.py', 'target': 'function:telemetry_service.py:get_telemetry_data', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},
    {'source': 'file:telemetry_service.py', 'target': 'class:telemetry_service.py:TelemetryHandler', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:telemetry_service.py', 'target': 'class:telemetry_service.py:TelemetryHandler', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},
    {'source': 'class:telemetry_service.py:TelemetryHandler', 'target': 'function:telemetry_service.py:get_telemetry_data', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},

    # intra-batch package relationships
    {'source': 'file:sever/telemetry/__init__.py', 'target': 'file:telemetry_service.py', 'type': 'related', 'direction': 'forward', 'weight': 0.5},
    {'source': 'file:sever/workers/__init__.py', 'target': 'file:sever/workers/downloader/__init__.py', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/workers/downloader/__init__.py', 'target': 'file:sever/workers/downloader/strategies/__init__.py', 'type': 'contains', 'direction': 'forward', 'weight': 1.0}
]

# Validation
node_ids = {n['id'] for n in nodes}
neighbor_symbols = {
    'function:sever/services/metadata_service.py:_try_bilibili_api'
}
neighbor_paths = {'sever/services/metadata_service.py'}

for n in nodes:
    assert n['id']
    assert n['type'] in {'file', 'function', 'class', 'config', 'document', 'service', 'table', 'endpoint', 'pipeline', 'schema', 'resource'}
    assert n['name']
    assert n['summary']
    assert isinstance(n['tags'], list) and len(n['tags']) >= 3
    assert n['complexity'] in {'simple', 'moderate', 'complex'}
    if n['type'] in {'file', 'config', 'document', 'service', 'pipeline', 'schema', 'resource'}:
        assert 'filePath' in n

imports_count = 0
for e in edges:
    s = e['source']
    t = e['target']
    assert s in node_ids, f'Edge source {s} not in node_ids'
    if t not in node_ids:
        valid_neighbor = (
            (t.startswith('file:') and t[5:] in neighbor_paths) or
            (t in neighbor_symbols)
        )
        assert valid_neighbor, f'Edge target {t} not in node_ids or neighborMap'
    if e['type'] == 'imports':
        imports_count += 1

assert imports_count == 1, f'Expected 1 import edge, got {imports_count}'

out_data = {'nodes': nodes, 'edges': edges}
out_path = 'C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batch-30.json'
with open(out_path, 'w', encoding='utf-8') as f:
    json.dump(out_data, f, indent=2, ensure_ascii=False)

print(f'Done! Wrote batch-30.json: {len(nodes)} nodes, {len(edges)} edges.')
