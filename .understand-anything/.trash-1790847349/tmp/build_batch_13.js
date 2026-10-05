const fs = require("fs");

const nodes = [
  {
    id: "config:fontend_v3/.dockerignore",
    type: "config",
    name: ".dockerignore",
    filePath: "fontend_v3/.dockerignore",
    summary: "Cấu hình loại trừ các thư mục node_modules, dist, git, cache và file môi trường khỏi Docker build context nhằm tối ưu tốc độ build và bảo mật.",
    tags: ["configuration", "docker", "build-system"],
    complexity: "simple"
  },
  {
    id: "service:fontend_v3/Dockerfile",
    type: "service",
    name: "Dockerfile",
    filePath: "fontend_v3/Dockerfile",
    summary: "File cấu hình multi-stage Docker build cho ứng dụng frontend, gồm stage biên dịch bằng Node 20 và stage phục vụ web tĩnh bằng Nginx Alpine.",
    tags: ["infrastructure", "containerization", "docker", "deployment"],
    complexity: "moderate",
    languageNotes: "Multi-stage build tách biệt giai đoạn biên dịch frontend (Node.js) và môi trường phục vụ tĩnh (Nginx alpine)."
  },
  {
    id: "service:fontend_v3/Dockerfile:build",
    type: "service",
    name: "build",
    filePath: "fontend_v3/Dockerfile",
    lineRange: [2, 15],
    summary: "Giai đoạn build sử dụng node:20-alpine để cài đặt npm dependencies và biên dịch mã nguồn React Vite thành file tĩnh.",
    tags: ["build-stage", "node", "vite", "docker"],
    complexity: "simple"
  },
  {
    id: "service:fontend_v3/Dockerfile:nginx",
    type: "service",
    name: "nginx",
    filePath: "fontend_v3/Dockerfile",
    lineRange: [16, 27],
    summary: "Giai đoạn production sử dụng nginx:1.27.4-alpine phục vụ file tĩnh SPA trên cổng 80 kèm cấu hình reverse proxy.",
    tags: ["production-stage", "nginx", "web-server", "docker"],
    complexity: "simple"
  }
];

const edges = [
  {
    source: "service:fontend_v3/Dockerfile",
    target: "service:fontend_v3/Dockerfile:build",
    type: "contains",
    direction: "forward",
    weight: 1.0
  },
  {
    source: "service:fontend_v3/Dockerfile",
    target: "service:fontend_v3/Dockerfile:nginx",
    type: "contains",
    direction: "forward",
    weight: 1.0
  },
  {
    source: "config:fontend_v3/.dockerignore",
    target: "service:fontend_v3/Dockerfile",
    type: "configures",
    direction: "forward",
    weight: 0.6
  },
  {
    source: "service:fontend_v3/Dockerfile:nginx",
    target: "service:fontend_v3/Dockerfile:build",
    type: "depends_on",
    direction: "forward",
    weight: 0.6
  },
  {
    source: "service:fontend_v3/Dockerfile",
    target: "config:fontend_v3/package.json",
    type: "deploys",
    direction: "forward",
    weight: 0.7
  }
];

console.log("Batch 13 Nodes count:", nodes.length);
console.log("Batch 13 Edges count:", edges.length);

const output = { nodes, edges };
const outFile = "C:/Users/MaiThanhChu/Desktop/reup/Autoreup/.understand-anything/intermediate/batch-13.json";
fs.writeFileSync(outFile, JSON.stringify(output, null, 2), "utf8");
console.log("Updated", outFile);
