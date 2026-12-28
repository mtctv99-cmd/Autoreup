import { useEffect, useState } from "react";
import { getSchedulerStatus, setSchedulerScale, type SchedulerStatus } from "../../lib/api";
import { Button } from "../../components/ui";

const field = "rounded border border-border bg-surface px-2 py-1.5 text-sm";
const roles = ["mixed", "cpu", "gpu", "download", "stt", "translate", "tts", "render", "job_init", "separate_audio", "audio_chunk", "metadata", "watermark", "thumbnail", "clean_chunk", "overlay_chunk", "final_concat"];
const label = (n: number) => n < 0 ? "Auto" : String(n);

export function SchedulerPanel() {
  const [data, setData] = useState<SchedulerStatus>();
  const [profile, setProfile] = useState("funasr_local");
  const [node, setNode] = useState("*");
  const [stage, setStage] = useState("mixed");
  const [refresh, setRefresh] = useState(0);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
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
  }, [node, profile, refresh]);
  if (!data) return <p role="status">{failed ? "Scheduler unavailable. Retrying automatically." : "Loading queues..."}</p>;
  const nodes = new Set([...data.nodes.map(n => n.node_id), ...data.workers.map(w => w.node_id), ...data.scale.map(s => s.node_id)].filter(n => n && n !== "*"));
  const desired = data.scale.find(s => s.node_id === node && s.stage === stage)?.desired
    ?? data.scale.find(s => s.node_id === "*" && s.stage === stage)?.desired;
  const workers = data.workers.filter(w => node === "*" || node === w.node_id);
  return <div className="space-y-3 border-t border-border pt-3 text-sm">
    <div className="flex flex-wrap items-center gap-3">
      <h3 className="mr-auto font-semibold">Stage queues &middot; {data.active_jobs} / {data.max_active_jobs} active videos</h3>
      <select aria-label="Speech profile" value={profile} className={field} onChange={e => { setProfile(e.target.value); setData(undefined); }}>
        <option value="funasr_local">FunASR local</option><option value="mock">Mock</option>
      </select>
      <select aria-label="Worker node" value={node} className={field} onChange={e => { setNode(e.target.value); setData(undefined); setMessage(""); }}>
        <option value="*">All nodes</option>{[...nodes].map(n => <option key={n}>{n}</option>)}
      </select>
    </div>
    {failed && <p role="alert" className="text-amber-600">Last refresh failed. Values may be stale.</p>}
    {data.low_disk && <p role="status" className="text-amber-600">Low disk space. New downloads and initialization are paused while other stages drain.</p>}
    {(data.tts_throttled || data.overlay_full) && <p role="status" className="text-amber-600">Upstream work limited by {[data.tts_throttled && "TTS", data.overlay_full && "overlay"].filter(Boolean).join(" and ")} backlog.</p>}
    <div className="grid grid-cols-2 gap-2 md:grid-cols-3 xl:grid-cols-4">
      {data.queues.filter(q => q.stage !== "publish").map(q => <div key={q.stage} className="rounded bg-surface-muted px-3 py-2 text-xs tabular-nums">
        <div className="flex flex-wrap justify-between gap-1 font-medium"><span>{q.stage}</span><span>{q.runnable} ready</span></div>
        <div className="text-content-muted">{q.pending} pending &middot; {q.leased} {q.stage === "upload" ? "submitting" : "leased"}</div>
      </div>)}
    </div>
    <p className="text-xs text-content-muted">Ready counts use the selected speech profile and disk limits. Pending and leased counts span all profiles. During maintenance, uncertain uploads can still be checked.</p>
    <h3 className="font-semibold">Worker targets</h3>
    <form className="flex flex-wrap items-center gap-2" onSubmit={async e => {
      e.preventDefault();
      const value = Number(new FormData(e.currentTarget).get("desired"));
      setSaving(true);
      try {
        await setSchedulerScale(node, stage, value);
        setMessage("Saved " + stage + " target for " + (node === "*" ? "all nodes" : node) + " (" + label(value) + ").");
        setRefresh(n => n + 1);
      } catch (error) { setMessage(error instanceof Error ? error.message : "Failed to save worker target."); }
      finally { setSaving(false); }
    }}>
      <select aria-label="Worker role" value={stage} className={field} onChange={e => { setStage(e.target.value); setMessage(""); }}>{roles.map(r => <option key={r}>{r}</option>)}</select>
      <select aria-label="Desired worker count" name="desired" key={[node, stage, desired].join("/")} className={field} defaultValue={desired ?? -1}>
        {Array.from({length:66}, (_, i) => <option key={i} value={i-1}>{label(i-1)}</option>)}
      </select>
      <Button type="submit" size="sm" disabled={failed || saving}>Save target</Button>
      <span className="text-xs text-content-muted">{desired == null ? "Using manager defaults" : "Current target " + label(desired)}</span>
    </form>
    <p className="text-xs text-content-muted">Applies to matching managed roles on the selected node. Node overrides take precedence. The manager clamps targets to its configured minimum and maximum. Automatic growth also requires free resources. Zero drains a role only if its minimum is zero.</p>
    <p role="status" className="text-xs">{message}</p>
    <h3 className="font-semibold">Resources &middot; {workers.filter(w => w.online).length} online workers</h3>
    <div className="space-y-1 text-xs tabular-nums">
      <p>Artifact volume &middot; {data.free_disk_mb == null ? "unknown" : data.free_disk_mb + " MB free"} &middot; reserve {data.min_disk_headroom_mb} MB</p>
      {data.nodes.filter(n => node === "*" || node === n.node_id).map(n => <p key={n.node_id}>{n.node_id} &middot; {n.online ? "online" : "offline"} &middot; {n.total_cpu_millis / 1000} CPUs &middot; {n.total_ram_mb} MB RAM &middot; {n.disk_reported ? n.free_disk_mb + " MB free / reserve " + n.min_disk_headroom_mb + " MB" : "disk unknown"}</p>)}
      {data.slots.filter(s => node === "*" || node === s.node_id).map(s => <p key={[s.node_id,s.gpu_index,s.slot_kind].join("/")}>{s.node_id || "Legacy"} &middot; GPU {s.gpu_index} {s.device_id} &middot; {s.slot_kind} {s.busy}/{s.total} busy &middot; {s.quarantined} quarantined</p>)}
      <details><summary className="cursor-pointer py-1">Worker heartbeats ({workers.length})</summary>
        {workers.map(w => <p key={w.worker_id} className="break-all py-1">{w.worker_id} &middot; {w.node_id} &middot; {w.online ? "online" : "offline"} &middot; {new Date(w.last_seen_ms).toLocaleString()} &middot; {w.leased} leased &middot; {w.stages.join(", ")}</p>)}
      </details>
    </div>
  </div>;
}
