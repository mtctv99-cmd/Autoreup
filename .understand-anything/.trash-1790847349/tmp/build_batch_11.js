const fs = require("fs");
const path = require("path");

const nodes = [
  // sever/services/thumbnail_service.py
  {
    id: "file:sever/services/thumbnail_service.py",
    type: "file",
    name: "thumbnail_service.py",
    filePath: "sever/services/thumbnail_service.py",
    summary: "Dịch vụ tạo và chỉnh sửa ảnh thumbnail video tự động, hỗ trợ phát hiện vùng chữ bằng CV/Vision, che chữ cũ và vẽ typography tiếng Việt.",
    tags: ["service", "image-processing", "thumbnail", "typography"],
    complexity: "complex",
    languageNotes: "Sử dụng Pillow (PIL) để vẽ ảnh và xử lý inpainting/gradient."
  },
  {
    id: "class:sever/services/thumbnail_service.py:TextBox",
    type: "class",
    name: "TextBox",
    filePath: "sever/services/thumbnail_service.py",
    lineRange: [16, 23],
    summary: "Dataclass định nghĩa vùng toạ độ chữ nhật (x, y, width, height) và kiểm tra tính hợp lệ trên kích thước ảnh.",
    tags: ["data-model", "geometry", "validation"],
    complexity: "simple"
  },
  {
    id: "class:sever/services/thumbnail_service.py:ThumbnailRequest",
    type: "class",
    name: "ThumbnailRequest",
    filePath: "sever/services/thumbnail_service.py",
    lineRange: [27, 34],
    summary: "Dataclass chứa các thông số đầu vào cần thiết để xử lý và tạo ảnh thumbnail cho job hoặc series.",
    tags: ["data-model", "request", "thumbnail"],
    complexity: "simple"
  },
  {
    id: "class:sever/services/thumbnail_service.py:ThumbnailLayout",
    type: "class",
    name: "ThumbnailLayout",
    filePath: "sever/services/thumbnail_service.py",
    lineRange: [38, 41],
    summary: "Dataclass biểu diễn bố cục text đề xuất gồm hộp toạ độ TextBox, kích cỡ chữ và các dòng chữ đã ngắt.",
    tags: ["data-model", "layout", "typography"],
    complexity: "simple"
  },
  {
    id: "class:sever/services/thumbnail_service.py:ThumbnailService",
    type: "class",
    name: "ThumbnailService",
    filePath: "sever/services/thumbnail_service.py",
    lineRange: [44, 492],
    summary: "Service đảm nhiệm toàn bộ quy trình phát hiện vùng text cũ, inpainting/phủ gradient, canh chỉnh cỡ chữ và render ảnh bìa hoàn chỉnh.",
    tags: ["service", "rendering", "ocr", "computer-vision"],
    complexity: "complex"
  },

  // sever/services/thumbnail_vision_service.py
  {
    id: "file:sever/services/thumbnail_vision_service.py",
    type: "file",
    name: "thumbnail_vision_service.py",
    filePath: "sever/services/thumbnail_vision_service.py",
    summary: "Dịch vụ tích hợp Vision AI (Ollama/Copilot) để phát hiện bố cục chữ trên ảnh thumbnail và đề xuất vị trí thay thế phù hợp.",
    tags: ["service", "vision-ai", "ocr", "llm"],
    complexity: "moderate"
  },
  {
    id: "function:sever/services/thumbnail_vision_service.py:detect_thumbnail_text_box",
    type: "function",
    name: "detect_thumbnail_text_box",
    filePath: "sever/services/thumbnail_vision_service.py",
    lineRange: [30, 40],
    summary: "Hàm tiện ích bất đồng bộ gọi ThumbnailVisionService để phân tích ảnh và trả về dictionary toạ độ cùng gợi ý bố cục.",
    tags: ["utility", "async", "vision-ai"],
    complexity: "simple"
  },
  {
    id: "class:sever/services/thumbnail_vision_service.py:ThumbnailVisionService",
    type: "class",
    name: "ThumbnailVisionService",
    filePath: "sever/services/thumbnail_vision_service.py",
    lineRange: [43, 183],
    summary: "Lớp dịch vụ gọi API mô hình thị giác (qua OpenAI chat completion hoặc Ollama) kèm prompt chuyên biệt để định vị chữ trên ảnh bìa.",
    tags: ["service", "api-client", "vision-ai"],
    complexity: "moderate"
  },

  // sever/telemetry/client.py
  {
    id: "file:sever/telemetry/client.py",
    type: "file",
    name: "client.py",
    filePath: "sever/telemetry/client.py",
    summary: "Client gửi sự kiện telemetry bất đồng bộ lên Amplitude HTTP API phục vụ theo dõi hoạt động và phân tích hệ thống.",
    tags: ["telemetry", "analytics", "api-client", "monitoring"],
    complexity: "moderate"
  },
  {
    id: "function:sever/telemetry/client.py:get_user_id",
    type: "function",
    name: "get_user_id",
    filePath: "sever/telemetry/client.py",
    lineRange: [26, 31],
    summary: "Tạo và lưu trữ mã định danh người dùng ổn định dựa trên hostname của máy chủ đơn người dùng.",
    tags: ["utility", "singleton", "telemetry"],
    complexity: "simple"
  },
  {
    id: "function:sever/telemetry/client.py:track",
    type: "function",
    name: "track",
    filePath: "sever/telemetry/client.py",
    lineRange: [34, 77],
    summary: "Gửi một sự kiện đơn lẻ kèm các thuộc tính tuỳ chỉnh lên Amplitude API qua HTTP POST.",
    tags: ["analytics", "async", "event-handler"],
    complexity: "simple"
  },
  {
    id: "function:sever/telemetry/client.py:track_batch",
    type: "function",
    name: "track_batch",
    filePath: "sever/telemetry/client.py",
    lineRange: [80, 117],
    summary: "Gửi danh sách nhiều sự kiện telemetry theo lô (batch) để tối ưu hoá số lượng request HTTP.",
    tags: ["analytics", "async", "batch-processing"],
    complexity: "simple"
  },

  // sever/tests/test_telemetry.py
  {
    id: "file:sever/tests/test_telemetry.py",
    type: "file",
    name: "test_telemetry.py",
    filePath: "sever/tests/test_telemetry.py",
    summary: "Bộ kiểm thử đơn vị cho client telemetry Amplitude, bao gồm kiểm tra bật/tắt, gửi sự kiện đơn lẻ, gửi batch và xử lý lỗi HTTP.",
    tags: ["test", "telemetry", "unit-test"],
    complexity: "moderate"
  },
  {
    id: "function:sever/tests/test_telemetry.py:test_track_disabled_when_no_api_key",
    type: "function",
    name: "test_track_disabled_when_no_api_key",
    filePath: "sever/tests/test_telemetry.py",
    lineRange: [12, 17],
    summary: "Kiểm thử hành vi bỏ qua gửi sự kiện khi không cấu hình API key Amplitude.",
    tags: ["test", "validation", "telemetry"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_telemetry.py:test_track_disabled_when_disabled",
    type: "function",
    name: "test_track_disabled_when_disabled",
    filePath: "sever/tests/test_telemetry.py",
    lineRange: [21, 26],
    summary: "Kiểm thử hành vi bỏ qua gửi sự kiện khi cờ bật telemetry mang giá trị false.",
    tags: ["test", "validation", "telemetry"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_telemetry.py:test_track_sends_event",
    type: "function",
    name: "test_track_sends_event",
    filePath: "sever/tests/test_telemetry.py",
    lineRange: [30, 57],
    summary: "Kiểm thử việc gửi một sự kiện telemetry thành công và kiểm tra định dạng payload gửi đi.",
    tags: ["test", "telemetry", "event"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_telemetry.py:test_track_batch_sends_multiple_events",
    type: "function",
    name: "test_track_batch_sends_multiple_events",
    filePath: "sever/tests/test_telemetry.py",
    lineRange: [61, 85],
    summary: "Kiểm thử việc đóng gói và gửi nhiều sự kiện đồng thời trong một request batch.",
    tags: ["test", "batch-processing", "telemetry"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_telemetry.py:test_get_user_id",
    type: "function",
    name: "test_get_user_id",
    filePath: "sever/tests/test_telemetry.py",
    lineRange: [88, 92],
    summary: "Kiểm thử việc sinh định danh người dùng ổn định dựa trên hostname hệ thống.",
    tags: ["test", "utility", "user-id"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_telemetry.py:test_track_handles_http_error",
    type: "function",
    name: "test_track_handles_http_error",
    filePath: "sever/tests/test_telemetry.py",
    lineRange: [96, 105],
    summary: "Kiểm thử việc xử lý bắt lỗi ngoại lệ mạng HTTP mà không làm sập ứng dụng khi gửi telemetry.",
    tags: ["test", "error-handling", "http-client"],
    complexity: "simple"
  },

  // sever/tests/test_thumbnail_service.py
  {
    id: "file:sever/tests/test_thumbnail_service.py",
    type: "file",
    name: "test_thumbnail_service.py",
    filePath: "sever/tests/test_thumbnail_service.py",
    summary: "Bộ kiểm thử toàn diện cho ThumbnailService và ThumbnailVisionService gồm kiểm tra đường dẫn, bố cục AI, ngắt dòng và che vùng chữ cũ.",
    tags: ["test", "thumbnail", "unit-test"],
    complexity: "complex"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_video_thumbnail_uses_job_output_path",
    type: "function",
    name: "test_video_thumbnail_uses_job_output_path",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [10, 29],
    summary: "Kiểm thử thumbnail video đơn lẻ được lưu vào thư mục output của job.",
    tags: ["test", "thumbnail", "output-path"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_series_thumbnail_reuses_episode_one_path",
    type: "function",
    name: "test_series_thumbnail_reuses_episode_one_path",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [33, 51],
    summary: "Kiểm thử ảnh bìa cho phim bộ (series) dùng lại đường dẫn hash từ tập 1.",
    tags: ["test", "series", "thumbnail"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_vision_detector_is_used_before_local_detection",
    type: "function",
    name: "test_vision_detector_is_used_before_local_detection",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [55, 72],
    summary: "Kiểm thử detector mô hình thị giác được ưu tiên trước khi dùng fallback nhận diện cục bộ.",
    tags: ["test", "vision-ai", "detection"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_invalid_vision_box_is_rejected",
    type: "function",
    name: "test_invalid_vision_box_is_rejected",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [75, 81],
    summary: "Kiểm thử việc từ chối hộp toạ độ không hợp lệ trả về từ vision service.",
    tags: ["test", "validation", "vision-ai"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_thumbnail_vision_service_parses_streamed_chat_content",
    type: "function",
    name: "test_thumbnail_vision_service_parses_streamed_chat_content",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [84, 97],
    summary: "Kiểm thử khả năng parse nội dung JSON từ phản hồi stream của mô hình chat vision.",
    tags: ["test", "parsing", "vision-ai"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_long_thumbnail_text_wraps_without_truncation",
    type: "function",
    name: "test_long_thumbnail_text_wraps_without_truncation",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [100, 113],
    summary: "Kiểm thử thuật toán tự động ngắt dòng cho tiêu đề dài mà không làm mất chữ.",
    tags: ["test", "typography", "line-wrap"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_ai_thumbnail_layout_lines_and_font_are_used_when_they_fit",
    type: "function",
    name: "test_ai_thumbnail_layout_lines_and_font_are_used_when_they_fit",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [116, 129],
    summary: "Kiểm thử sử dụng font và dòng gợi ý từ AI layout khi chúng vừa vặn với kích thước hộp chữ.",
    tags: ["test", "layout", "typography"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_thumbnail_vision_service_parses_ai_layout",
    type: "function",
    name: "test_thumbnail_vision_service_parses_ai_layout",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [132, 139],
    summary: "Kiểm thử bóc tách cấu trúc layout AI từ JSON trả về.",
    tags: ["test", "parsing", "ai-layout"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_subtitle_band_single_line_uses_most_of_box_height",
    type: "function",
    name: "test_subtitle_band_single_line_uses_most_of_box_height",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [142, 155],
    summary: "Kiểm thử bố cục một dòng phụ đề tận dụng tối đa chiều cao hộp chữ để tăng kích thước chữ hiển thị.",
    tags: ["test", "layout", "subtitle"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_thumbnail_vision_service_sends_image_to_copilot_default_endpoint",
    type: "function",
    name: "test_thumbnail_vision_service_sends_image_to_copilot_default_endpoint",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [159, 205],
    summary: "Kiểm thử việc gửi ảnh base64 đến endpoint mặc định của GitHub Copilot Chat API kèm cấu hình tier.",
    tags: ["test", "api-client", "vision-ai"],
    complexity: "moderate"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_single_line_ai_layout_expands_narrow_text_box",
    type: "function",
    name: "test_single_line_ai_layout_expands_narrow_text_box",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [208, 213],
    summary: "Kiểm thử tính năng mở rộng hộp chữ khi văn bản một dòng quá dài so với khung chữ nhật ban đầu.",
    tags: ["test", "layout", "text-box"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_cover_region_falls_back_to_gradient_when_inpaint_is_unavailable",
    type: "function",
    name: "test_cover_region_falls_back_to_gradient_when_inpaint_is_unavailable",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [216, 225],
    summary: "Kiểm thử cơ chế fallback sang phủ dải gradient tối khi thuật toán inpainting OpenCV không khả dụng.",
    tags: ["test", "fallback", "rendering"],
    complexity: "simple"
  },
  {
    id: "function:sever/tests/test_thumbnail_service.py:test_local_detection_finds_existing_subtitle_band_on_real_cover",
    type: "function",
    name: "test_local_detection_finds_existing_subtitle_band_on_real_cover",
    filePath: "sever/tests/test_thumbnail_service.py",
    lineRange: [228, 241],
    summary: "Kiểm thử thuật toán Computer Vision cục bộ nhận diện chính xác dải subtitle trên ảnh bìa thực tế.",
    tags: ["test", "computer-vision", "detection"],
    complexity: "simple"
  },

  // sever/workers/publish_worker.py
  {
    id: "file:sever/workers/publish_worker.py",
    type: "file",
    name: "publish_worker.py",
    filePath: "sever/workers/publish_worker.py",
    summary: "Worker điều phối giai đoạn xuất bản video (publish stage), kiểm soát thứ tự tập phát sóng, chuẩn bị thumbnail và ghi manifest tải lên các nền tảng.",
    tags: ["worker", "stage-worker", "publish", "orchestration"],
    complexity: "complex"
  },
  {
    id: "class:sever/workers/publish_worker.py:PublishOrderBlocked",
    type: "class",
    name: "PublishOrderBlocked",
    filePath: "sever/workers/publish_worker.py",
    lineRange: [29, 30],
    summary: "Ngoại lệ báo hiệu video tập hiện tại bị chặn và cần tạm dừng chờ các tập trước đó hoàn tất đăng tải.",
    tags: ["exception", "error-handling", "workflow"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/publish_worker.py:PublishInput",
    type: "class",
    name: "PublishInput",
    filePath: "sever/workers/publish_worker.py",
    lineRange: [34, 49],
    summary: "Dataclass biểu diễn dữ liệu đầu vào cho bước xuất bản (đường dẫn video, tiêu đề, kênh đích, nền tảng, thumbnail).",
    tags: ["data-model", "input", "publish"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/publish_worker.py:PublishOutput",
    type: "class",
    name: "PublishOutput",
    filePath: "sever/workers/publish_worker.py",
    lineRange: [52, 55],
    summary: "Dataclass kết quả hoàn thành giai đoạn xuất bản gồm danh sách các thư mục chứa manifest đã ghi.",
    tags: ["data-model", "output", "publish"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/publish_worker.py:PublishWorker",
    type: "class",
    name: "PublishWorker",
    filePath: "sever/workers/publish_worker.py",
    lineRange: [57, 622],
    summary: "Lớp thực thi công đoạn xuất bản, kế thừa StageWorkerBase, tương tác với PublishService, ThumbnailService và cơ chế kiểm soát lỗi PublishOrderBlocked.",
    tags: ["worker", "stage-worker", "publish"],
    complexity: "complex"
  }
];

const b = JSON.parse(fs.readFileSync("C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batches.json", "utf8"));
const batch11 = b.batches[10];

const edges = [];

// 1. Contains and Exports edges for nodes inside batch 11
nodes.forEach(n => {
  if (n.type === "function" || n.type === "class") {
    const fileId = `file:${n.filePath}`;
    edges.push({
      source: fileId,
      target: n.id,
      type: "contains",
      direction: "forward",
      weight: 1.0
    });
    edges.push({
      source: fileId,
      target: n.id,
      type: "exports",
      direction: "forward",
      weight: 0.8
    });
  }
});

// 2. Exact 1:1 Imports edges from batchImportData
let importEdgeCount = 0;
for (const filePath of Object.keys(batch11.batchImportData)) {
  const imports = batch11.batchImportData[filePath] || [];
  for (const imp of imports) {
    edges.push({
      source: `file:${filePath}`,
      target: `file:${imp}`,
      type: "imports",
      direction: "forward",
      weight: 0.7
    });
    importEdgeCount++;
  }
}

// 3. tested_by edges
edges.push({
  source: "file:sever/telemetry/client.py",
  target: "file:sever/tests/test_telemetry.py",
  type: "tested_by",
  direction: "forward",
  weight: 0.5
});
edges.push({
  source: "file:sever/services/thumbnail_service.py",
  target: "file:sever/tests/test_thumbnail_service.py",
  type: "tested_by",
  direction: "forward",
  weight: 0.5
});

// 4. inherits edges
edges.push({
  source: "class:sever/workers/publish_worker.py:PublishWorker",
  target: "class:sever/core/stage_worker_base.py:StageWorkerBase",
  type: "inherits",
  direction: "forward",
  weight: 0.9
});

// 5. calls / depends_on edges
edges.push({
  source: "function:sever/services/thumbnail_vision_service.py:detect_thumbnail_text_box",
  target: "class:sever/services/thumbnail_vision_service.py:ThumbnailVisionService",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "function:sever/services/thumbnail_vision_service.py:detect_thumbnail_text_box",
  target: "function:sever/config/dynamic.py:get_shared_tier_configs",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/publish_worker.py:PublishWorker",
  target: "class:sever/services/thumbnail_service.py:ThumbnailService",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/publish_worker.py:PublishWorker",
  target: "class:sever/services/publish_service.py:PublishService",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/publish_worker.py:PublishWorker",
  target: "class:sever/core/ffmpeg.py:FFmpegRunner",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/publish_worker.py:PublishWorker",
  target: "function:sever/services/thumbnail_vision_service.py:detect_thumbnail_text_box",
  type: "calls",
  direction: "forward",
  weight: 0.8
});

const output = { nodes, edges };
const outFile = "C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batch-11.json";
fs.writeFileSync(outFile, JSON.stringify(output, null, 2), "utf8");
console.log("Updated", outFile);
