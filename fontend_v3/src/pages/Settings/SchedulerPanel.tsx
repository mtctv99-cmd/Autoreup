import { pools, resolveScale } from "./maintenanceUtils";
import { Maintenance, age } from "./Maintenance";
import { workerStatus } from "./workerStatus";
import { useEffect, useState } from "react";
import { getSchedulerStatus, setSchedulerScale, type SchedulerStatus } from "../../lib/api";
import { Button } from "../../components/ui";
import { stageLabel } from "../Jobs/outputs";

const discoveryStates = {
  fresh: 'Cập nhật đúng hạn', stale: 'Chu kỳ chậm', error: 'Lượt quét gặp lỗi',
  stopped: 'Đã dừng', unknown: 'Chưa rõ trạng thái',
};

function AdmissionReport({ row }: { row: NonNullable<SchedulerStatus['profile_backlog']>[number] }) {
  // Legacy rows include workers without admission telemetry in both counts.
  const legacy = row.stt_profile == null;
  const confirmed = legacy ? Math.max(0, row.matching_online - row.unknown_profile) : row.matching_online;
  return <>
    {confirmed > 0
      ? <>{confirmed} worker trực tuyến đã báo cấu hình phù hợp. Trong số đó, {row.matching_admitted} worker báo được phép nhận tác vụ.</>
      : legacy ? 'Chưa có worker trực tuyến nào báo trạng thái nhận tác vụ cho công đoạn này.'
        : 'Chưa có worker trực tuyến nào xác nhận cấu hình STT phù hợp.'}
    {row.unknown_profile > 0 && <> {row.unknown_profile} worker trực tuyến chưa cung cấp đủ dữ liệu để xác định {legacy ? 'quyền nhận tác vụ' : 'cấu hình STT hoặc quyền nhận tác vụ'}.</>}
  </>;
}

export function SchedulerSignals({ data }: { data: SchedulerStatus }) {
  const scan = data.discovery;
  const warnings = data.profile_backlog?.filter(row => row.eligible_count > 0 && row.matching_admitted === 0);
  return <section className="space-y-1 text-xs tabular-nums" aria-label="Quét nguồn và cấu hình nhận dạng">
    <p><strong>Discovery · Quét nguồn</strong> · <span className={scan && scan.status !== 'fresh' ? 'text-amber-600' : ''}>{discoveryStates[scan?.status ?? 'unknown']}</span>
      {scan?.heartbeat_age_sec != null && <> · Tín hiệu cách đây {scan.heartbeat_age_sec} giây</>}
      {scan?.last_success_at_ms != null && <> · Thành công gần nhất {age(scan.last_success_at_ms)}</>}
      {scan?.scanned != null && <> · Đã quét {scan.scanned}</>}
      {scan?.jobs_created != null && <> · Đã tạo {scan.jobs_created} công việc</>}
    </p>
    <p>Cấu hình STT đang xem · <strong>{data.stt_profile ?? 'Chưa rõ'}</strong></p>
    {!warnings ? <p>Chưa có dữ liệu về worker theo cấu hình STT.</p> : warnings.length > 0 &&
      <div className="text-amber-600" role="status">
        <strong>Tác vụ đến hạn trên toàn cụm</strong>
        <ul>{warnings.map(row => <li key={JSON.stringify([row.stage, row.stt_profile])}>
          {stageLabel(row.stage)} · {row.stt_profile ?? 'Tác vụ cũ chưa gán cấu hình'} · {row.eligible_count} tác vụ, chờ lâu nhất {row.oldest_due_age_sec} giây · <AdmissionReport row={row} />
        </li>)}</ul>
      </div>}
  </section>;
}

const field = "min-w-0 max-w-full rounded border border-border bg-surface px-2 py-1.5 text-sm";
const label = (n: number) => n < 0 ? "Kế thừa" : String(n);

