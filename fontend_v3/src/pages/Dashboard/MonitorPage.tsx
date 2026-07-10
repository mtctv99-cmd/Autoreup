import { useState, useEffect, useCallback, memo } from "react";
import { Link, useNavigate } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, Button, Badge, SkeletonPanel, StatusIndicator, EmptyState, PageHeader } from "../../components/ui";
import { fadeRise } from "../../components/ui/motion-tokens";
import {
  Activity,
  Settings2,
  BarChart3,
  ListVideo,
  CheckCircle2,
  TrendingUp,
  Server,
  Plus,
} from "../../lib/icons";
import {
  getWorkers,
  getSystemStatus,
  getJobs,
  getLogs,
  startWorker,
  stopWorker,
  restartWorker,
  toVietnamTime,
} from "../../lib/api";
import type { WorkerInfo, SystemStats, Job, LogEntry } from "../../lib/types";

/* ── Stats pill ── */
function StatsPill({ icon: Icon, label, value, tone }: {
  icon: React.ElementType;
  label: string;
  value: number | string;
  tone: "emerald" | "amber" | "rose" | "blue" | "slate";
}) {
  const toneStyles: Record<string, string> = {
    emerald: "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300",
    amber: "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300",
    rose: "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300",
    blue: "border-blue-200 bg-blue-50 text-blue-700 dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300",
    slate: "border-border bg-surface-muted text-content-muted",
  };
  return (
    <span className={`flex min-h-20 flex-col justify-between rounded-card border px-3 py-3 text-xs font-medium shadow-diffuse ${toneStyles[tone]}`}>
      <Icon weight="fill" className="h-3 w-3" />
      <span className="text-content-subtle">{label}</span>
      <span className="font-mono text-xl font-semibold text-content">{value}</span>
    </span>
  );
}

/* ── Worker card ── */
const WorkerCard = memo(function WorkerCard({ worker, onStart, onStop, onRestart }: {
  worker: WorkerInfo;
  onStart: (n: string) => void;
  onStop: (n: string) => void;
  onRestart: (n: string) => void;
}) {
  const isRunning = worker.status === "running";
  const tone = isRunning ? "live" : "idle";
  return (
    <motion.div
      variants={fadeRise}
      className="bento-tile rounded-card border border-border bg-surface p-5 shadow-sm transition-shadow duration-300 hover:shadow-md"
    >
      <div className="mb-3 flex items-center justify-between">
        <div className="flex items-center gap-2">
          {isRunning ? (
            <Activity weight="fill" className="h-4 w-4 text-emerald-500" />
          ) : (
            <Settings2 weight="fill" className="h-4 w-4 text-zinc-400" />
          )}
          <span className="text-sm font-semibold text-content">{worker.name}</span>
          <StatusIndicator tone={tone} pulse={isRunning} size={6} />
        </div>
        <Badge status={worker.status} />
      </div>

      <div className="mb-4 grid grid-cols-2 gap-2">
        <div className="rounded-lg bg-surface-muted px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-content-subtle">Running</div>
          <div className="text-sm font-semibold text-content">{worker.running}</div>
        </div>
        <div className="rounded-lg bg-surface-muted px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-content-subtle">Expected</div>
          <div className="text-sm font-semibold text-content">{worker.expected ?? "-"}</div>
        </div>
        <div className="rounded-lg bg-surface-muted px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-content-subtle">Queue</div>
          <div className="text-sm font-semibold text-content">{worker.queue_size ?? 0}</div>
        </div>
        <div className="rounded-lg bg-surface-muted px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-content-subtle">Processed</div>
          <div className="text-sm font-semibold text-content">{worker.processed ?? 0}</div>
        </div>
      </div>

      <div className="flex gap-2">
        <Button size="sm" variant="primary" onClick={() => onStart(worker.name)} disabled={isRunning}>Start</Button>
        <Button size="sm" variant="secondary" onClick={() => onStop(worker.name)} disabled={!isRunning}>Stop</Button>
        <Button size="sm" variant="ghost" onClick={() => onRestart(worker.name)}>Restart</Button>
      </div>
    </motion.div>
  );
});

