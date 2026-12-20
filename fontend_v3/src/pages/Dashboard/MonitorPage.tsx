import { useState, useEffect, useCallback, useMemo } from "react";
import { Link, useNavigate } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, Button, SkeletonPanel } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  BarChart3,
  ListVideo,
  CheckCircle2,
  TrendingUp,
  Server,
  Clock,
  Film,
  Plus,
  AlertCircle,
  LoaderCircle,
  UploadCloud,
  Cpu,
  Thermometer,
  Lightning,
} from "../../lib/icons";
import {
  getWorkers,
  getJobCounts,
  getQueueStats,
  getUploadQueue,
  getUploadProfiles,
  getHardwareMetrics,
} from "../../lib/api";
import type { JobCounts } from "../../lib/api";
import type { WorkerInfo, QueueEntry, UploadProfile, HardwareMetrics } from "../../lib/types";

/* ── Types ── */
interface QueueStats {
  pending?: number;
  uploading?: number;
  done?: number;
  failed?: number;
  cancelled?: number;
  [key: string]: number | undefined;
}

interface ChannelStatItem {
  id: string;
  name: string;
  platform: string;
  uploading: number;
  done: number;
  pending: number;
  failed: number;
  total: number;
}

/* ── Main page ── */
function MonitorPage() {
  const navigate = useNavigate();
  const [workers, setWorkers] = useState<WorkerInfo[]>([]);
  const [jobCounts, setJobCounts] = useState<JobCounts | null>(null);
  const [queueStats, setQueueStats] = useState<QueueStats>({});
  const [queueEntries, setQueueEntries] = useState<QueueEntry[]>([]);
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [hardware, setHardware] = useState<HardwareMetrics | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const [w, j, qs, qEntries, uProfiles, hw] = await Promise.all([
        getWorkers(),
        getJobCounts().catch(() => null),
        getQueueStats().catch(() => ({})),
        getUploadQueue().catch(() => []),
        getUploadProfiles().catch(() => []),
        getHardwareMetrics().catch(() => null),
      ]);
      setWorkers(w as WorkerInfo[]);
      if (j) setJobCounts(j as JobCounts);
      setQueueStats((qs as QueueStats) ?? {});
      setQueueEntries((qEntries as QueueEntry[]) ?? []);
      setUploadProfiles((uProfiles as UploadProfile[]) ?? []);
      if (hw) setHardware(hw as HardwareMetrics);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to fetch data");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    let timerId: ReturnType<typeof setTimeout> | null = null;

    const poll = async () => {
      try {
        const [w, j, qs, qEntries, hw] = await Promise.all([
          getWorkers().catch((e) => { console.warn("Worker poll failed:", e); return null; }),
          getJobCounts().catch(() => null),
          getQueueStats().catch(() => null),
          getUploadQueue().catch(() => null),
          getHardwareMetrics().catch(() => null),
        ]);
        if (!active) return;
        if (w) setWorkers(w as WorkerInfo[]);
        if (j) setJobCounts(j as JobCounts);
        if (qs) setQueueStats((qs as QueueStats) ?? {});
        if (qEntries) setQueueEntries((qEntries as QueueEntry[]) ?? []);
        if (hw) setHardware(hw as HardwareMetrics);
      } catch {
        // ignore background poll errors
      } finally {
        if (active) {
          timerId = setTimeout(poll, 8_000);
        }
      }
    };

    fetchData().then(() => {
      if (active) timerId = setTimeout(poll, 8_000);
    });

    return () => {
      active = false;
      if (timerId) clearTimeout(timerId);
    };
  }, [fetchData]);

  const totalJobsCount = jobCounts?.total ?? 0;
  const runningCount = jobCounts?.running ?? 0;
  const uploadingCount = jobCounts?.uploading ?? 0;
  const runningJobsCount = runningCount + uploadingCount;
  const completedJobsCount = (jobCounts?.uploaded ?? 0) + (jobCounts?.completed ?? 0) + (jobCounts?.ready_for_upload ?? 0);
  const failedBaseCount = jobCounts?.failed ?? 0;
  const uploadFailedCount = jobCounts?.upload_failed ?? 0;
  const failedJobsCount = failedBaseCount + uploadFailedCount + (jobCounts?.error ?? 0);
  const cancelledJobsCount = jobCounts?.cancelled ?? 0;

  /* Queue summary calculation */
  const queueSummary = useMemo(() => {
    const total = queueStats;
    const pending = total.pending ?? 0;
    const uploading = total.uploading ?? 0;
    const done = total.done ?? 0;
    const failed = total.failed ?? 0;
    const totalAll = pending + uploading + done + failed;
    const pctDone = totalAll > 0 ? Math.round((done / totalAll) * 100) : 0;
    return { totalAll, failed, uploading, done, pending, pctDone };
  }, [queueStats]);

  /* Channel stats aggregation */
  const channelStats = useMemo(() => {
    const map = new Map<string, ChannelStatItem>();

    // Seed from uploadProfiles
    for (const p of uploadProfiles) {
      const id = p.id;
      const name = p.channel_name || p.name || p.page_name || id;
      const platform = p.platform || "facebook";
      map.set(id, { id, name, platform, uploading: 0, done: 0, pending: 0, failed: 0, total: 0 });
    }

    // Aggregate from queueEntries
    for (const e of queueEntries) {
      const chId = e.channel_id || e.channel_name || "unknown";
      if (!map.has(chId)) {
        const name = e.channel_name || e.channel_id || "Unknown Channel";
        const platform = e.platform || "facebook";
        map.set(chId, { id: chId, name, platform, uploading: 0, done: 0, pending: 0, failed: 0, total: 0 });
      }
      const item = map.get(chId)!;
      const status = (e.queue_status || "").toLowerCase();
      if (status === "uploading") {
        item.uploading += 1;
      } else if (status === "uploaded" || status === "done") {
        item.done += 1;
      } else if (status === "queued" || status === "pending") {
        item.pending += 1;
      } else if (status === "error" || status === "failed") {
        item.failed += 1;
      }
      item.total += 1;
    }

    return Array.from(map.values()).sort((a, b) => b.total - a.total);
  }, [uploadProfiles, queueEntries]);

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          {Array.from({ length: 5 }).map((_, i) => (
            <div key={i} className="h-20 rounded-2xl bg-surface-muted animate-pulse border border-border/50" />
          ))}
        </div>
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
          <div className="lg:col-span-2"><SkeletonPanel lines={6} /></div>
          <SkeletonPanel lines={4} />
        </div>
      </div>
    );
  }

  return (
    <motion.div
      initial="hidden"
      animate="visible"
      variants={{ visible: { transition: { staggerChildren: 0.05 } } }}
      className="space-y-4"
    >
      {/* Error banner */}
      {error && (
        <div className="flex items-center justify-between rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <span>{error}</span>
          <Button variant="ghost" size="sm" onClick={fetchData}>Retry</Button>
        </div>
      )}

      {/* ── Group 1: Pipeline & Upload Overview (Unified Bento Cards) ── */}
      <div className="space-y-3">
        {/* ── Hardware & System Health (CPU, RAM, Disk, GPU Watts/Temp) ── */}
        {hardware && (
          <div>
            <div className="mb-2 flex items-center justify-between px-1">
              <div className="flex items-center gap-1.5">
                <Cpu weight="bold" className="h-3.5 w-3.5 text-primary" />
                <span className="text-[11px] font-bold uppercase tracking-wider text-content-muted">Hardware & Resources</span>
              </div>
            </div>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              {/* CPU */}
              <Card className="p-3 flex flex-col justify-between border-border/80 bg-surface/90 shadow-xs relative overflow-hidden">
                <div className="flex items-center justify-between">
                  <span className="text-[10px] font-semibold text-content-muted uppercase tracking-wider">CPU</span>
                  {hardware.cpu.temp != null && (
                    <span className="flex items-center gap-0.5 text-[10px] font-bold text-amber-500">
                      <Thermometer weight="bold" className="h-3 w-3" />
                      {hardware.cpu.temp}°C
                    </span>
                  )}
                </div>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-xl font-bold tracking-tight text-content">{hardware.cpu.percent}%</span>
                  <span className="text-[10px] text-content-muted font-medium">load</span>
                </div>
                <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-surface-muted">
                  <div
                    className={`h-full transition-all duration-500 ${
                      hardware.cpu.percent > 85 ? "bg-rose-500" : hardware.cpu.percent > 60 ? "bg-amber-500" : "bg-primary"
                    }`}
                    style={{ width: `${Math.min(100, hardware.cpu.percent)}%` }}
                  />
                </div>
              </Card>

              {/* RAM */}
              <Card className="p-3 flex flex-col justify-between border-border/80 bg-surface/90 shadow-xs relative overflow-hidden">
                <div className="flex items-center justify-between">
                  <span className="text-[10px] font-semibold text-content-muted uppercase tracking-wider">RAM</span>
                  <span className="text-[10px] font-semibold text-content-muted">
                    {hardware.ram.used_gb}/{hardware.ram.total_gb} GB
                  </span>
                </div>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-xl font-bold tracking-tight text-content">{hardware.ram.percent}%</span>
                  <span className="text-[10px] text-content-muted font-medium">used</span>
                </div>
                <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-surface-muted">
                  <div
                    className={`h-full transition-all duration-500 ${
                      hardware.ram.percent > 85 ? "bg-rose-500" : hardware.ram.percent > 70 ? "bg-amber-500" : "bg-sky-500"
                    }`}
                    style={{ width: `${Math.min(100, hardware.ram.percent)}%` }}
                  />
                </div>
              </Card>

              {/* Disks */}
              {(hardware.disks || (hardware.disk ? [{ mount: "/", label: "Disk", ...hardware.disk }] : [])).map((d) => (
                <Card key={d.mount} className="p-3 flex flex-col justify-between border-border/80 bg-surface/90 shadow-xs relative overflow-hidden">
                  <div className="flex items-center justify-between gap-1">
                    <span className="text-[10px] font-semibold text-content-muted uppercase tracking-wider truncate" title={d.mount}>
                      {d.label}
                    </span>
                    <span className="text-[10px] font-semibold text-content-muted shrink-0">
                      {d.used_gb}/{d.total_gb} GB
                    </span>
                  </div>
                  <div className="mt-2 flex items-baseline gap-2">
                    <span className="text-xl font-bold tracking-tight text-content">{d.percent}%</span>
                    <span className="text-[10px] text-content-muted font-medium">used</span>
                  </div>
                  <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-surface-muted">
                    <div
                      className={`h-full transition-all duration-500 ${
                        d.percent > 90 ? "bg-rose-500" : d.percent > 75 ? "bg-amber-500" : "bg-emerald-500"
                      }`}
                      style={{ width: `${Math.min(100, d.percent)}%` }}
                    />
                  </div>
                </Card>
              ))}

              {/* GPUs */}
              {hardware.gpus.map((gpu) => (
                <Card key={gpu.index} className="p-3 flex flex-col justify-between border-border/80 bg-surface/90 shadow-xs relative overflow-hidden">
                  <div className="flex items-center justify-between gap-1">
                    <span className="text-[10px] font-bold text-emerald-600 dark:text-emerald-400 uppercase tracking-wider truncate" title={gpu.name}>
                      GPU {gpu.index}
                    </span>
                    <div className="flex items-center gap-1.5 text-[10px] font-bold shrink-0">
                      <span className="text-amber-500 flex items-center">
                        <Thermometer weight="bold" className="h-3 w-3" />
                        {gpu.temp}°C
                      </span>
                      <span className="text-sky-500 flex items-center">
                        <Lightning weight="fill" className="h-3 w-3" />
                        {gpu.power_draw_w}W
                      </span>
                    </div>
                  </div>
                  <div className="mt-2 flex items-baseline justify-between">
                    <div className="flex items-baseline gap-1">
                      <span className="text-xl font-bold tracking-tight text-content">{gpu.util_percent}%</span>
                      <span className="text-[10px] text-content-muted font-medium">load</span>
                    </div>
                    <span className="text-[10px] font-semibold text-content-muted">
                      {Math.round(gpu.memory_used_mb / 1024 * 10) / 10}/{Math.round(gpu.memory_total_mb / 1024 * 10) / 10}G
                    </span>
                  </div>
                  <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-surface-muted">
                    <div
                      className={`h-full transition-all duration-500 ${
                        gpu.util_percent > 85 ? "bg-rose-500" : gpu.util_percent > 50 ? "bg-emerald-500" : "bg-primary"
                      }`}
                      style={{ width: `${Math.min(100, gpu.util_percent)}%` }}
                    />
                  </div>
                </Card>
              ))}
            </div>
          </div>
        )}

        {/* Pipeline KPIs */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-content-muted">Pipeline Overview</span>
            <Button
              variant="primary"
              size="sm"
              onClick={() => navigate("/jobs/add")}
              className="gap-1.5 shadow-xs h-7 px-2.5 text-xs"
            >
              <Plus weight="bold" className="h-3.5 w-3.5" />
              Add Job
            </Button>
          </div>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-5">
            {/* Workers */}
            <Card onClick={() => navigate("/settings?tab=workers")} className="p-3 flex flex-col justify-between border-border/80 bg-surface/90 shadow-xs relative overflow-hidden cursor-pointer hover:border-primary/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-content-muted uppercase tracking-wider">Workers</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-surface-muted text-content-muted">
                  <Server weight="bold" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-content">{workers.length}</span>
                <span className="text-[10px] text-content-muted font-medium">instances</span>
              </div>
            </Card>

            {/* Total Jobs */}
            <Card onClick={() => navigate("/jobs")} className="p-3 flex flex-col justify-between border-sky-500/20 bg-sky-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-sky-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-sky-600 dark:text-sky-400 uppercase tracking-wider">Total Jobs</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-sky-500/15 text-sky-600 dark:text-sky-400">
                  <ListVideo weight="bold" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-sky-600 dark:text-sky-400">{totalJobsCount}</span>
                <span className="text-[10px] text-content-muted font-medium">
                  {cancelledJobsCount > 0 ? `${cancelledJobsCount} cancelled` : "registered"}
                </span>
              </div>
            </Card>

            {/* Running */}
            <Card onClick={() => navigate("/jobs?status=running")} className="p-3 flex flex-col justify-between border-emerald-500/20 bg-emerald-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-emerald-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 uppercase tracking-wider">Running</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <BarChart3 weight="bold" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-emerald-600 dark:text-emerald-400">{runningJobsCount}</span>
                <span className="text-[10px] text-content-muted font-medium">
                  {uploadingCount > 0 ? `${runningCount} run · ${uploadingCount} up` : "active"}
                </span>
              </div>
            </Card>

            {/* Completed */}
            <Card onClick={() => navigate("/jobs?status=uploaded")} className="p-3 flex flex-col justify-between border-emerald-500/20 bg-emerald-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-emerald-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 uppercase tracking-wider">Completed</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                  <CheckCircle2 weight="bold" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-emerald-600 dark:text-emerald-400">{completedJobsCount}</span>
                <span className="text-[10px] text-content-muted font-medium">uploaded</span>
              </div>
            </Card>

            {/* Failed */}
            <Card onClick={() => navigate("/jobs?status=failed")} className="p-3 flex flex-col justify-between border-rose-500/20 bg-rose-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-rose-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-rose-600 dark:text-rose-400 uppercase tracking-wider">Failed</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-rose-500/15 text-rose-600 dark:text-rose-400">
                  <TrendingUp weight="bold" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-rose-600 dark:text-rose-400">{failedJobsCount}</span>
                <span className="text-[10px] text-content-muted font-medium">
                  {uploadFailedCount > 0 ? `${failedBaseCount} fail · ${uploadFailedCount} up` : "attention"}
                </span>
              </div>
            </Card>
          </div>
        </div>

        {/* Upload Queue KPIs */}
        <div>
          <div className="mb-2 flex items-center justify-between px-1">
            <span className="text-[11px] font-bold uppercase tracking-wider text-content-muted">Upload Queue Overview</span>
            <Link to="/queue" className="text-xs font-medium text-primary hover:underline">Queue Manager →</Link>
          </div>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            {/* Total Tracked */}
            <Card onClick={() => navigate("/queue?tab=all")} className="p-3 flex flex-col justify-between border-border/80 bg-surface/90 shadow-xs relative overflow-hidden cursor-pointer hover:border-primary/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-content-muted uppercase tracking-wider">Total Tracked</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-primary/10 text-primary">
                  <Film weight="bold" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-content">{queueSummary.totalAll}</span>
                <span className="text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">{queueSummary.pctDone}% Done</span>
              </div>
              <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-surface-muted">
                <div className="h-full bg-primary transition-all duration-500" style={{ width: `${queueSummary.pctDone}%` }} />
              </div>
            </Card>

            {/* Pending */}
            <Card onClick={() => navigate("/queue?tab=pending")} className="p-3 flex flex-col justify-between border-amber-500/20 bg-amber-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-amber-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-amber-600 dark:text-amber-400 uppercase tracking-wider">Pending</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-amber-500/15 text-amber-600 dark:text-amber-400">
                  <Clock weight="fill" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-amber-600 dark:text-amber-400">{queueSummary.pending}</span>
                <span className="text-[10px] text-content-muted font-medium">videos queued</span>
              </div>
              <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-amber-500/20">
                <div className="h-full bg-amber-500 transition-all duration-500" style={{ width: `${queueSummary.totalAll > 0 ? (queueSummary.pending / queueSummary.totalAll) * 100 : 0}%` }} />
              </div>
            </Card>

            {/* Uploading */}
            <Card onClick={() => navigate("/queue?tab=uploading")} className="p-3 flex flex-col justify-between border-sky-500/20 bg-sky-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-sky-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-sky-600 dark:text-sky-400 uppercase tracking-wider">Uploading</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-sky-500/15 text-sky-600 dark:text-sky-400">
                  <LoaderCircle weight="bold" className="h-3.5 w-3.5 animate-spin" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-sky-600 dark:text-sky-400">{queueSummary.uploading}</span>
                <span className="text-[10px] text-content-muted font-medium">active stream</span>
              </div>
              <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-sky-500/20">
                <div className="h-full bg-sky-400 animate-pulse transition-all duration-500" style={{ width: `${queueSummary.totalAll > 0 ? (queueSummary.uploading / queueSummary.totalAll) * 100 : 0}%` }} />
              </div>
            </Card>

            {/* Failed */}
            <Card onClick={() => navigate("/queue?tab=failed")} className="p-3 flex flex-col justify-between border-rose-500/20 bg-rose-500/5 shadow-xs relative overflow-hidden cursor-pointer hover:border-rose-500/50 transition-all">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-semibold text-rose-600 dark:text-rose-400 uppercase tracking-wider">Failed</span>
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-rose-500/15 text-rose-600 dark:text-rose-400">
                  <AlertCircle weight="fill" className="h-3.5 w-3.5" />
                </div>
              </div>
              <div className="mt-2 flex items-baseline gap-2">
                <span className="text-xl font-bold tracking-tight text-rose-600 dark:text-rose-400">{queueSummary.failed}</span>
                <span className="text-[10px] text-content-muted font-medium">needs attention</span>
              </div>
              <div className="mt-2 h-1 w-full overflow-hidden rounded-full bg-rose-500/20">
                <div className="h-full bg-rose-500 transition-all duration-500" style={{ width: `${queueSummary.totalAll > 0 ? (queueSummary.failed / queueSummary.totalAll) * 100 : 0}%` }} />
              </div>
            </Card>
          </div>
        </div>

        {/* ── Channels List / Card Group ── */}
        {channelStats.length > 0 && (
          <div>
            <div className="mb-1.5 flex items-center justify-between px-1">
              <div className="flex items-center gap-1.5">
                <UploadCloud weight="bold" className="h-3.5 w-3.5 text-primary" />
                <span className="text-[11px] font-bold uppercase tracking-wider text-content-muted">
                  Channels ({channelStats.length})
                </span>
              </div>
              <Link to="/browser-identities" className="text-[11px] font-medium text-primary hover:underline">
                Manage Channels →
              </Link>
            </div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
              {channelStats.map((ch) => {
                const hasActivity = ch.total > 0;
                return (
                  <div
                    key={ch.id}
                    className={`flex flex-col justify-between rounded-xl border p-2 shadow-xs transition-all ${
                      hasActivity
                        ? "border-border/90 bg-surface/90 hover:border-primary/50 hover:shadow-diffuse"
                        : "border-border/40 bg-surface/40 opacity-60 hover:opacity-100"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-1.5">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <PlatformIcon platform={ch.platform} size="sm" className="h-4 w-4 text-[8px]" />
                        <span className="text-[11px] font-semibold text-content truncate" title={ch.name}>
                          {ch.name}
                        </span>
                      </div>
                      <span className="font-mono text-[9px] font-bold text-content-muted shrink-0">
                        {ch.total} v
                      </span>
                    </div>

                    <div className="mt-1.5 flex items-center justify-between text-[10px] font-mono leading-none">
                      <span
                        className={ch.uploading > 0 ? "font-bold text-sky-600 dark:text-sky-400" : "text-content-subtle"}
                        title="Uploading"
                      >
                        {ch.uploading} <span className="text-[8px] font-sans opacity-70">up</span>
                      </span>
                      <span
                        className={ch.done > 0 ? "font-bold text-emerald-600 dark:text-emerald-400" : "text-content-subtle"}
                        title="Done"
                      >
                        {ch.done} <span className="text-[8px] font-sans opacity-70">ok</span>
                      </span>
                      <span
                        className={ch.pending > 0 ? "font-bold text-amber-600 dark:text-amber-400" : "text-content-subtle"}
                        title="Pending"
                      >
                        {ch.pending} <span className="text-[8px] font-sans opacity-70">wait</span>
                      </span>
                      {ch.failed > 0 && (
                        <span
                          className="font-bold text-rose-600 dark:text-rose-400"
                          title="Failed"
                        >
                          {ch.failed} <span className="text-[8px] font-sans opacity-70">err</span>
                        </span>
                      )}
                    </div>

                    {hasActivity && (
                      <div className="mt-1.5 h-0.5 w-full overflow-hidden rounded-full bg-surface-muted">
                        <div
                          className="h-full bg-emerald-500 transition-all duration-500"
                          style={{ width: `${Math.round((ch.done / ch.total) * 100)}%` }}
                        />
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </motion.div>
  );
}

export { MonitorPage };