export function SchedulerPanel() {
  const [data, setData] = useState<SchedulerStatus>();
  const [profile, setProfile] = useState("funasr_local");
  const [node, setNode] = useState("*");
  const [selected, setStage] = useState("mixed");
  const [refresh, setRefresh] = useState(0);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
    if (saving) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const result = await getSchedulerStatus(profile, node);
        if (!cancelled) { setData(result); setFailed(false); }
      } catch { if (!cancelled) setFailed(true); }
      if (!cancelled) timer = setTimeout(poll, 5000);
    };
    void poll();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [node, profile, refresh, saving]);
  if (!data) return <p role="status">{failed ? "Không kết nối được bộ lập lịch. Đang thử lại." : "Đang tải hàng đợi…"}</p>;
  const nodes = new Set([data.pool_node_id || "", node, ...data.nodes.map(n => n.node_id), ...data.workers.map(w => w.node_id), ...(data.scale ?? []).map(s => s.node_id)].filter(n => n && n !== "*"));
  const roles = pools(data);
  const pool = roles.find(p => p.role === selected) ?? roles[0];
  const stage = pool?.role;
  const host = data.pool_node_id;
  const scale = pool && resolveScale(data, pool, node);
  const workers = data.workers.filter(w => node === "*" || node === w.node_id);
  return <div className="min-w-0 break-words space-y-3 border-t border-border pt-3 text-sm">
    <div className="flex flex-wrap items-center gap-3">
      {failed ? <h3>Hàng đợi · Chưa rõ</h3> : <h3 className="mr-auto font-semibold">Hàng đợi &middot; {data.active_jobs} / {data.max_active_jobs} video đang xử lý</h3>}
      <select disabled={saving} aria-label="Cấu hình nhận dạng" value={profile} className={field} onChange={e => { setProfile(e.target.value); setFailed(true); }}>
        <option value="funasr_local">FunASR local</option><option value="mock">Mock</option>
      </select>
      <select disabled={saving} aria-label="Máy xử lý" value={node} className={field} onChange={e => { setNode(e.target.value); setFailed(true); setMessage(""); }}>
        <option value="*">Mọi máy</option>{[...nodes].map(n => <option key={n}>{n}</option>)}
      </select>
    </div>
    {failed && <p role="alert" className="text-amber-600">Chưa có dữ liệu mới từ bộ lập lịch. Tạm khóa thay đổi và hẹn thử lại. Đang cập nhật. <Button type="button" size="sm" onClick={() => setRefresh(n => n + 1)}>Tải lại</Button></p>}
    {!failed && data.low_disk && <p role="status" className="text-amber-600">Thiếu dung lượng. Tạm dừng tải xuống và khởi tạo.</p>}
    {!failed && (data.tts_throttled || data.overlay_full) && <p role="status" className="text-amber-600">Đang hạn chế công đoạn trước do tồn đọng ở {[data.tts_throttled && "TTS", data.overlay_full && "overlay"].filter(Boolean).join(" và ")}.</p>}
    {!failed && <SchedulerSignals data={data} />}
    <Maintenance data={data} node={node} stale={failed} />
    {!failed && <>
    <h3 className="font-semibold">Số worker yêu cầu theo vai trò</h3>
    {!pool ? <p>Máy chủ chưa cung cấp cấu hình nhóm worker. Chỉ xem trạng thái.</p> : !scale ? <p>Chọn máy {host} để điều chỉnh worker.</p> : <>
    <p>{data.pool_profile} · {scale.target} · Ban đầu {pool.initial} · Giới hạn {pool.min}–{pool.max}{typeof data.autoscale === "boolean" && (data.autoscale ? " · Bật tự điều chỉnh" : " · Tắt tự điều chỉnh")}</p>
    <form className="flex flex-wrap items-center gap-2" onSubmit={async e => {
      e.preventDefault();
      const value = Number(new FormData(e.currentTarget).get("desired"));
      if (failed || saving || !Number.isInteger(value) || (value !== -1 && (value < pool.min || value > pool.max))) return;
      setSaving(true); setMessage("");
      try {
        const receipt = await setSchedulerScale(scale.target, stage, value);
        if (!Number.isSafeInteger(receipt?.revision)) throw new Error();
        setMessage("Đã lưu " + stage + " cho " + scale.target + " (" + label(value) + ").");

      } catch { setMessage("Không lưu được yêu cầu."); }
      finally { setFailed(true); setSaving(false); }
    }}>
      <select disabled={saving} aria-label="Vai trò worker" value={stage} className={field} onChange={e => { setStage(e.target.value); setMessage(""); }}>{roles.map(r => <option key={r.role} value={r.role}>{r.stages.join(" + ")}</option>)}</select>
      <select disabled={saving} aria-label="Số worker yêu cầu" name="desired" key={[node, scale.target, stage, scale.selected, scale.fallback].join("/")} className={field} defaultValue={scale.selected}>
        <option value={-1}>Kế thừa ({scale.fallback})</option>
        {Array.from({length:pool.max-pool.min+1}, (_, i) => <option key={i} value={pool.min+i}>{label(pool.min+i)}</option>)}
      </select>
      <Button type="submit" size="sm" disabled={failed || saving}>Lưu yêu cầu</Button>
      <span className="text-xs text-content-muted">{scale.source} · Yêu cầu {scale.desired}</span>
    </form>
    </>}
    </>}
    <p role="status" className="text-xs">{message}</p>
    {failed ? <h3>Tài nguyên · Chưa rõ</h3> : <h3 className="font-semibold">Tài nguyên &middot; {workers.filter(w => w.online).length} worker trực tuyến</h3>}
    <div className="space-y-1 text-xs tabular-nums">
      {!failed && <>
      <p>Ổ lưu trữ &middot; {data.free_disk_mb == null ? "chưa rõ" : data.free_disk_mb + " MB trống"} &middot; dự phòng {data.min_disk_headroom_mb} MB</p>
      {data.nodes.filter(n => node === "*" || node === n.node_id).map(n => <p key={n.node_id}>{n.node_id} &middot; {n.online ? "trực tuyến" : "ngoại tuyến"} &middot; {n.total_cpu_millis / 1000} CPUs &middot; {n.total_ram_mb} MB RAM &middot; {n.disk_reported ? n.free_disk_mb + " MB trống / dự phòng " + n.min_disk_headroom_mb + " MB" : "chưa rõ ổ đĩa"}</p>)}
      {data.slots.filter(s => node === "*" || node === s.node_id).map(s => <p key={[s.node_id,s.gpu_index,s.slot_kind].join("/")}>{s.node_id || "Legacy"} &middot; GPU {s.gpu_index} {s.device_id} &middot; {s.slot_kind} {s.busy}/{s.total} đang dùng &middot; {s.quarantined} cách ly</p>)}
      </>}
      <WorkerList key={node} workers={workers} stale={failed} />
    </div>
  </div>;
}

