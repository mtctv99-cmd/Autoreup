import type { SchedulerStatus } from '../../lib/api';

const fixes = new Map([
  ['gpu_config', 'Sửa cấu hình GPU'], ['gpu_inventory', 'Kiểm tra danh sách GPU'],
  ['gpu_probe', 'Kiểm tra trình điều khiển và quyền đọc GPU'],
  ['gpu_unavailable', 'Kiểm tra thiết bị GPU'],
]);
const waits = new Map([
  ['gpu_busy', 'GPU bận'], ['gpu_memory', 'Thiếu bộ nhớ GPU'],
  ['gpu_utilization', 'Tải GPU cao'], ['gpu_temperature', 'GPU quá nóng'],
  ['gpu_lock', 'GPU đang bị khóa'], ['retry_backoff', 'Đang chờ thử lại'],
]);

export function workerStatus(w: SchedulerStatus['workers'][number], stale: boolean, now = Date.now()) {
  const fresh = (ms?: number | null) => typeof ms === 'number' && ms > 0 && now - ms < 90000 && ms <= now + 5000;
  const heartbeat = !w.last_seen_ms || stale ? 'Chưa rõ tín hiệu' :
    w.online && fresh(w.last_seen_ms) ? 'Tín hiệu mới' : 'Mất tín hiệu';
  const a = w.admission;
  const prefix = w.node_id + '-';
  const role = w.worker_id.startsWith(prefix)
    ? /^(.+)-[0-9]+$/.exec(w.worker_id.slice(prefix.length))?.[1] ?? '' : '';
  const base = { heartbeat, role, configured: w.stages, admitted: undefined as string[] | undefined };
  if (heartbeat !== 'Tín hiệu mới') return { ...base, status: stale || !w.last_seen_ms ? 'Chưa rõ' : 'Tín hiệu cũ',
    action: stale ? 'Chờ cập nhật' : 'Kiểm tra tiến trình và kết nối máy' };
  if (!a || !fresh(a.observed_at_ms) || !['ready', 'partial', 'blocked'].includes(a.state) ||
      !Array.isArray(a.configured_stages) || !Array.isArray(a.admitted_stages)) {
    return { ...base, status: 'Chưa rõ', action: 'Chưa có báo cáo nhận việc mới' };
  }
  const configured = a.configured_stages;
  const admitted = a.admitted_stages;
  const missing = configured.filter(stage => !admitted.includes(stage));
  const codes = missing.map(stage => a.reasons?.[stage] ?? '');
  const needsCheck = codes.some(code => !waits.has(code)) || (!missing.length && a.state !== 'ready');
  const status = a.state === 'partial' ? 'Nhận một phần' : needsCheck ? 'Cần kiểm tra' :
    a.state === 'blocked' ? 'Chờ tài nguyên' : w.leased ? 'Đang bận' : 'Sẵn sàng';
  const details = missing.map((stage, i) => stage + ' · ' + (fixes.get(codes[i]) ?? waits.get(codes[i]) ?? 'Chưa rõ nguyên nhân'));
  const action = !details.length ? '' : (needsCheck ? 'Cần kiểm tra · ' : 'Chờ tự thử lại · ') + details.join(' / ');
  return { heartbeat, role, configured, admitted, status, action };
}
