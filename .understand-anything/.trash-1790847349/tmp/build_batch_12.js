const fs = require("fs");
const path = require("path");

const nodes = [
  // sever/workers/downloader/monitor.py
  {
    id: "file:sever/workers/downloader/monitor.py",
    type: "file",
    name: "monitor.py",
    filePath: "sever/workers/downloader/monitor.py",
    summary: "Module giám sát tiến trình tải video, tự động phát hiện và hủy tiến trình khi bị treo dựa trên luồng I/O và dung lượng ổ đĩa, kèm tiện ích chuẩn hoá tên file.",
    tags: ["utility", "monitoring", "process", "download"],
    complexity: "moderate"
  },
  {
    id: "function:sever/workers/downloader/monitor.py:_get_path_size",
    type: "function",
    name: "_get_path_size",
    filePath: "sever/workers/downloader/monitor.py",
    lineRange: [9, 31],
    summary: "Tính toán tổng dung lượng byte của một file cụ thể hoặc duyệt đệ quy toàn bộ thư mục chỉ định.",
    tags: ["utility", "filesystem", "file-size"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/downloader/monitor.py:StallMonitor",
    type: "class",
    name: "StallMonitor",
    filePath: "sever/workers/downloader/monitor.py",
    lineRange: [34, 140],
    summary: "Lớp giám sát luồng stdout/stderr và độ tăng trưởng kích thước file của subprocess, ngắt tiến trình nếu không có hoạt động trong thời gian stall_timeout.",
    tags: ["monitoring", "process-control", "async"],
    complexity: "moderate"
  },
  {
    id: "function:sever/workers/downloader/monitor.py:sanitize_filename",
    type: "function",
    name: "sanitize_filename",
    filePath: "sever/workers/downloader/monitor.py",
    lineRange: [142, 164],
    summary: "Loại bỏ các ký tự đặc biệt không hợp lệ trên Windows và cắt ngắn tên file theo giới hạn độ dài an toàn.",
    tags: ["utility", "sanitization", "windows"],
    complexity: "simple"
  },

  // sever/workers/downloader/strategies/base.py
  {
    id: "file:sever/workers/downloader/strategies/base.py",
    type: "file",
    name: "base.py",
    filePath: "sever/workers/downloader/strategies/base.py",
    summary: "Lớp cơ sở trừu tượng BaseDownloadStrategy định nghĩa khuôn mẫu và giao diện chung cho tất cả các chiến lược tải video trong hệ thống.",
    tags: ["data-model", "interface", "base-class", "strategy-pattern"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/downloader/strategies/base.py:BaseDownloadStrategy",
    type: "class",
    name: "BaseDownloadStrategy",
    filePath: "sever/workers/downloader/strategies/base.py",
    lineRange: [7, 48],
    summary: "Abstract base class quy định phương thức bất đồng bộ download() và cung cấp hàm giải quyết đường dẫn FFmpeg thực thi.",
    tags: ["base-class", "strategy-pattern", "download"],
    complexity: "simple"
  },

  // sever/workers/downloader/strategies/bbdown.py
  {
    id: "file:sever/workers/downloader/strategies/bbdown.py",
    type: "file",
    name: "bbdown.py",
    filePath: "sever/workers/downloader/strategies/bbdown.py",
    summary: "Chiến lược tải video từ Bilibili sử dụng CLI BBDown với khả năng chuẩn hoá URL, truyền cookie phiên và giám sát chống treo.",
    tags: ["strategy", "bilibili", "bbdown", "download"],
    complexity: "complex"
  },
  {
    id: "function:sever/workers/downloader/strategies/bbdown.py:_normalize_bilibili_url",
    type: "function",
    name: "_normalize_bilibili_url",
    filePath: "sever/workers/downloader/strategies/bbdown.py",
    lineRange: [17, 42],
    summary: "Trích xuất mã BV và tham số trang (p/page) để định dạng lại đường dẫn video Bilibili về URL chuẩn.",
    tags: ["utility", "url-parsing", "bilibili"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/strategies/bbdown.py:_select_page_for_direct_video",
    type: "function",
    name: "_select_page_for_direct_video",
    filePath: "sever/workers/downloader/strategies/bbdown.py",
    lineRange: [45, 54],
    summary: "Xác định số thứ tự trang hoặc tập cần tải từ URL video Bilibili trực tiếp.",
    tags: ["utility", "url-parsing", "bilibili"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/strategies/bbdown.py:_to_cookie_header",
    type: "function",
    name: "_to_cookie_header",
    filePath: "sever/workers/downloader/strategies/bbdown.py",
    lineRange: [58, 105],
    summary: "Đọc file cookie định dạng Netscape hoặc JSON và chuyển thành chuỗi header Cookie thích hợp cho tham số BBDown.",
    tags: ["utility", "cookie", "authentication"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/downloader/strategies/bbdown.py:BBDownStrategy",
    type: "class",
    name: "BBDownStrategy",
    filePath: "sever/workers/downloader/strategies/bbdown.py",
    lineRange: [108, 236],
    summary: "Lớp thực thi chiến lược BBDown, khởi chạy subprocess BBDown tải video Bilibili, gắn cờ cấu hình và theo dõi tiến độ qua StallMonitor.",
    tags: ["strategy", "bilibili", "subprocess", "download"],
    complexity: "complex"
  },

  // sever/workers/downloader/strategies/browser.py
  {
    id: "file:sever/workers/downloader/strategies/browser.py",
    type: "file",
    name: "browser.py",
    filePath: "sever/workers/downloader/strategies/browser.py",
    summary: "Chiến lược tải video dựa trên trình duyệt DrissionPage với hai phương thức: bắt gói tin mạng (network interception) và bắt luồng media (sniffing).",
    tags: ["strategy", "browser-automation", "sniffing", "drissionpage"],
    complexity: "complex",
    languageNotes: "Sử dụng DrissionPage để tự động hoá trình duyệt Chromium và chặn bắt stream mạng."
  },
  {
    id: "function:sever/workers/downloader/strategies/browser.py:_load_cookies_from_path",
    type: "function",
    name: "_load_cookies_from_path",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [29, 95],
    summary: "Nạp danh sách cookie từ file Netscape hoặc JSON để đưa vào phiên trình duyệt Chromium.",
    tags: ["utility", "cookie", "authentication"],
    complexity: "moderate"
  },
  {
    id: "function:sever/workers/downloader/strategies/browser.py:_build_cookie_header",
    type: "function",
    name: "_build_cookie_header",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [98, 106],
    summary: "Ghép mảng cookie thành chuỗi header HTTP Cookie hoàn chỉnh.",
    tags: ["utility", "http", "cookie"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/strategies/browser.py:_find_available_debug_port",
    type: "function",
    name: "_find_available_debug_port",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [133, 145],
    summary: "Tìm một cổng socket còn trống trên localhost để gán cho cổng điều khiển remote debugging của Chrome.",
    tags: ["utility", "networking", "port"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/strategies/browser.py:_cleanup_zombie_browser_for_port",
    type: "function",
    name: "_cleanup_zombie_browser_for_port",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [148, 170],
    summary: "Quét và dừng các tiến trình trình duyệt zombie đang giữ cổng debug nhằm giải phóng tài nguyên.",
    tags: ["utility", "process-cleanup", "port-management"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/strategies/browser.py:resolve_browser_path",
    type: "function",
    name: "resolve_browser_path",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [173, 188],
    summary: "Tự động phát hiện vị trí file thực thi của các trình duyệt Chromium (Chrome, Brave, Edge) trên môi trường máy chủ.",
    tags: ["utility", "discovery", "browser"],
    complexity: "simple"
  },
  {
    id: "class:sever/workers/downloader/strategies/browser.py:DrissionPageStrategy",
    type: "class",
    name: "DrissionPageStrategy",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [191, 342],
    summary: "Chiến lược tải video fallback dùng kỹ thuật sniffing stream từ video scraper của DrissionPage, tự động lưu ảnh bìa thumbnail.",
    tags: ["strategy", "sniffing", "browser", "download"],
    complexity: "complex"
  },
  {
    id: "class:sever/workers/downloader/strategies/browser.py:DrissionPageNetworkStrategy",
    type: "class",
    name: "DrissionPageNetworkStrategy",
    filePath: "sever/workers/downloader/strategies/browser.py",
    lineRange: [345, 606],
    summary: "Chiến lược chặn bắt network requests trực tiếp qua ChromiumPage để trích xuất URL audio/video phân giải cao và ghép nối bằng ffmpeg.",
    tags: ["strategy", "network-interception", "browser", "download"],
    complexity: "complex"
  },

  // sever/workers/downloader/utils.py
  {
    id: "file:sever/workers/downloader/utils.py",
    type: "file",
    name: "utils.py",
    filePath: "sever/workers/downloader/utils.py",
    summary: "Tập hợp các tiện ích trợ giúp quy trình tải video gồm đo độ dài video bằng ffprobe, chuyển đổi CFR, quét tìm file video và tính toán timeout theo tier.",
    tags: ["utility", "ffmpeg", "video-processing", "timeout"],
    complexity: "complex"
  },
  {
    id: "function:sever/workers/downloader/utils.py:monitor_process",
    type: "function",
    name: "monitor_process",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [13, 19],
    summary: "Hàm bọc tương thích ngược cho StallMonitor để giám sát tiến trình subprocess.",
    tags: ["utility", "monitoring", "wrapper"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/utils.py:sanitize_filename",
    type: "function",
    name: "sanitize_filename",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [22, 24],
    summary: "Hàm bọc chuẩn hoá tên file nghiêm ngặt với độ dài tối đa 50 ký tự.",
    tags: ["utility", "sanitization", "filename"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/utils.py:get_video_duration",
    type: "function",
    name: "get_video_duration",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [27, 48],
    summary: "Sử dụng ffprobe để lấy chính xác thời lượng của file video tính theo giây.",
    tags: ["utility", "ffprobe", "video-metadata"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/utils.py:normalize_video_to_cfr",
    type: "function",
    name: "normalize_video_to_cfr",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [51, 121],
    summary: "Chuyển đổi video có tốc độ khung hình biến thiên (VFR) sang tốc độ khung hình cố định (CFR 30fps) bằng FFmpeg để tránh lỗi giật hình.",
    tags: ["utility", "ffmpeg", "framerate-conversion"],
    complexity: "moderate"
  },
  {
    id: "function:sever/workers/downloader/utils.py:find_video_files",
    type: "function",
    name: "find_video_files",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [124, 140],
    summary: "Quét thư mục chỉ định và trả về danh sách tất cả các file có phần mở rộng video hợp lệ (.mp4, .mkv, .flv, .webm).",
    tags: ["utility", "filesystem", "search"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/utils.py:find_video_file",
    type: "function",
    name: "find_video_file",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [143, 148],
    summary: "Tìm file video chính trong thư mục dựa trên kích thước file lớn nhất.",
    tags: ["utility", "filesystem", "file-search"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/utils.py:calculate_download_timeout",
    type: "function",
    name: "calculate_download_timeout",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [151, 181],
    summary: "Tính toán khoảng thời gian timeout phù hợp dựa trên thời lượng video dự kiến.",
    tags: ["utility", "timeout", "calculation"],
    complexity: "simple"
  },
  {
    id: "function:sever/workers/downloader/utils.py:calculate_tier_timeouts",
    type: "function",
    name: "calculate_tier_timeouts",
    filePath: "sever/workers/downloader/utils.py",
    lineRange: [184, 238],
    summary: "Tính toán giá trị total_timeout và stall_timeout tối ưu riêng cho từng loại chiến lược tải (BBDown, browser sniffing, browser network).",
    tags: ["utility", "timeout", "strategy"],
    complexity: "moderate"
  }
];

const b = JSON.parse(fs.readFileSync("C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batches.json", "utf8"));
const batch12 = b.batches[11];

const edges = [];

// 1. Contains and Exports edges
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
for (const filePath of Object.keys(batch12.batchImportData)) {
  const imports = batch12.batchImportData[filePath] || [];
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

// 3. Inherits edges
edges.push({
  source: "class:sever/workers/downloader/strategies/bbdown.py:BBDownStrategy",
  target: "class:sever/workers/downloader/strategies/base.py:BaseDownloadStrategy",
  type: "inherits",
  direction: "forward",
  weight: 0.9
});
edges.push({
  source: "class:sever/workers/downloader/strategies/browser.py:DrissionPageStrategy",
  target: "class:sever/workers/downloader/strategies/base.py:BaseDownloadStrategy",
  type: "inherits",
  direction: "forward",
  weight: 0.9
});
edges.push({
  source: "class:sever/workers/downloader/strategies/browser.py:DrissionPageNetworkStrategy",
  target: "class:sever/workers/downloader/strategies/base.py:BaseDownloadStrategy",
  type: "inherits",
  direction: "forward",
  weight: 0.9
});

// 4. Calls edges
edges.push({
  source: "class:sever/workers/downloader/strategies/bbdown.py:BBDownStrategy",
  target: "function:sever/workers/downloader/utils.py:monitor_process",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/downloader/strategies/bbdown.py:BBDownStrategy",
  target: "function:sever/workers/downloader/utils.py:calculate_tier_timeouts",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/downloader/strategies/browser.py:DrissionPageStrategy",
  target: "function:sever/workers/downloader/utils.py:calculate_tier_timeouts",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/downloader/strategies/browser.py:DrissionPageNetworkStrategy",
  target: "function:sever/workers/downloader/utils.py:calculate_tier_timeouts",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "class:sever/workers/downloader/strategies/browser.py:DrissionPageNetworkStrategy",
  target: "function:sever/workers/downloader/strategies/browser.py:resolve_browser_path",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "function:sever/workers/downloader/utils.py:monitor_process",
  target: "class:sever/workers/downloader/monitor.py:StallMonitor",
  type: "calls",
  direction: "forward",
  weight: 0.8
});
edges.push({
  source: "function:sever/workers/downloader/utils.py:sanitize_filename",
  target: "function:sever/workers/downloader/monitor.py:sanitize_filename",
  type: "calls",
  direction: "forward",
  weight: 0.8
});

const output = { nodes, edges };
const outFile = "C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batch-12.json";
fs.writeFileSync(outFile, JSON.stringify(output, null, 2), "utf8");
console.log("Updated", outFile);
