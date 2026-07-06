import { useState, useEffect, useCallback, useRef } from "react";
import { motion } from "framer-motion";
import { Card, CardTitle, Button, SkeletonPanel } from "../components/ui";
import {
  BarChart3,
  TrendingUp,
  CheckCircle2,
  XCircle,
  Activity,
  RefreshCw,
  Info,
  AlertCircle,
} from "../lib/icons";
import { getMetrics } from "../lib/api";
import type { SystemStats } from "../lib/types";

/* ── Metric Card ── */
function MetricCard({
  icon: Icon,
  label,
  value,
  colorClasses,
}: {
  icon: React.ElementType;
  label: string;
  value: string | number;
  colorClasses: {
    bg: string;
    icon: string;
    text: string;
  };
}) {
  return (
    <Card inset className="flex items-center gap-4">
      <div className={`flex h-12 w-12 shrink-0 items-center justify-center rounded-2xl ${colorClasses.bg}`}>
        <Icon weight="bold" className={`h-6 w-6 ${colorClasses.icon}`} />
      </div>
      <div className="min-w-0">
        <p className="text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
          {label}
        </p>
        <p className={`mt-0.5 text-2xl font-bold tracking-tight ${colorClasses.text}`}>
          {value}
        </p>
      </div>
    </Card>
  );
}

/* ── Info tooltip row ── */
function InfoRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-center justify-between py-2 text-sm">
      <span className="text-content-muted">{label}</span>
      <span className="font-medium text-content">{value}</span>
    </div>
  );
}

/* ── AnalyticsPage ── */
function AnalyticsPage() {
  const [stats, setStats] = useState<SystemStats | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const intervalRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const fetchMetrics = useCallback(async () => {
    try {
      setError(null);
      setLoading(true);
      const data = await getMetrics();
      setStats(data as SystemStats);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load metrics");
    } finally {
      setLoading(false);
    }
  }, []);

  /* Fetch + auto-refresh: single effect to avoid double fetch on mount */
  useEffect(() => {
    fetchMetrics();
    intervalRef.current = setInterval(fetchMetrics, 10_000);
    return () => {
      if (intervalRef.current) clearInterval(intervalRef.current);
    };
  }, [fetchMetrics]);

  if (loading && !stats) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {Array.from({ length: 4 }).map((_, i) => (
            <SkeletonPanel key={i} lines={2} />
          ))}
        </div>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          {Array.from({ length: 2 }).map((_, i) => (
            <SkeletonPanel key={i} lines={3} />
          ))}
        </div>
        <SkeletonPanel lines={5} />
      </motion.div>
    );
  }

  const total = stats?.total_jobs ?? 0;
  const completed = stats?.completed_jobs ?? 0;
  const running = stats?.running_jobs ?? 0;
  const failed = stats?.failed_jobs ?? 0;
  const jobSuccessRate = total > 0 ? Math.round((completed / total) * 100) : 0;
  const uploadSuccessRate = total > 0 ? Math.round(((total - failed) / total) * 100) : 0;

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="space-y-5"
    >
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <BarChart3 weight="bold" className="h-5 w-5 text-content-subtle" />
          <h1 className="text-lg font-semibold text-content">Analytics</h1>
        </div>
        <div className="flex items-center gap-2">
          {intervalRef.current && (
            <span className="text-[10px] text-content-subtle">Auto-refresh every 10s</span>
          )}
          <Button variant="ghost" size="sm" onClick={fetchMetrics}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </div>
      </div>

      {/* Error */}
      {error && stats && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <AlertCircle weight="bold" className="h-4 w-4 shrink-0" />
          {error}
        </div>
      )}

      {/* 4 metric cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <MetricCard
          icon={BarChart3}
          label="Total Jobs"
          value={total}
          colorClasses={{
            bg: "bg-sky-100 dark:bg-sky-950/40",
            icon: "text-sky-600 dark:text-sky-400",
            text: "text-sky-700 dark:text-sky-300",
          }}
        />
        <MetricCard
          icon={CheckCircle2}
          label="Completed"
          value={completed}
          colorClasses={{
            bg: "bg-emerald-100 dark:bg-emerald-950/40",
            icon: "text-emerald-600 dark:text-emerald-400",
            text: "text-emerald-700 dark:text-emerald-300",
          }}
        />
        <MetricCard
          icon={Activity}
          label="Running"
          value={running}
          colorClasses={{
            bg: "bg-amber-100 dark:bg-amber-950/40",
            icon: "text-amber-600 dark:text-amber-400",
            text: "text-amber-700 dark:text-amber-300",
          }}
        />
        <MetricCard
          icon={XCircle}
          label="Failed"
          value={failed}
          colorClasses={{
            bg: "bg-rose-100 dark:bg-rose-950/40",
            icon: "text-rose-600 dark:text-rose-400",
            text: "text-rose-700 dark:text-rose-300",
          }}
        />
      </div>

      {/* Success rate cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        {/* Job Success Rate */}
        <Card inset className="space-y-3">
          <div className="flex items-center gap-2">
            <TrendingUp weight="bold" className="h-5 w-5 text-emerald-500" />
            <CardTitle>Job Success Rate</CardTitle>
          </div>
          {total === 0 ? (
            <p className="text-sm text-content-muted">No data yet</p>
          ) : (
            <>
              <div className="text-4xl font-bold tracking-tight text-emerald-600 dark:text-emerald-400">
                {jobSuccessRate}%
              </div>
              <p className="text-xs text-content-muted">
                {completed} succeeded / {total} total
              </p>
              {/* Mini bar */}
              <div className="h-2 w-full overflow-hidden rounded-full bg-surface-muted">
                <div
                  className="h-full rounded-full bg-emerald-500 transition-all duration-500"
                  style={{ width: `${jobSuccessRate}%` }}
                />
              </div>
            </>
          )}
        </Card>

        {/* Upload Success Rate */}
        <Card inset className="space-y-3">
          <div className="flex items-center gap-2">
            <CheckCircle2 weight="bold" className="h-5 w-5 text-blue-500" />
            <CardTitle>Upload Success Rate</CardTitle>
          </div>
          {total === 0 ? (
            <p className="text-sm text-content-muted">No data yet</p>
          ) : (
            <>
              <div className="text-4xl font-bold tracking-tight text-blue-600 dark:text-blue-400">
                {uploadSuccessRate}%
              </div>
              <p className="text-xs text-content-muted">
                {total - failed} non-failed / {total} total
              </p>
              {/* Mini bar */}
              <div className="h-2 w-full overflow-hidden rounded-full bg-surface-muted">
                <div
                  className="h-full rounded-full bg-blue-500 transition-all duration-500"
                  style={{ width: `${uploadSuccessRate}%` }}
                />
              </div>
            </>
          )}
        </Card>
      </div>

      {/* Info card */}
      <Card inset className="space-y-3">
        <div className="flex items-center gap-2">
          <Info weight="bold" className="h-4 w-4 text-content-subtle" />
          <CardTitle>About These Metrics</CardTitle>
        </div>
        <div className="divide-y divide-border">
          <InfoRow label="Total Jobs" value="All pipeline jobs ever created" />
          <InfoRow label="Completed" value="Jobs that completed all stages successfully" />
          <InfoRow label="Running" value="Jobs currently being processed by workers" />
          <InfoRow label="Failed" value="Jobs that reached a terminal error state" />
          <InfoRow label="Auto-refresh" value="Metrics update every 10 seconds" />
        </div>
      </Card>
    </motion.div>
  );
}

export { AnalyticsPage };
