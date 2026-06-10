import { useState, useEffect, useCallback } from "react";
import { motion } from "framer-motion";
import { Card, Button, Badge, SkeletonTable, EmptyState } from "../../components/ui";
import {
  Search,
  RefreshCw,
  Trash2,
} from "../../lib/icons";
import { getJobs, deleteJob, cancelJob, toVietnamTime } from "../../lib/api";
import type { Job } from "../../lib/types";

/* ── Helpers ── */
const STATUS_OPTIONS = [
  { label: "All", value: "" },
  { label: "Pending", value: "pending" },
  { label: "Running", value: "running" },
  { label: "Completed", value: "completed" },
  { label: "Failed", value: "failed" },
  { label: "Cancelled", value: "cancelled" },
];

function countByStatus(jobs: Job[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const j of jobs) {
    const s = j.status || "unknown";
    counts[s] = (counts[s] || 0) + 1;
  }
  return counts;
}

/* ── JobListPage ── */
function JobListPage() {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [activeFilter, setActiveFilter] = useState("");
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(true);
  const pageSize = 20;

  const fetchJobs = useCallback(async (reset = false) => {
    try {
      setError(null);
      if (reset) setLoading(true);
      const currentPage = reset ? 1 : page;
      const result = await getJobs({
        status: activeFilter || undefined,
        page: currentPage,
        page_size: pageSize,
      } as any);
      const data = result as Job[];
      if (reset) {
        setJobs(data);
      } else {
        setJobs((prev) => [...prev, ...data]);
      }
      if (data.length < pageSize) setHasMore(false);
      else setHasMore(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load jobs");
    } finally {
      setLoading(false);
    }
  }, [activeFilter, page]);

  useEffect(() => {
    setPage(1);
    setHasMore(true);
    fetchJobs(true);
  }, [activeFilter]);

  const handleSearch = useCallback(() => {
    setPage(1);
    setHasMore(true);
    fetchJobs(true);
  }, [fetchJobs]);

  const handleDelete = useCallback(async (jobId: string) => {
    try {
      await deleteJob(jobId);
      setJobs((prev) => prev.filter((j) => j.job_id !== jobId));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed");
    }
  }, []);

  const handleCancel = useCallback(async (jobId: string) => {
    try {
      await cancelJob(jobId);
      setJobs((prev) =>
        prev.map((j) =>
          j.job_id === jobId ? { ...j, status: "cancelled" } : j,
        ),
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "Cancel failed");
    }
  }, []);

  const loadMore = useCallback(() => {
    setPage((prev) => prev + 1);
  }, []);

  // When page changes (not reset), fetch more
  useEffect(() => {
    if (page > 1) fetchJobs(false);
  }, [page]);

  const counts = countByStatus(jobs);
  const filteredForDisplay = search
    ? jobs.filter(
        (j) =>
          (j.job_id && j.job_id.toLowerCase().includes(search.toLowerCase())) ||
          (j.title && j.title.toLowerCase().includes(search.toLowerCase())) ||
          (j.source_url && j.source_url.toLowerCase().includes(search.toLowerCase())),
      )
    : jobs;

  if (loading && jobs.length === 0) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-40 animate-pulse rounded bg-surface-muted" />
        <div className="flex gap-2">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="h-7 w-20 rounded-full bg-surface-muted animate-pulse" />
          ))}
        </div>
        <SkeletonTable rows={8} cols={5} />
      </motion.div>
    );
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="space-y-5"
    >
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <h1 className="text-lg font-semibold text-content">Jobs</h1>
          <span className="rounded-full bg-surface-muted px-2.5 py-0.5 text-xs text-content-muted">
            {jobs.length}
          </span>
        </div>
        <Button size="sm" variant="ghost" onClick={() => fetchJobs(true)}>
          <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          Refresh
        </Button>
      </div>

      {/* Error */}
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}

      {/* Stats pills */}
      <div className="flex flex-wrap gap-2">
        {STATUS_OPTIONS.filter((s) => s.value !== "").map((s) => (
          <button
            key={s.value}
            onClick={() => setActiveFilter(activeFilter === s.value ? "" : s.value)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium shadow-sm transition-all ${
              activeFilter === s.value
                ? "border-primary bg-primary/10 text-primary"
                : "border-border bg-surface text-content-muted hover:border-primary/30 hover:text-content"
            }`}
          >
            {s.label}
            <span className="opacity-70">({counts[s.value] ?? 0})</span>
          </button>
        ))}
      </div>

      {/* Search */}
      <div className="flex items-center gap-3">
        <div className="relative flex-1">
          <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && handleSearch()}
            placeholder="Search by job ID, title, or URL..."
            className="w-full rounded-xl border border-border bg-surface py-2.5 pl-10 pr-4 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
          />
        </div>
      </div>

      {/* Table or empty */}
      {filteredForDisplay.length === 0 ? (
        <EmptyState
          title="No jobs found"
          description={search ? "Try a different search term." : "No pipeline jobs have been created yet."}
          action={
            <Button variant="primary" size="sm" onClick={() => fetchJobs(true)}>
              <RefreshCw weight="bold" className="h-3.5 w-3.5" />
              Refresh
            </Button>
          }
        />
      ) : (
        <Card className="overflow-hidden p-0">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-border text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                  <th className="px-4 py-3">Video / Title</th>
                  <th className="px-4 py-3">Source URL</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3">Created</th>
                  <th className="px-4 py-3">Actions</th>
                </tr>
              </thead>
              <tbody>
                {filteredForDisplay.map((job) => (
                  <tr
                    key={job.job_id}
                    className="border-b border-border transition-colors hover:bg-primary/5 last:border-0"
                  >
                    <td className="px-4 py-3">
                      <div className="flex flex-col">
                        <span className="font-mono text-[11px] text-sky-600 dark:text-sky-400">
                          {job.job_id?.slice(0, 12)}...
                        </span>
                        <span className="mt-0.5 max-w-[240px] truncate text-xs text-content-muted">
                          {job.title || "Untitled"}
                        </span>
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      {job.source_url ? (
                        <span className="max-w-[200px] truncate text-xs text-content-muted block" title={job.source_url}>
                          {job.source_url.length > 40
                            ? job.source_url.slice(0, 40) + "..."
                            : job.source_url}
                        </span>
                      ) : (
                        <span className="text-xs text-content-subtle">-</span>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <Badge status={job.status} />
                    </td>
                    <td className="px-4 py-3 text-xs text-content-muted">
                      {job.created_at ? toVietnamTime(job.created_at) : "-"}
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-1.5">
                        {["pending", "queued", "running"].includes(job.status) && (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => handleCancel(job.job_id)}
                            title="Cancel"
                          >
                            Cancel
                          </Button>
                        )}
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleDelete(job.job_id)}
                          className="text-rose-500 hover:text-rose-600"
                          title="Delete"
                        >
                          <Trash2 weight="bold" className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}

      {/* Load more */}
      {hasMore && filteredForDisplay.length > 0 && (
        <div className="flex justify-center pt-2">
          <Button variant="secondary" size="md" onClick={loadMore} disabled={loading}>
            {loading ? "Loading..." : "Load More"}
          </Button>
        </div>
      )}
    </motion.div>
  );
}

export { JobListPage };
