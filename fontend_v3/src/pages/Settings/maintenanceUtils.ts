import type { ReviewTask, SchedulerStatus } from '../../lib/api';

const reasonLabels: Record<string, string> = {
  capacity_unavailable: 'Chưa đủ tài nguyên', gpu_oom: 'Thiếu bộ nhớ GPU', rate_limited: 'Bị giới hạn tần suất',
  invalid_input: 'Đầu vào không hợp lệ', invalid_output: 'Đầu ra không hợp lệ', permanent_failure: 'Lỗi không thể tự khắc phục',
  transient_failure: 'Lỗi tạm thời', cancelled: 'Đã hủy', unknown: 'Chưa rõ nguyên nhân',
};

export function taskSummary(task: ReviewTask) {
  const status = task.status === 'pending'
    ? task.wait_kind === 'capacity' ? 'Chờ tài nguyên' : 'Đã xếp hàng thử lại'
    : task.status === 'dead_letter' ? 'Đã hết lượt' : 'Thất bại';
  const code = task.reason || task.last_error_code || 'unknown';
  return [status, reasonLabels[code] ?? code, 'Đã thử lại ' + task.retry_count + ' lần'].join(' · ');
}

export function waitTime(task: ReviewTask, format: (date: string) => string) {
  if (task.status !== 'pending') return '';
  const date = task.run_after && Number.isFinite(Date.parse(task.run_after)) ? format(task.run_after) : '';
  if (task.delay_elapsed === true) return 'Đã hết thời gian chờ' + (date ? ' lúc ' + date : '') + ' · Vẫn chờ điều phối';
  return date ? 'Sớm nhất từ ' + date : '';
}

export function retryDelay(task: ReviewTask, input: string) {
  if (!['failed', 'dead_letter'].includes(task.status) || task.can_retry !== true || task.blocked_reason !== null ||
      !Number.isSafeInteger(task.task_id) || task.task_id <= 0 || typeof task.revision !== 'string' ||
      !task.revision || task.revision.length > 80 || !/^[0-9]+$/.test(input) || Number(input) > 604800) return null;
  return Number(input);
}

export function pools(data: SchedulerStatus) {
  if (data.pool_profile !== 'specialized-24' || !data.pool_node_id || data.pool_node_id === '*' ||
      !Array.isArray(data.scale) || !Array.isArray(data.controllable_roles)) return [];
  return data.controllable_roles.flatMap(role => {
    const bounds = data.pool_bounds?.[role];
    const stages = data.pool_stages?.[role];
    if (!Array.isArray(bounds) || bounds.length !== 3 || !bounds.every(Number.isInteger) ||
        !Array.isArray(stages) || !stages.length || !stages.every(s => typeof s === 'string')) return [];
    const [min, initial, max] = bounds;
    return min >= 0 && min <= initial && initial <= max && max <= 64 ? [{role, stages, min, initial, max}] : [];
  });
}

export function resolveScale(data: SchedulerStatus, pool: ReturnType<typeof pools>[number], node: string) {
  const host = data.pool_node_id;
  if (!host || host === '*' || (node !== '*' && node !== host)) return;
  const read = (id: string) => data.scale.find(row => row.stage === pool.role && row.node_id === id &&
    Number.isInteger(row.desired) && row.desired >= pool.min && row.desired <= pool.max)?.desired;
  const local = read(host);
  const global = read('*');
  const fallback = global ?? pool.initial;
  return { target: host, selected: local ?? -1, fallback, desired: local ?? fallback,
    source: local != null ? 'Máy' : global != null ? 'Toàn hệ thống' : 'Cấu hình ban đầu' };
}

type Worker = SchedulerStatus['workers'][number] & { assignments?: readonly { stage: string }[] | null };

export function maintenanceStages(data: SchedulerStatus, failures: string[], stale: boolean) {
  if (stale) return new Set(failures);
  return new Set([...data.queues.map(q => q.stage), ...failures, ...Object.values(data.pool_stages ?? {}).flat(),
    ...data.workers.flatMap(w => w.stages)].filter(stage => stage && stage !== 'publish'));
}

export function stageCapacity(data: SchedulerStatus, stage: string, node: string, now = Date.now()) {
  const workers: Worker[] = data.workers.filter(w => (node === '*' || node === w.node_id) && w.stages.includes(stage));
  // Match workerStatus heartbeat and admission expiry independently.
  const fresh = (ms?: number | null) => typeof ms === 'number' && ms > 0 && now - ms < 90000 && ms <= now + 5000;
  let admitted = 0, blocked = 0, unknown = 0, busy = 0, uncertain = 0;
  for (const w of workers) {
    if (!w.online) continue;
    if (w.assignments?.some(a => a.stage === stage)) busy++;
    else if (w.leased > (w.assignments?.length ?? 0)) {
      if (w.stages.length === 1) busy++;
      else uncertain++;
    }
    const a = w.admission;
    if (!fresh(w.last_seen_ms) || !a || !fresh(a.observed_at_ms) ||
        !Array.isArray(a.configured_stages) || !a.configured_stages.includes(stage) ||
        !Array.isArray(a.admitted_stages) || !['ready', 'partial', 'blocked'].includes(a.state)) unknown++;
    else if (a.state !== 'blocked' && a.admitted_stages.includes(stage)) admitted++;
    else blocked++;
  }
  const pool = pools(data).find(p => p.stages.includes(stage));
  const scale = pool && resolveScale(data, pool, node);
  return {
    online: workers.filter(w => w.online).length,
    last: workers.reduce((max, w) => Math.max(max, w.last_seen_ms), 0),
    busy, uncertain, admitted, blocked, unknown,
    role: scale && pool?.role,
    desired: scale?.desired,
    source: scale?.source,
  };
}

// Legacy occupancy includes leased workers whose stage cannot be resolved.
export function capacity(data: SchedulerStatus, stage: string, node: string) {
  const { online, last, busy, uncertain, role, desired, source } = stageCapacity(data, stage, node);
  return { online, last, busy: busy + uncertain, role, desired, source };
}

export function currentAccepted(previous: Set<string>, tasks: ReviewTask[]) {
  return new Set(tasks.map(t => t.task_id + '/' + t.revision).filter(key => previous.has(key)));
}

export function confirmed(id: number, result: { scheduled: boolean; task_id: number; run_after: string }) {
  return result?.scheduled === true && result.task_id === id && typeof result.run_after === 'string' && Number.isFinite(Date.parse(result.run_after));
}
