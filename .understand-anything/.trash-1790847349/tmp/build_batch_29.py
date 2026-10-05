import json

nodes = [
    {
        'id': 'document:.agents/ORIGINAL_REQUEST.md',
        'type': 'document',
        'name': 'ORIGINAL_REQUEST.md',
        'filePath': '.agents/ORIGINAL_REQUEST.md',
        'summary': 'Tài liệu ghi lại yêu cầu ban đầu của người dùng về việc đánh giá toàn diện mã nguồn và logic của thư mục sever.',
        'tags': ['documentation', 'audit', 'requirements'],
        'complexity': 'simple'
    },
    {
        'id': 'document:.agents/sentinel/BRIEFING.md',
        'type': 'document',
        'name': 'BRIEFING.md',
        'filePath': '.agents/sentinel/BRIEFING.md',
        'summary': 'Bản tóm tắt nhiệm vụ và ràng buộc hoạt động của sentinel agent trong quá trình kiểm toán mã nguồn backend.',
        'tags': ['documentation', 'agent-briefing', 'audit'],
        'complexity': 'simple'
    },
    {
        'id': 'document:.agents/sentinel/handoff.md',
        'type': 'document',
        'name': 'handoff.md',
        'filePath': '.agents/sentinel/handoff.md',
        'summary': 'Báo cáo bàn giao trạng thái khởi tạo tác vụ kiểm toán mã nguồn cho orchestrator subagent.',
        'tags': ['documentation', 'handoff', 'workflow'],
        'complexity': 'simple'
    },
    {
        'id': 'config:.serena/project.yml',
        'type': 'config',
        'name': 'project.yml',
        'filePath': '.serena/project.yml',
        'summary': 'Tệp cấu hình dự án cho trợ lý lập trình Serena, chỉ định tên dự án sever_v2, bảng mã utf-8 và các quy tắc dự án.',
        'tags': ['configuration', 'serena', 'ide-config'],
        'complexity': 'moderate'
    },
    {
        'id': 'document:.zcode/plans/plan-sess_aaab981e-963a-45de-8628-3308312b94cd.md',
        'type': 'document',
        'name': 'plan-sess_aaab981e-963a-45de-8628-3308312b94cd.md',
        'filePath': '.zcode/plans/plan-sess_aaab981e-963a-45de-8628-3308312b94cd.md',
        'summary': 'Kế hoạch thực hiện phiên làm việc ZCode chi tiết về việc tái cấu trúc và đồng bộ pipeline xử lý media.',
        'tags': ['documentation', 'execution-plan', 'refactoring'],
        'complexity': 'complex'
    },
    {
        'id': 'file:fontend_v3/.gitkeep',
        'type': 'file',
        'name': '.gitkeep',
        'filePath': 'fontend_v3/.gitkeep',
        'summary': 'Tệp rỗng giữ chỗ thư mục cho fontend_v3 trong hệ thống quản lý phiên bản Git.',
        'tags': ['git-keep', 'placeholder', 'repository'],
        'complexity': 'simple'
    },
    {
        'id': 'file:fontend_v3/fix-frontend.mjs',
        'type': 'file',
        'name': 'fix-frontend.mjs',
        'filePath': 'fontend_v3/fix-frontend.mjs',
        'summary': 'Script kiểm tra và sửa lỗi tự động cho frontend v3, bao gồm các pha audit, fix routing/API và verify build.',
        'tags': ['script', 'automation', 'build-fix', 'frontend'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:fontend_v3/nginx.conf',
        'type': 'file',
        'name': 'nginx.conf',
        'filePath': 'fontend_v3/nginx.conf',
        'summary': 'Cấu hình máy chủ web Nginx phục vụ frontend SPA, thiết lập gzip, security headers và reverse proxy các yêu cầu /api sang backend.',
        'tags': ['configuration', 'nginx', 'reverse-proxy', 'spa'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:fontend_v3/postcss.config.js',
        'type': 'file',
        'name': 'postcss.config.js',
        'filePath': 'fontend_v3/postcss.config.js',
        'summary': 'Cấu hình PostCSS kích hoạt TailwindCSS và Autoprefixer cho quy trình xử lý CSS của frontend.',
        'tags': ['configuration', 'postcss', 'css-build'],
        'complexity': 'simple'
    },
    {
        'id': 'file:fontend_v3/src/index.css',
        'type': 'file',
        'name': 'index.css',
        'filePath': 'fontend_v3/src/index.css',
        'summary': 'Tệp CSS gốc của frontend, định nghĩa biến giao diện CSS (màu sắc light/dark theme), typography và các lớp tiện ích tuỳ chỉnh.',
        'tags': ['markup', 'css', 'theme', 'styling'],
        'complexity': 'complex'
    },
    {
        'id': 'file:fontend_v3/src/lib/extractVideoFrame.ts',
        'type': 'file',
        'name': 'extractVideoFrame.ts',
        'filePath': 'fontend_v3/src/lib/extractVideoFrame.ts',
        'summary': 'Thư viện tiện ích trích xuất khung hình video sang dạng Data URL hoặc Blob thông qua phần tử HTML5 video và canvas.',
        'tags': ['utility', 'video', 'canvas', 'thumbnail'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:fontend_v3/src/lib/extractVideoFrame.ts:extractVideoFrameFromFile',
        'type': 'function',
        'name': 'extractVideoFrameFromFile',
        'filePath': 'fontend_v3/src/lib/extractVideoFrame.ts',
        'lineRange': [12, 86],
        'summary': 'Trích xuất khung hình video tại thời điểm chỉ định từ File đối tượng bằng HTMLVideoElement và Canvas.',
        'tags': ['utility', 'video', 'canvas', 'thumbnail'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:fontend_v3/src/lib/subtitleStrokePresets.ts',
        'type': 'file',
        'name': 'subtitleStrokePresets.ts',
        'filePath': 'fontend_v3/src/lib/subtitleStrokePresets.ts',
        'summary': 'Định nghĩa các preset viền chữ phụ đề (stroke) và các hàm tiện ích tính toán độ dày viền theo kích thước font.',
        'tags': ['utility', 'subtitle', 'preset', 'typography'],
        'complexity': 'simple'
    },
    {
        'id': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:strokePresetPx',
        'type': 'function',
        'name': 'strokePresetPx',
        'filePath': 'fontend_v3/src/lib/subtitleStrokePresets.ts',
        'lineRange': [16, 21],
        'summary': 'Tính toán độ dày viền chữ phụ đề bằng pixel dựa trên preset và kích thước font.',
        'tags': ['utility', 'subtitle', 'styling'],
        'complexity': 'simple'
    },
    {
        'id': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:activeStrokePreset',
        'type': 'function',
        'name': 'activeStrokePreset',
        'filePath': 'fontend_v3/src/lib/subtitleStrokePresets.ts',
        'lineRange': [23, 41],
        'summary': 'Xác định preset viền chữ đang được kích hoạt từ độ rộng viền hiện tại và kích thước font.',
        'tags': ['utility', 'subtitle', 'preset'],
        'complexity': 'simple'
    },
    {
        'id': 'file:fontend_v3/src/styles/fonts.css',
        'type': 'file',
        'name': 'fonts.css',
        'filePath': 'fontend_v3/src/styles/fonts.css',
        'summary': 'Tệp CSS nạp các font chữ tuỳ chỉnh (@font-face) phục vụ giao diện người dùng và render phụ đề video.',
        'tags': ['markup', 'css', 'fonts', 'typography'],
        'complexity': 'simple'
    },
    {
        'id': 'file:fontend_v3/src/vite-env.d.ts',
        'type': 'file',
        'name': 'vite-env.d.ts',
        'filePath': 'fontend_v3/src/vite-env.d.ts',
        'summary': 'Tệp khai báo kiểu TypeScript cho môi trường Vite (vite/client), cung cấp kiểu dữ liệu cho import tài nguyên và biến môi trường.',
        'tags': ['type-definition', 'typescript', 'vite'],
        'complexity': 'simple'
    },
    {
        'id': 'file:fontend_v3/tailwind.config.js',
        'type': 'file',
        'name': 'tailwind.config.js',
        'filePath': 'fontend_v3/tailwind.config.js',
        'summary': 'Cấu hình TailwindCSS cho frontend v3, mở rộng màu sắc giao diện theo theme selector và font chữ Geist.',
        'tags': ['configuration', 'tailwind', 'design-system'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:fontend_v3/vite.config.ts',
        'type': 'file',
        'name': 'vite.config.ts',
        'filePath': 'fontend_v3/vite.config.ts',
        'summary': 'Cấu hình bộ công cụ Vite cho React, thiết lập máy chủ phát triển trên cổng 15173 và proxy chuyển tiếp API sang backend.',
        'tags': ['configuration', 'vite', 'build-system', 'proxy'],
        'complexity': 'moderate'
    },
    {
        'id': 'document:sever/CLAUDE.md',
        'type': 'document',
        'name': 'CLAUDE.md',
        'filePath': 'sever/CLAUDE.md',
        'summary': 'Tài liệu hướng dẫn phát triển backend cho Claude Code, mô tả lệnh chạy kiểm thử pytest, kiến trúc module và tiêu chuẩn code.',
        'tags': ['documentation', 'developer-guide', 'backend', 'testing'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/__init__.py',
        'summary': 'Tệp khởi tạo gói Python gốc sever, khai báo phiên bản và cấu hình logging cơ bản cho backend.',
        'tags': ['entry-point', 'barrel', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/api/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/api/__init__.py',
        'summary': 'Tệp khởi tạo package cho tầng API routes của sever.',
        'tags': ['barrel', 'api-handler', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/browser_controller/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/browser_controller/__init__.py',
        'summary': 'Tệp khởi tạo package điều khiển trình duyệt tự động cho các tác vụ scraping và xác thực.',
        'tags': ['barrel', 'automation', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/core/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/core/__init__.py',
        'summary': 'Tệp khởi tạo package cho các tiện ích và logic lõi của hệ thống sever.',
        'tags': ['barrel', 'core', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/core/redis_utils.py',
        'type': 'file',
        'name': 'redis_utils.py',
        'filePath': 'sever/core/redis_utils.py',
        'summary': 'Cung cấp hàm tiện ích kiểm tra kết nối Redis an toàn, cảnh báo khi không thể kết nối tới máy chủ cơ sở dữ liệu.',
        'tags': ['utility', 'redis', 'health-check', 'database'],
        'complexity': 'simple'
    },
    {
        'id': 'function:sever/core/redis_utils.py:check_redis_connection',
        'type': 'function',
        'name': 'check_redis_connection',
        'filePath': 'sever/core/redis_utils.py',
        'lineRange': [11, 18],
        'summary': 'Kiểm tra kết nối tới Redis qua lệnh ping bất đồng bộ và ném RuntimeError nếu kết nối thất bại.',
        'tags': ['utility', 'redis', 'database', 'health-check'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/monitoring_logger.py',
        'type': 'file',
        'name': 'monitoring_logger.py',
        'filePath': 'sever/monitoring_logger.py',
        'summary': 'Module giám sát hệ thống định kỳ đọc thông số hàng đợi xử lý từ Redis và ghi nhận nhật ký thống kê trạng thái.',
        'tags': ['monitoring', 'metrics', 'redis', 'logging'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/monitoring_logger.py:collect_snapshot',
        'type': 'function',
        'name': 'collect_snapshot',
        'filePath': 'sever/monitoring_logger.py',
        'lineRange': [12, 71],
        'summary': 'Thu thập thống kê hoạt động hàng ngày từ Redis (hàng đợi tải, xử lý, thất bại) và ghi vào tệp JSONL.',
        'tags': ['monitoring', 'metrics', 'redis', 'logging'],
        'complexity': 'moderate'
    },
    {
        'id': 'file:sever/observer/__init__.py',
        'type': 'file',
        'name': '__init__.py',
        'filePath': 'sever/observer/__init__.py',
        'summary': 'Tệp khởi tạo package observer theo dõi tiến trình và sự kiện vòng đời xử lý media.',
        'tags': ['barrel', 'observer', 'package-init'],
        'complexity': 'simple'
    },
    {
        'id': 'file:sever/services/metadata_service.py',
        'type': 'file',
        'name': 'metadata_service.py',
        'filePath': 'sever/services/metadata_service.py',
        'summary': 'Dịch vụ toàn diện thu thập metadata video đa nguồn (Bilibili API/HTML, BBDown, yt-dlp, browser) và tải thumbnail.',
        'tags': ['service', 'metadata', 'scraper', 'bilibili', 'video'],
        'complexity': 'complex'
    },
    {
        'id': 'class:sever/services/metadata_service.py:MetadataResult',
        'type': 'class',
        'name': 'MetadataResult',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [25, 46],
        'summary': 'Mô hình dữ liệu lưu trữ kết quả trích xuất metadata video (tiêu đề, mô tả, tags, thumbnail, thời lượng).',
        'tags': ['data-model', 'metadata', 'dataclass'],
        'complexity': 'simple'
    },
    {
        'id': 'function:sever/services/metadata_service.py:fetch_metadata',
        'type': 'function',
        'name': 'fetch_metadata',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [49, 86],
        'summary': 'Hàm chính điều phối trích xuất metadata video từ nhiều nguồn dự phòng (Bilibili API, HTML, BBDown, yt-dlp, browser).',
        'tags': ['service', 'metadata', 'video', 'scraper'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:_try_bilibili_api',
        'type': 'function',
        'name': '_try_bilibili_api',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [89, 146],
        'summary': 'Truy vấn API công khai của Bilibili để lấy thông tin chi tiết của video dựa trên BVID trích xuất được.',
        'tags': ['service', 'bilibili', 'api-client', 'metadata'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:_parse_cookie_file',
        'type': 'function',
        'name': '_parse_cookie_file',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [158, 185],
        'summary': 'Đọc và phân tích tệp cookie định dạng Netscape hoặc JSON để chuẩn bị phiên HTTP.',
        'tags': ['utility', 'cookie', 'parser', 'auth'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:_try_bilibili_html',
        'type': 'function',
        'name': '_try_bilibili_html',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [188, 253],
        'summary': 'Cào mã HTML trang web Bilibili và phân tích dữ liệu initialState JSON nhúng trong DOM khi API bị chặn.',
        'tags': ['service', 'scraper', 'bilibili', 'fallback'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:_try_bbdown_info',
        'type': 'function',
        'name': '_try_bbdown_info',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [256, 336],
        'summary': 'Sử dụng công cụ dòng lệnh BBDown với cờ --info-only để thu thập metadata video Bilibili chất lượng cao.',
        'tags': ['service', 'bbdown', 'cli-wrapper', 'fallback'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:_try_ytdlp',
        'type': 'function',
        'name': '_try_ytdlp',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [339, 393],
        'summary': 'Gọi yt-dlp với cờ --dump-json để trích xuất metadata cho các nền tảng video hỗ trợ như Douyin, Kuaishou, YouTube.',
        'tags': ['service', 'ytdlp', 'cli-wrapper', 'metadata'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:_try_browser_scraper',
        'type': 'function',
        'name': '_try_browser_scraper',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [396, 426],
        'summary': 'Khởi chạy trình duyệt tự động để cào metadata trang video khi tất cả phương thức HTTP khác thất bại.',
        'tags': ['service', 'browser-scraper', 'automation', 'fallback'],
        'complexity': 'moderate'
    },
    {
        'id': 'function:sever/services/metadata_service.py:resolve_cookie_path',
        'type': 'function',
        'name': 'resolve_cookie_path',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [429, 449],
        'summary': 'Tìm kiếm đường dẫn tệp cookie hợp lệ cho nền tảng và hồ sơ người dùng tương ứng.',
        'tags': ['utility', 'cookie', 'path-resolution'],
        'complexity': 'simple'
    },
    {
        'id': 'function:sever/services/metadata_service.py:download_thumbnail',
        'type': 'function',
        'name': 'download_thumbnail',
        'filePath': 'sever/services/metadata_service.py',
        'lineRange': [452, 488],
        'summary': 'Tải ảnh thumbnail của video về thư mục cục bộ và trả về đường dẫn tệp đã lưu.',
        'tags': ['service', 'download', 'thumbnail', 'media'],
        'complexity': 'moderate'
    }
]

edges = [
    # contains & exports
    {'source': 'file:fontend_v3/src/lib/extractVideoFrame.ts', 'target': 'function:fontend_v3/src/lib/extractVideoFrame.ts:extractVideoFrameFromFile', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:fontend_v3/src/lib/extractVideoFrame.ts', 'target': 'function:fontend_v3/src/lib/extractVideoFrame.ts:extractVideoFrameFromFile', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    {'source': 'file:fontend_v3/src/lib/subtitleStrokePresets.ts', 'target': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:strokePresetPx', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:fontend_v3/src/lib/subtitleStrokePresets.ts', 'target': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:strokePresetPx', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},
    {'source': 'file:fontend_v3/src/lib/subtitleStrokePresets.ts', 'target': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:activeStrokePreset', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:fontend_v3/src/lib/subtitleStrokePresets.ts', 'target': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:activeStrokePreset', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    {'source': 'file:sever/core/redis_utils.py', 'target': 'function:sever/core/redis_utils.py:check_redis_connection', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/core/redis_utils.py', 'target': 'function:sever/core/redis_utils.py:check_redis_connection', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    {'source': 'file:sever/monitoring_logger.py', 'target': 'function:sever/monitoring_logger.py:collect_snapshot', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/monitoring_logger.py', 'target': 'function:sever/monitoring_logger.py:collect_snapshot', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    {'source': 'file:sever/services/metadata_service.py', 'target': 'class:sever/services/metadata_service.py:MetadataResult', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'class:sever/services/metadata_service.py:MetadataResult', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:fetch_metadata', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:fetch_metadata', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:_try_bilibili_api', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:_parse_cookie_file', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:_try_bilibili_html', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:_try_bbdown_info', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:_try_ytdlp', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:_try_browser_scraper', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:resolve_cookie_path', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:resolve_cookie_path', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:download_thumbnail', 'type': 'contains', 'direction': 'forward', 'weight': 1.0},
    {'source': 'file:sever/services/metadata_service.py', 'target': 'function:sever/services/metadata_service.py:download_thumbnail', 'type': 'exports', 'direction': 'forward', 'weight': 0.8},

    # calls within metadata_service
    {'source': 'function:sever/services/metadata_service.py:fetch_metadata', 'target': 'function:sever/services/metadata_service.py:_try_bilibili_api', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'function:sever/services/metadata_service.py:fetch_metadata', 'target': 'function:sever/services/metadata_service.py:_try_bilibili_html', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'function:sever/services/metadata_service.py:fetch_metadata', 'target': 'function:sever/services/metadata_service.py:_try_bbdown_info', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'function:sever/services/metadata_service.py:fetch_metadata', 'target': 'function:sever/services/metadata_service.py:_try_ytdlp', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'function:sever/services/metadata_service.py:fetch_metadata', 'target': 'function:sever/services/metadata_service.py:_try_browser_scraper', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'function:sever/services/metadata_service.py:fetch_metadata', 'target': 'function:sever/services/metadata_service.py:download_thumbnail', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},
    {'source': 'function:sever/services/metadata_service.py:_try_bilibili_html', 'target': 'function:sever/services/metadata_service.py:_parse_cookie_file', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},

    # calls within subtitleStrokePresets
    {'source': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:activeStrokePreset', 'target': 'function:fontend_v3/src/lib/subtitleStrokePresets.ts:strokePresetPx', 'type': 'calls', 'direction': 'forward', 'weight': 0.8},

    # intra-batch relationships
    {'source': 'file:fontend_v3/postcss.config.js', 'target': 'file:fontend_v3/tailwind.config.js', 'type': 'depends_on', 'direction': 'forward', 'weight': 0.6},
    {'source': 'file:fontend_v3/tailwind.config.js', 'target': 'file:fontend_v3/src/index.css', 'type': 'configures', 'direction': 'forward', 'weight': 0.6},
    {'source': 'file:fontend_v3/vite.config.ts', 'target': 'file:fontend_v3/src/index.css', 'type': 'configures', 'direction': 'forward', 'weight': 0.6},
    {'source': 'file:fontend_v3/src/index.css', 'target': 'file:fontend_v3/src/styles/fonts.css', 'type': 'related', 'direction': 'forward', 'weight': 0.5},
    {'source': 'file:fontend_v3/nginx.conf', 'target': 'file:fontend_v3/vite.config.ts', 'type': 'related', 'direction': 'forward', 'weight': 0.5},
    {'source': 'document:.agents/sentinel/BRIEFING.md', 'target': 'document:.agents/ORIGINAL_REQUEST.md', 'type': 'documents', 'direction': 'forward', 'weight': 0.5},
    {'source': 'document:.agents/sentinel/handoff.md', 'target': 'document:.agents/sentinel/BRIEFING.md', 'type': 'related', 'direction': 'forward', 'weight': 0.5},
    {'source': 'document:sever/CLAUDE.md', 'target': 'file:sever/__init__.py', 'type': 'documents', 'direction': 'forward', 'weight': 0.5},
    {'source': 'file:sever/monitoring_logger.py', 'target': 'file:sever/core/redis_utils.py', 'type': 'depends_on', 'direction': 'forward', 'weight': 0.6},

    # cross-batch from neighborMap
    {'source': 'file:sever/services/metadata_service.py', 'target': 'file:sever/tests/test_metadata_service.py', 'type': 'tested_by', 'direction': 'forward', 'weight': 0.5},
    {'source': 'file:fontend_v3/src/index.css', 'target': 'file:fontend_v3/src/main.tsx', 'type': 'related', 'direction': 'forward', 'weight': 0.5}
]

# Self-validation
node_ids = {n['id'] for n in nodes}
neighbor_paths = {'sever/tests/test_metadata_service.py', 'fontend_v3/src/main.tsx'}

for e in edges:
    s = e['source']
    t = e['target']
    assert s in node_ids, f'Invalid source: {s}'
    if t not in node_ids:
        assert t.startswith('file:') and t[5:] in neighbor_paths, f'Invalid target: {t}'

out_data = {'nodes': nodes, 'edges': edges}
out_path = 'C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batch-29.json'
with open(out_path, 'w', encoding='utf-8') as f:
    json.dump(out_data, f, indent=2, ensure_ascii=False)

print(f'Done! Wrote batch-29.json: {len(nodes)} nodes, {len(edges)} edges.')