/* ── Main page ── */
function MonitorPage() {
  const navigate = useNavigate();
  const [workers, setWorkers] = useState<WorkerInfo[]>([]);
  const [systemStats, setSystemStats] = useState<SystemStats | null>(null);
  const [recentJobs, setRecentJobs] = useState<Job[]>([]);
  const [recentLogs, setRecentLogs] = useState<LogEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const [w, s, j, l] = await Promise.all([
        getWorkers(),
        getSystemStatus(),
        getJobs({ page_size: 5 }),
        getLogs({ limit: 5 }),
      ]);
      setWorkers(w as WorkerInfo[]);
      setSystemStats(s as SystemStats);
      setRecentJobs(j as Job[]);
      setRecentLogs(l as LogEntry[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to fetch data");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
    const interval = setInterval(() => {
      getWorkers()
        .then((w) => setWorkers(w as WorkerInfo[]))
        .catch((e) => console.warn("Worker poll failed:", e));
      // Also refresh recent jobs and logs
      getJobs({ page_size: 5 })
        .then((j) => setRecentJobs(j as Job[]))
        .catch(() => {});
      getSystemStatus()
        .then((s) => setSystemStats(s as SystemStats))
        .catch(() => {});
    }, 10_000);
    return () => clearInterval(interval);
  }, [fetchData]);

  const handleWorkerAction = useCallback(async (name: string, action: "start" | "stop" | "restart") => {
    try {
      if (action === "start") await startWorker(name);
      else if (action === "stop") await stopWorker(name);
      else await restartWorker(name);
      setWorkers((await getWorkers()) as WorkerInfo[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : `Failed to ${action} worker`);
    }
  }, []);

  const statsPills = [
    { icon: Server, label: "Workers", value: workers.length, tone: "slate" as const },
    { icon: ListVideo, label: "Jobs", value: systemStats?.total_jobs ?? 0, tone: "blue" as const },
    { icon: BarChart3, label: "Running", value: systemStats?.running_jobs ?? 0, tone: "emerald" as const },
    { icon: CheckCircle2, label: "Completed", value: systemStats?.completed_jobs ?? 0, tone: "emerald" as const },
    { icon: TrendingUp, label: "Failed", value: systemStats?.failed_jobs ?? 0, tone: "rose" as const },
  ];

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="flex gap-3">
          {Array.from({ length: 5 }).map((_, i) => (
            <div key={i} className="h-8 w-28 rounded-full bg-surface-muted animate-pulse" />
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
      className="space-y-6"
    >
      {/* Error banner */}
      {error && (
        <div className="flex items-center justify-between rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <span>{error}</span>
          <Button variant="ghost" size="sm" onClick={fetchData}>Retry</Button>
        </div>
      )}

      <PageHeader
        title="Control room"
        description="Giám sát worker, job queue và lỗi hệ thống trong một màn hình vận hành."
        actions={<Button variant="primary" size="md" onClick={() => navigate("/jobs/add")}>
          <Plus weight="bold" className="h-4 w-4" />
          Add Job
        </Button>}
      />

      <motion.div variants={fadeRise} className="grid grid-cols-2 gap-3 md:grid-cols-5">
        {statsPills.map((p) => (<StatsPill key={p.label} {...p} />))}
      </motion.div>

      {/* Main grid */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <div className="lg:col-span-2">
          <Card inset className="space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold text-content">Pipeline Workers</h2>
              <Button size="sm" variant="ghost" onClick={fetchData}>Refresh</Button>
            </div>
            {workers.length === 0 ? (
              <EmptyState icon={Server} title="No workers configured" description="Start workers in Settings to begin processing." />
            ) : (
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
                {workers.map((worker) => (
                  <WorkerCard key={worker.name} worker={worker}
                    onStart={(n) => handleWorkerAction(n, "start")}
                    onStop={(n) => handleWorkerAction(n, "stop")}
                    onRestart={(n) => handleWorkerAction(n, "restart")} />
                ))}
              </div>
            )}
          </Card>
        </div>

        <Card inset className="space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-content">Recent Activity</h2>
            <Link to="/jobs" className="text-xs font-medium text-primary hover:underline">View all</Link>
          </div>
          {recentJobs.length === 0 ? (
            <p className="text-sm text-content-muted">No recent jobs.</p>
          ) : (
            <div className="space-y-3">
              {recentJobs.map((job) => (
                <Link key={job.job_id} to={`/jobs/${job.job_id}`}
                  className="block rounded-xl border border-border/80 bg-surface-muted/60 p-3 transition-colors hover:border-border-strong hover:bg-primary/5">
                  <div className="font-mono text-[11px] text-sky-600 dark:text-sky-400">{job.job_id?.slice(0, 12)}...</div>
                  <div className="mt-0.5 text-xs text-content-muted truncate max-w-[220px]">{job.title || "Untitled"}</div>
                  <div className="mt-1.5 flex items-center justify-between">
                    <Badge status={job.status} />
                    <span className="text-[10px] text-content-subtle">{toVietnamTime(job.created_at ?? "")}</span>
                  </div>
                </Link>
              ))}
            </div>
          )}
        </Card>
      </div>

      {/* System Events */}
      {recentLogs.length > 0 && (
        <Card inset className="space-y-3">
          <h2 className="text-sm font-semibold text-content">System Events</h2>
          <div className="space-y-2">
            {recentLogs.slice(0, 5).map((log, i) => (
              <div key={i} className="flex items-start gap-3 rounded-lg bg-surface-muted/50 p-2 text-xs">
                <span className="shrink-0 text-content-subtle font-mono">
                  {log.timestamp ? toVietnamTime(log.timestamp).split(",")[1]?.trim()?.slice(0, 5) : "??:??"}
                </span>
                <Badge status={log.level} />
                <span className="line-clamp-1 text-content-muted">{log.message}</span>
              </div>
            ))}
          </div>
        </Card>
      )}
    </motion.div>
  );
}

export { MonitorPage };
