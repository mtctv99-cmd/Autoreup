import { useEffect, useState } from 'react';
import { getMaintenance, planRetry, type RetryState, type MaintenanceReview, type ReviewTask, type SchedulerStatus } from '../../lib/api';
import { Button } from '../../components/ui';
import { stageLabel } from '../Jobs/outputs';
import { maintenanceStages, stageCapacity, confirmed, currentAccepted, retryDelay, taskSummary, waitTime } from './maintenanceUtils';

export function age(ms: number) {
  if (!ms) return 'chưa có tín hiệu';
  const seconds = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  return (seconds < 60 ? seconds + ' giây' : seconds < 3600 ? Math.floor(seconds / 60) + ' phút' : Math.floor(seconds / 3600) + ' giờ') + ' trước';
}
const time = (date: string) => new Date(date).toLocaleString('vi-VN', { timeZone: 'Asia/Ho_Chi_Minh' }) + ' (VN)';
const reasons: Record<string, string> = {
  retry_remaining_failures: 'Hãy xử lý các tác vụ lỗi còn lại của cùng video để tiếp tục.',
  repair_or_rollback_upstream_artifacts: 'Thiếu tệp đầu vào. Khôi phục tệp hoặc quay lại công đoạn trước để tạo lại.',
  already_scheduled: 'Đã lên lịch', review_delivery: 'Kiểm tra lượt đăng trước', job_closed: 'Video đã đóng',
  resume_job_first: 'Tiếp tục xử lý video trước', obsolete_revision: 'Phiên bản đã cũ', check_leases: 'Kiểm tra lượt xử lý đang giữ tác vụ',
  output_exists: 'Đã có kết quả', duplicate_task: 'Trùng tác vụ', check_dependencies: 'Còn công đoạn chưa hoàn tất',
};

function progress(state: RetryState) {
  const names: Record<string, string> = { failed: 'lỗi', running: 'đang chạy', pending: 'đang chờ', waiting_retry: 'chờ thử lại', interrupted: 'gián đoạn', paused: 'tạm dừng' };
  return [state.job_state && 'Video ' + (names[state.job_state] ?? state.job_state),
    state.remaining_blockers != null && state.remaining_blockers > 0 && state.remaining_blockers + ' lỗi đang chặn video',
  ].filter(Boolean).join(' · ');
}

export function RetryForm({ task, submit, disabled }: { task: ReviewTask; submit: (seconds: number) => void; disabled: boolean }) {
  const [input, setInput] = useState('');
  const delay = retryDelay(task, input);
  if (retryDelay(task, '0') === null) return <p className="text-amber-600">{task.blocked_reason ? reasons[task.blocked_reason] ?? task.blocked_reason : 'Chỉ xem · Không đủ thông tin hoặc quyền thử lại'}</p>;
  // Older servers omit the last attempt class.
  const warning = task.status === 'dead_letter' && (task.error_class == null || task.error_class === 'RateLimit') && task.run_after && Date.parse(task.run_after) > Date.now()
    ? (task.error_class === 'RateLimit' ? 'Giới hạn nhà cung cấp (Retry-After)' : 'Nếu lần cuối bị nhà cung cấp giới hạn tần suất (Retry-After)') + ', sớm nhất từ ' + time(task.run_after) + ', kể cả khi chọn 0 giây. Nếu chọn chờ lâu hơn, dùng thời gian đã chọn.'
    : '';
  return <form className="flex flex-wrap items-center gap-2" onSubmit={e => {
    e.preventDefault();
    if (disabled || delay === null) return;
    if (window.confirm('Thử lại một lần tác vụ #' + task.task_id + ' (' + stageLabel(task.stage) + ') của video ' + task.job_id + ' sau ít nhất ' + delay + ' giây?' + (warning ? '\n' + warning : ''))) submit(delay);
  }}>
    {warning && <p className="w-full text-amber-600">{warning}</p>}
    <label>Chờ (giây) <input className="w-28 rounded border border-border bg-surface p-2" type="text" inputMode="numeric" required
      value={input} disabled={disabled} onChange={e => setInput(e.target.value)} aria-invalid={!!input && delay === null} /></label>
    <Button type="submit" size="sm" disabled={disabled || delay === null}>Hẹn thử lại</Button>
    <span>{delay === null ? 'Nhập số nguyên từ 0 đến 604800' : delay === 0 ? 'Ngay khi có thể' : 'Sớm nhất sau ' + delay + ' giây'}</span>
  </form>;
}

