const fs = require("fs");

const nodes = [
  {
    id: "document:.agents/orchestrator/BRIEFING.md",
    type: "document",
    name: "BRIEFING.md",
    filePath: ".agents/orchestrator/BRIEFING.md",
    summary: "Tài liệu briefing chỉ thị vai trò, quy tắc điều phối, ràng buộc thực thi và phân rã các pha audit mã nguồn cho Code Review Orchestrator.",
    tags: ["documentation", "briefing", "orchestration", "guidelines"],
    complexity: "moderate"
  },
  {
    id: "document:.agents/orchestrator/ORIGINAL_REQUEST.md",
    type: "document",
    name: "ORIGINAL_REQUEST.md",
    filePath: ".agents/orchestrator/ORIGINAL_REQUEST.md",
    summary: "Yêu cầu ban đầu từ người dùng giao nhiệm vụ cho Code Review Orchestrator thực hiện rà soát từng dòng mã nguồn backend Python.",
    tags: ["documentation", "requirements", "prompt"],
    complexity: "simple"
  },
  {
    id: "document:.agents/orchestrator/PROJECT.md",
    type: "document",
    name: "PROJECT.md",
    filePath: ".agents/orchestrator/PROJECT.md",
    summary: "Mô tả kiến trúc tổng quan hệ thống sever_v2 (api, core, workers, control, recovery) và các mốc milestone review code.",
    tags: ["documentation", "architecture", "milestones", "overview"],
    complexity: "moderate"
  },
  {
    id: "document:.agents/orchestrator/README.md",
    type: "document",
    name: "README.md",
    filePath: ".agents/orchestrator/README.md",
    summary: "Tài liệu giới thiệu ngắn về thư mục orchestrator chứa kế hoạch, tiến độ và metadata điều phối đánh giá mã nguồn.",
    tags: ["documentation", "readme", "entry-point"],
    complexity: "simple"
  },
  {
    id: "document:.agents/orchestrator/plan.md",
    type: "document",
    name: "plan.md",
    filePath: ".agents/orchestrator/plan.md",
    summary: "Kế hoạch chi tiết phân chia các milestone đánh giá code cho từng module (core, api, workers, control, recovery) và tổng hợp báo cáo.",
    tags: ["documentation", "plan", "roadmap"],
    complexity: "simple"
  },
  {
    id: "document:.agents/orchestrator/progress.md",
    type: "document",
    name: "progress.md",
    filePath: ".agents/orchestrator/progress.md",
    summary: "Bảng theo dõi tiến độ thực hiện các vòng lặp review mã nguồn và trạng thái hoàn thành từng milestone.",
    tags: ["documentation", "progress", "status-tracking"],
    complexity: "simple"
  }
];

const edges = [
  {
    source: "document:.agents/orchestrator/README.md",
    target: "document:.agents/orchestrator/BRIEFING.md",
    type: "documents",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/README.md",
    target: "document:.agents/orchestrator/PROJECT.md",
    type: "documents",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/README.md",
    target: "document:.agents/orchestrator/plan.md",
    type: "documents",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/BRIEFING.md",
    target: "document:.agents/orchestrator/ORIGINAL_REQUEST.md",
    type: "related",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/BRIEFING.md",
    target: "document:.agents/orchestrator/PROJECT.md",
    type: "related",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/BRIEFING.md",
    target: "document:.agents/orchestrator/plan.md",
    type: "related",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/plan.md",
    target: "document:.agents/orchestrator/PROJECT.md",
    type: "related",
    direction: "forward",
    weight: 0.5
  },
  {
    source: "document:.agents/orchestrator/progress.md",
    target: "document:.agents/orchestrator/plan.md",
    type: "related",
    direction: "forward",
    weight: 0.5
  }
];

console.log("Batch 14 Nodes count:", nodes.length);
console.log("Batch 14 Edges count:", edges.length);

const output = { nodes, edges };
const outFile = "C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batch-14.json";
fs.writeFileSync(outFile, JSON.stringify(output, null, 2), "utf8");
console.log("Wrote", outFile);
