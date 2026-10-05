// Build knowledge-graph fragments from extract-structure results + batchImportData.
// Vietnamese summaries/tags. Run: node build-graph.mjs <batchIndex>
const fs = require('fs');
const path = require('path');

const PROJECT_ROOT = 'C:/Users/MaiThanhChu/Desktop/reup/Autoreup';
const UA_DIR = PROJECT_ROOT + '/.understand-anything';
const bi = process.argv[2];
if (!bi) { console.error('missing batchIndex'); process.exit(1); }

const batches = JSON.parse(fs.readFileSync(UA_DIR + '/intermediate/batches.json', 'utf-8'));
const batch = batches.batches.find(x => String(x.batchIndex) === String(bi));
if (!batch) { console.error('batch not found: ' + bi); process.exit(1); }
const extract = JSON.parse(fs.readFileSync(UA_DIR + '/tmp/ua-file-extract-results-' + bi + '.json', 'utf-8'));
const byPath = {};
for (const r of extract.results) byPath[r.path] = r;

// --- helpers ---
function headComment(p, maxLines = 60) {
  try {
    const full = path.join(PROJECT_ROOT, p.replace(/\//g, path.sep));
    const text = fs.readFileSync(full, 'utf-8');
    const lines = text.split('\n').slice(0, maxLines);
    // module docstring
    const m = text.match(/^("""|''')([\s\S]{1,600}?)\1/);
    if (m) return m[2].replace(/\s+/g, ' ').trim().slice(0, 400);
    const comments = lines.filter(l => l.trim().startsWith('#')).map(l => l.trim().replace(/^#+\s?/, '')).join(' ');
    return comments.slice(0, 400);
  } catch (e) { return ''; }
}
function splitName(n) { return n.replace(/_/g, ' '); }
function complexity(nonEmpty) {
  if (nonEmpty == null) return 'simple';
  if (nonEmpty < 50) return 'simple';
  if (nonEmpty <= 200) return 'moderate';
  return 'complex';
}
function fileTags(p, r) {
  const t = new Set();
  const base = p.split('/').pop();
  if (p.includes('/tests/') || base.startsWith('test_')) { t.add('test'); t.add('kiem-thu'); }
  if (p.includes('/routes/')) { t.add('api-handler'); t.add('dinh-tuyen'); }
  if (p.includes('/services/')) { t.add('service'); t.add('lop-dich-vu'); }
  if (p.includes('/config/')) { t.add('configuration'); t.add('cau-hinh'); }
  if (p.includes('/control/')) { t.add('dieu-phoi'); t.add('runtime'); }
  if (p.includes('/workers/')) { t.add('worker'); t.add('tac-vu-nen'); }
  if (p.includes('browser')) { t.add('trinh-duyet'); }
  if (p.includes('tts')) { t.add('tts'); t.add('giong-noi'); }
  if (p.includes('bilibili') || p.includes('facebook') || p.includes('publish') || p.includes('upload')) { t.add('dang-tai'); t.add('nen-tang'); }
  if (p.includes('watcher')) { t.add('giam-sat'); t.add('watcher'); }
  if (p.includes('metrics') || p.includes('logs')) { t.add('giam-sat'); t.add('quan-trac'); }
  if (p.includes('db')) { t.add('database'); t.add('sqlite'); }
  if (p.includes('schemas')) { t.add('schema'); t.add('kiem-chung-du-lieu'); }
  if (p.includes('setting') || p.includes('activation') || p.includes('profile')) { t.add('cau-hinh'); }
  if (p.includes('short_film')) { t.add('phim-ngan'); }
  if (p.includes('job')) { t.add('cong-viec'); }
  if (base === 'app.py' || base === 'runtime.py') { t.add('entry-point'); t.add('khoi-dong'); }
  if (base === '__init__.py') { t.add('barrel'); t.add('goi-python'); }
  const arr = [...t];
  while (arr.length < 3) arr.push(['backend', 'python', 'pipeline-xu-ly'].find(x => !arr.includes(x)));
  return arr.slice(0, 5);
}
function symTags(kind, name, p) {
  const t = [];
  if (p.includes('/tests/')) { t.push('test', 'kiem-thu'); }
  else if (kind === 'class') { t.push('lop', 'mo-hinh'); }
  else { t.push('ham', 'xu-ly'); }
  const n = name.toLowerCase();
  if (/test_|_test|assert|fixture/.test(n)) t.push('kiem-thu');
  if (/route|router|endpoint|api|get_|post_|put_|delete_|patch_/.test(n)) t.push('api-handler');
  if (/worker|job|task|queue|schedule|publish|upload/.test(n)) t.push('tac-vu-nen');
  if (/db|query|migration|seed/.test(n)) t.push('database');
  if (/setting|config|profile|activation/.test(n)) t.push('cau-hinh');
  if (/tts|voice|audio|transcript|stt|translat/.test(n)) t.push('tts');
  if (/browser|playwright|scraper|bilibili|facebook/.test(n)) t.push('tu-dong-hoa-trinh-duyet');
  if (/watch|poll|reconcile|regist/.test(n)) t.push('dieu-phoi');
  if (/metric|log|telemetry/.test(n)) t.push('quan-trac');
  if (/valid|schema|sanit|normal/.test(n)) t.push('kiem-chung-du-lieu');
  const u = [...new Set(t)];
  while (u.length < 3) u.push('backend');
  return u.slice(0, 5);
}

// Role descriptions (Vietnamese) per file — grounded in path + top symbols.
function fileSummary(p, r, doc) {
  const funcs = (r.functions || []).map(f => f.name);
  const classes = (r.classes || []).map(c => c.name);
  const syms = [...classes, ...funcs].slice(0, 6).join(', ');
  const roleMap = [
    [/adapters_tts/, 'Adapter TTS, chuẩn hóa các engine giọng nói cho pipeline xử lý media'],
    [/api\/app\.py/, 'Điểm khởi động FastAPI, đăng ký router, middleware và vòng đời runtime'],
    [/routes\/__init__/, 'Gói router API, tập hợp các module định tuyến con'],
    [/routes\/api\.py/, 'Router API tổng hợp, gom endpoint quản trị pipeline và điều phối worker'],
    [/routes\/crud/, 'Endpoint CRUD cài đặt, nhà cung cấp, giọng nói và cấu hình pipeline'],
    [/external_upload/, 'Endpoint nhận yêu cầu đăng tải từ hệ thống ngoài, đẩy vào hàng đợi upload'],
    [/routes\/jobs/, 'Endpoint truy vấn và điều khiển job xử lý media'],
    [/routes\/metrics/, 'Endpoint xuất chỉ số giám sát và trạng thái worker'],
    [/short_films/, 'Endpoint quản lý lô phim ngắn và tập phim theo dõi'],
    [/routes\/workers/, 'Endpoint điều khiển worker (mở rộng, dừng, trạng thái)'],
    [/api\/schemas/, 'Schema Pydantic dùng chung cho request/response của API'],
    [/services\/__init__/, 'Gói service API, đánh dấu package Python'],
    [/services\/actions/, 'Service thực thi hành động điều khiển worker và pipeline qua reconciler'],
    [/services\/artifacts/, 'Service truy xuất đường dẫn artifact/sản phẩm của job'],
    [/services\/jobs\.py/, 'Service nghiệp vụ job: tạo, truy vấn trạng thái, phân trang và lịch sử pipeline'],
    [/services\/logs/, 'Service đọc nhật ký hệ thống phục vụ API'],
    [/services\/metrics/, 'Service tổng hợp chỉ số pipeline và trạng thái worker'],
    [/services\/profiles/, 'Service quản lý hồ sơ trình duyệt và cấu hình đích đăng tải'],
    [/services\/settings/, 'Service đọc/ghi cài đặt runtime, kích hoạt và kiểm tra tầng dịch vụ'],
    [/services\/system/, 'Service trạng thái hệ thống, worker và điều khiển quy mô'],
    [/services\/upload_queue/, 'Service hàng đợi đăng tải đa nền tảng'],
    [/services\/watcher\.py$/, 'Lớp tương thích watcher, ủy thác sang service watcher chính'],
    [/services\/workers\.py/, 'Service quản lý worker: liệt kê, mở rộng, dừng qua reconciler/registry'],
    [/browser_controller\/worker/, 'Worker điều khiển trình duyệt, thực thi lệnh mở URL, quét và đồng bộ phiên'],
    [/config\/activation/, 'Quản lý chế độ kích hoạt và chính sách dự phòng của cấu hình runtime'],
    [/config\/runtime_settings/, 'Đọc/ghi cài đặt runtime, hợp nhất file cấu hình và biến môi trường'],
    [/config\/schemas/, 'Định nghĩa schema và giá trị mặc định cho toàn bộ cài đặt hệ thống'],
    [/control\/process_manager/, 'Quản lý tiến trình worker: khởi tạo, giám sát và thu hồi'],
    [/control\/reconciler/, 'Đối soát trạng thái mong muốn/thực tế của worker và điều phối thay đổi'],
    [/control\/registry/, 'Registry tiến trình worker, theo dõi PID và trạng thái sống'],
    [/control\/runtime/, 'Trình quản lý runtime trung tâm, giữ blackboard và điều phối vòng đời'],
    [/core\/watcher_state/, 'Quản lý trạng thái nguồn theo dõi, playlist và lô phim ngắn'],
    [/data\/db/, 'Lớp truy cập SQLite: cài đặt, nhà cung cấp, hồ sơ, tài khoản và danh sách phát'],
    [/runtime\.py$/, 'Điểm vào runtime, khởi động API và các worker nền của hệ thống'],
    [/services\/__init__\.py$/, 'Gói service nghiệp vụ, tái xuất cài đặt dùng chung'],
    [/admin_config/, 'Service cầu nối cấu hình quản trị, đồng bộ SQLite từ cài đặt đang hoạt động'],
    [/bilibili_scraper/, 'Service trích xuất dữ liệu Bilibili qua trình duyệt/playwright'],
    [/bilibili_service\.py/, 'Service tài khoản Bilibili: đăng nhập QR, làm mới phiên và trạng thái'],
    [/bilibili_source_service/, 'Service nguồn Bilibili: theo dõi uploader/playlist và phát hiện video mới'],
    [/browser_profile_sessions/, 'Quản lý phiên hồ sơ trình duyệt, khóa và tái sử dụng context'],
    [/facebook_playwright/, 'Tự động hóa Facebook bằng Playwright: quét trang và kiểm tra phiên'],
    [/publish_service/, 'Service xuất bản: lập lịch, kiểm tra chính sách âm thanh và đẩy đăng tải'],
    [/tts_service/, 'Service TTS: chọn engine/giọng nói và tổng hợp âm thanh cho segment'],
    [/upload_schedule/, 'Lập lịch đăng tải: tính slot, giới hạn song song và hàng đợi theo kênh'],
    [/services\/watcher\.py$/, 'Service watcher: quét nguồn, tạo job tập mới và quản lý playlist/phim ngắn'],
    [/publish_bridge/, 'Cầu nối publish: chuyển yêu cầu đăng tải tới service upload và DB'],
    [/watcher_command_handler/, 'Xử lý lệnh watcher: tiếp nhận và thực thi lệnh từ hàng đợi'],
    [/watcher_worker/, 'Worker watcher chạy nền: quét nguồn Bilibili và sinh job pipeline'],
    [/test_admin_config/, 'Kiểm thử service admin_config: đồng bộ cấu hình và backfill SQLite'],
    [/test_api_jobs_service/, 'Kiểm thử service job: tạo job, phân trang và trạng thái pipeline'],
    [/test_api_routes/, 'Bộ kiểm thử API diện rộng: route, worker, artifact và kiểm soát mở rộng'],
    [/test_bilibili_qr_login/, 'Kiểm thử luồng đăng nhập Bilibili bằng mã QR'],
    [/test_bilibili_refresh/, 'Kiểm thử làm mới phiên tài khoản Bilibili'],
    [/test_bilibili_source_service/, 'Kiểm thử service nguồn Bilibili: phát hiện video mới'],
    [/test_browser_profile/, 'Kiểm thử quản lý phiên hồ sơ trình duyệt và khóa context'],
    [/test_external_upload_api/, 'Kiểm thử API upload ngoài: tiếp nhận và xếp hàng đăng tải'],
    [/test_frontend_alignment/, 'Kiểm thử căn chỉnh frontend-backend: schema job, profile và hàng đợi'],
    [/test_metrics_and_workers/, 'Kiểm thử endpoint metrics và quản lý worker'],
    [/test_platform_audio_policy/, 'Kiểm thử chính sách âm thanh theo nền tảng khi xuất bản'],
    [/test_runtime_entrypoint/, 'Kiểm thử điểm vào runtime: khởi động, đối soát và dọn dẹp'],
    [/test_runtime_settings/, 'Kiểm thử runtime_settings: hợp nhất cấu hình, voice engine và render'],
    [/test_singleton_workers/, 'Kiểm thử tính đơn nhất của worker qua reconciler/registry'],
    [/test_tts_service/, 'Kiểm thử service TTS: chọn engine và tổng hợp giọng'],
    [/test_tts_voice_seed/, 'Kiểm thử seed dữ liệu giọng nói TTS mặc định trong DB'],
    [/test_tts_worker/, 'Kiểm thử worker TTS: tổng hợp âm thanh theo segment'],
    [/test_upload_schedule/, 'Kiểm thử lập lịch upload: slot, giới hạn và hàng đợi'],
    [/test_upload_schedule_debug/, 'Kiểm thử gỡ lỗi lập lịch upload với publish service'],
    [/test_worker_grouping/, 'Kiểm thử nhóm worker và điều khiển quy mô qua reconciler'],
  ];
  let role = 'Module nghiệp vụ của pipeline xử lý media';
  for (const [re, desc] of roleMap) { if (re.test(p)) { role = desc; break; } }
  let s = role + '.';
  if (syms) s += ' Định nghĩa chính: ' + syms + '.';
  if (doc) s += ' ' + doc.slice(0, 180);
  return s.slice(0, 500);
}

const nodes = [];
const edges = [];
const expSet = {}; // path -> Set(export names)
for (const r of extract.results) {
  expSet[r.path] = new Set((r.exports || []).map(e => e.name));
}

for (const f of batch.files) {
  const r = byPath[f.path];
  const base = f.path.split('/').pop();
  const nonEmpty = r ? r.nonEmptyLines : f.sizeLines;
  const doc = headComment(f.path);
  const summary = fileSummary(f.path, r || { functions: [], classes: [] }, doc);
  nodes.push({
    id: 'file:' + f.path,
    type: 'file',
    name: base,
    filePath: f.path,
    summary, tags: fileTags(f.path, r), complexity: complexity(nonEmpty)
  });
  if (!r) continue;
  const exp = expSet[f.path];
  for (const fn of (r.functions || [])) {
    const len = (fn.endLine - fn.startLine) + 1;
    if (!(len >= 10 || exp.has(fn.name))) continue;
    const params = (fn.params || []).slice(0, 5).join(', ');
    nodes.push({
      id: 'function:' + f.path + ':' + fn.name,
      type: 'function', name: fn.name, filePath: f.path,
      lineRange: [fn.startLine, fn.endLine],
      summary: 'Hàm ' + splitName(fn.name) + (params ? ' (' + params + ')' : '') + ' trong ' + base + ', tham gia ' + fileSummary(f.path, r, '').split('.')[0].toLowerCase() + '.',
      tags: symTags('function', fn.name, f.path),
      complexity: len > 80 ? 'complex' : (len > 25 ? 'moderate' : 'simple')
    });
    edges.push({ source: 'file:' + f.path, target: 'function:' + f.path + ':' + fn.name, type: 'contains', direction: 'forward', weight: 1.0 });
    if (exp.has(fn.name)) edges.push({ source: 'file:' + f.path, target: 'function:' + f.path + ':' + fn.name, type: 'exports', direction: 'forward', weight: 0.8 });
  }
  for (const c of (r.classes || [])) {
    const len = (c.endLine - c.startLine) + 1;
    const methods = c.methods || [];
    if (!(methods.length >= 2 || len >= 20 || exp.has(c.name))) continue;
    nodes.push({
      id: 'class:' + f.path + ':' + c.name,
      type: 'class', name: c.name, filePath: f.path,
      lineRange: [c.startLine, c.endLine],
      summary: 'Lớp ' + c.name + ' trong ' + base + ' với ' + methods.length + ' phương thức' + (methods.length ? ' (' + methods.slice(0, 5).join(', ') + ')' : '') + ', phục vụ ' + fileSummary(f.path, r, '').split('.')[0].toLowerCase() + '.',
      tags: symTags('class', c.name, f.path),
      complexity: len > 200 ? 'complex' : (len > 60 ? 'moderate' : 'simple')
    });
    edges.push({ source: 'file:' + f.path, target: 'class:' + f.path + ':' + c.name, type: 'contains', direction: 'forward', weight: 1.0 });
    if (exp.has(c.name)) edges.push({ source: 'file:' + f.path, target: 'class:' + f.path + ':' + c.name, type: 'exports', direction: 'forward', weight: 0.8 });
  }
}

// imports edges 1:1 from batchImportData
let expectedImports = 0;
for (const f of batch.files) {
  const targets = (batch.batchImportData && batch.batchImportData[f.path]) || [];
  expectedImports += targets.length;
  for (const t of targets) {
    edges.push({ source: 'file:' + f.path, target: 'file:' + t, type: 'imports', direction: 'forward', weight: 0.7 });
  }
}
const gotImports = edges.filter(e => e.type === 'imports').length;
if (gotImports !== expectedImports) { console.error('IMPORT MISMATCH expected=' + expectedImports + ' got=' + gotImports); process.exit(1); }

// tested_by: emit test -> production (merge script flips to production -> test).
// This keeps edge source inside this batch so part-splitting preserves it.
for (const f of batch.files) {
  if (!(/\/tests\//.test(f.path) || /test_/.test(f.path.split('/').pop()))) continue;
  const targets = (batch.batchImportData && batch.batchImportData[f.path]) || [];
  for (const t of targets) {
    if (/\/tests\//.test(t) || /test_/.test(t.split('/').pop())) continue;
    edges.push({ source: 'file:' + f.path, target: 'file:' + t, type: 'tested_by', direction: 'forward', weight: 0.5 });
  }
}

console.log('batch ' + bi + ': files=' + batch.files.length + ' nodes=' + nodes.length + ' edges=' + edges.length + ' imports=' + gotImports);

// split per spec
const nodeCount = nodes.length, edgeCount = edges.length;
const interDir = UA_DIR + '/intermediate';
function writePart(suffix, nds, egs) {
  const p = interDir + '/batch-' + bi + suffix + '.json';
  fs.writeFileSync(p, JSON.stringify({ nodes: nds, edges: egs }, null, 1));
  // validate JSON
  JSON.parse(fs.readFileSync(p, 'utf-8'));
  console.log('wrote ' + p + ' nodes=' + nds.length + ' edges=' + egs.length);
}
if (nodeCount <= 60 && edgeCount <= 120) {
  writePart('', nodes, edges);
} else {
  const filesSortedAll = [...batch.files].sort((a, b) => a.path.localeCompare(b.path));
  let parts = Math.ceil(Math.max(nodeCount / 60, edgeCount / 120));
  parts = Math.min(parts, filesSortedAll.length);
  const chunks = Array.from({ length: parts }, () => []);
  filesSortedAll.forEach((f, idx) => chunks[idx % parts].push(f));
  const nodeIds = new Set(nodes.map(n => n.id));
  for (let k = 0; k < parts; k++) {
    const chunk = chunks[k].sort((a, b) => a.path.localeCompare(b.path));
    const cset = new Set(chunk.map(f => f.path));
    const pNodes = nodes.filter(n => cset.has(n.filePath));
    const pNodeIds = new Set(pNodes.map(n => n.id));
    const pEdges = edges.filter(e => pNodeIds.has(e.source));
    // validate edge targets
    for (const e of pEdges) {
      const ok = pNodeIds.has(e.target)
        || e.target.startsWith('file:')
        || e.target.startsWith('function:')
        || e.target.startsWith('class:');
      if (!ok) { console.error('BAD EDGE TARGET ' + e.source + ' -> ' + e.target); process.exit(1); }
    }
    writePart('-part-' + (k + 1), pNodes, pEdges);
  }
}