export function Maintenance({ data, node, stale }: { data: SchedulerStatus; node: string; stale: boolean }) {
  const [review, setReview] = useState<MaintenanceReview>();
  const [offline, setOffline] = useState(false);
  const [busy, setBusy] = useState<number>();
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [accepted, setAccepted] = useState(new Set<string>());
  useEffect(() => {
    if (busy != null) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const next = await getMaintenance();
        if (!cancelled) { setAccepted(previous => currentAccepted(previous, next.tasks)); setReview(next); setOffline(false); }
      } catch { if (!cancelled) { setReview(undefined); setOffline(true); } }
      if (!cancelled) timer = setTimeout(poll, 5000);
    }
    void poll();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [busy]);

  async function retry(task: ReviewTask, delay: number, key: string) {
    setBusy(task.task_id); setError(''); setNotice('');
    try {
      const result = await planRetry(task, delay);
      if (!confirmed(task.task_id, result)) throw new Error('Phản hồi không hợp lệ');
      setAccepted(previous => new Set(previous).add(key));
      setNotice(['Đã xếp hàng #' + task.task_id + ' · Sớm nhất từ ' + time(result.run_after),
        result.delay_seconds != null && result.delay_seconds > delay && 'Đã chọn ' + delay + ' giây · Giới hạn nhà cung cấp yêu cầu chờ ' + result.delay_seconds + ' giây', progress(result),
        result.blocked_reason && (reasons[result.blocked_reason] ?? result.blocked_reason)].filter(Boolean).join(' · '));
    } catch {
      setError('Chưa xác nhận được lịch #' + task.task_id + '. Kiểm tra lại danh sách.');
    } finally { setReview(undefined); setBusy(undefined); }
  }
  const queues = stale ? [] : data.queues.filter(q => q.stage !== 'publish');
  const stages = maintenanceStages(data, review?.stages.map(s => s.stage) ?? [], stale);
  return <>
    {stale ? <p>Chỉ hiển thị số liệu bảo trì khi tải được từ máy chủ.</p> : <p className="text-xs text-content-muted">Hàng đợi và lỗi trên mọi máy. Số sẵn sàng theo cấu hình nhận dạng và giới hạn tài nguyên. Worker theo máy đã chọn, có thể hỗ trợ nhiều công đoạn. Yêu cầu theo vai trò riêng trên mỗi máy.</p>}
    {!stale && data.draining && <p>Đang bảo trì. Tác vụ đã hẹn phải chờ hệ thống tiếp tục. Lượt tải lên chưa rõ kết quả vẫn có thể được kiểm tra.</p>}
    {!stale && !stages.size && <p>Chưa có hàng đợi.</p>}
    <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
      {[...stages].map(stage => {
        const q = queues.find(row => row.stage === stage);
        const counts = review?.stages.find(row => row.stage === stage);
        const { online, admitted, blocked, unknown, busy: working, uncertain, last, desired, role, source } = stageCapacity(data, stage, node);
        return <div key={stage} className="min-w-0 rounded bg-surface-muted p-3 text-xs leading-5 tabular-nums">
          <strong>{stage === 'upload' ? 'Tải lên' : stageLabel(stage)}</strong>
          {q && <p>{q.pending} chờ · {q.runnable} sẵn sàng · {q.leased} đang xử lý</p>}
          {!stale && <>
          <p>Được nhận việc {admitted} · Bị chặn {blocked} · Chưa rõ {unknown}</p>
          {q && q.runnable > 0 && admitted === 0 && <p className="font-semibold text-amber-600">Có việc sẵn sàng nhưng chưa xác nhận được worker nào có thể nhận việc trong phạm vi đã chọn.</p>}
          {uncertain > 0 && <p>Chưa rõ công đoạn của {uncertain} worker đang bận.</p>}
          <p>Worker trực tuyến {online} · Đang bận {working}{desired != null && ' · Yêu cầu ' + role + ' (' + data.pool_node_id + ') · ' + source + ' ' + desired}</p>
          <p className={online ? 'text-content-muted' : 'text-amber-600'}>{!last ? 'Chưa có worker đăng ký hỗ trợ' : (online ? 'Tín hiệu cuối' : 'Không có worker trực tuyến') + ' · ' + age(last)}</p>
          </>}
          {counts && <p>{counts.failed} lỗi · {counts.dead_letter} hết lượt · {counts.retrying} chờ thử{counts.capacity_waiting != null && ' · ' + counts.capacity_waiting + ' chờ tài nguyên'} · {counts.actionable} có thể hẹn</p>}
        </div>;
      })}
    </div>
    <h3 className="font-semibold">Tác vụ lỗi và đang chờ trên mọi máy {review && '(' + review.tasks.length + ')'}</h3>
    {error && <p role="alert">{error}</p>}
    <p role="status">{busy != null ? 'Đang gửi yêu cầu cho #' + busy : review && notice}</p>
    {offline ? <p role="alert">Không tải được dữ liệu bảo trì. Máy chủ có thể chưa hỗ trợ. Sẽ tự thử lại.</p> : !review ? <p role="status">Đang tải tác vụ…</p> : !review.tasks.length ? <p>Không có tác vụ cần xem lại.</p> :
      <div className="max-h-96 space-y-2 overflow-auto" tabIndex={0}>
        {review.tasks.map(task => {
          const key = task.task_id + '/' + task.revision;
          return <article key={key} className="space-y-1 rounded border border-border p-3 text-xs [overflow-wrap:anywhere]">
            <strong>#{task.task_id} · {stageLabel(task.stage)} · Video {task.job_id}</strong>
            <p>{taskSummary(task)}</p>
            {task.status === 'pending' && <p>{waitTime(task, time)}</p>}
            {task.job_state && <p>{progress(task)}</p>}
            {(task.status !== 'pending' || (task.blocked_reason && task.blocked_reason !== 'already_scheduled')) && <RetryForm task={task} disabled={stale || busy != null || accepted.has(key)} submit={delay => retry(task, delay, key)} />}
          </article>;
        })}
      </div>}
  </>;
}