export function WorkerList({ workers, stale }: { workers: SchedulerStatus['workers']; stale: boolean }) {
  const [query, setQuery] = useState('');
  const [issues, setIssues] = useState(false);
  const rows = workers.map(w => ({ w, ...workerStatus(w, stale) }))
    .sort((a, b) => a.w.worker_id.localeCompare(b.w.worker_id, 'vi', { numeric: true }));
  const visible = rows.filter(r => (stale || !issues || r.action) &&
    [r.w.worker_id, r.w.node_id, r.status, r.action, ...r.configured].join(' ').toLowerCase().includes(query.trim().toLowerCase()));
  return <details>
    {stale ? <summary>Tín hiệu worker · Dữ liệu lần trước</summary> : <summary className="cursor-pointer py-2 font-semibold">Tín hiệu worker ({rows.length}) · {rows.filter(r => r.action).length} cần xem</summary>}
    <div className="flex flex-wrap items-center gap-3 py-2">
      <input type="search" className={field} aria-label="Tìm worker" placeholder="ID, máy, công đoạn…" value={query} onChange={e => setQuery(e.target.value)} />
      {!stale && <label><input type="checkbox" checked={issues} onChange={e => setIssues(e.target.checked)} /> Chỉ hiện mục cần xem</label>}
      {!stale && <span>{visible.length}/{rows.length}</span>}
    </div>
    <ul className="max-h-96 overflow-y-auto divide-y divide-border">
      {visible.map(({ w, heartbeat, role, status, configured, admitted, action }) =>
        <li key={JSON.stringify([w.node_id, w.worker_id])} className="grid gap-x-4 py-2 leading-5 [overflow-wrap:anywhere] md:grid-cols-2">
          <div><strong>{w.worker_id}</strong> · Máy {w.node_id} · Vai trò {role || 'chưa rõ'}
            <p>{heartbeat}{!stale && <> · {age(w.last_seen_ms)} · Đang giữ {w.leased} tác vụ</>}</p>
          </div>
          <div><strong className={action ? 'text-amber-600' : ''}>{status}</strong> · Cấu hình {configured.join(', ') || '—'}
            <p>Được nhận · {admitted ? admitted.join(', ') || 'Không có' : 'Chưa rõ'}</p>
            {action && <p>{action}</p>}
          </div>
        </li>)}
    </ul>
    {!stale && !visible.length && <p>Không có worker phù hợp.</p>}
  </details>;
}
