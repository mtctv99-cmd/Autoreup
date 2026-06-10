import { useState, useEffect, useCallback } from "react";
import { motion } from "framer-motion";
import { Card, CardTitle, Button, Badge, SkeletonTable, EmptyState } from "../components/ui";
import { PlatformIcon } from "../components/ui/PlatformIcon";
import {
  UploadCloud,
  RefreshCw,
  ExternalLink,
  Trash2,
  Search,
  X,
  CheckSquare,
  Plus,
} from "../lib/icons";
import {
  getUploadQueue,
  getQueueStats,
  retryUpload,
  cancelUpload,
  deleteUpload,
  requeueUpload,
  getUploadProfiles,
  toVietnamTime,
} from "../lib/api";
import type { QueueEntry, UploadProfile } from "../lib/types";

/* ── Types ── */
interface QueueStats {
  pending?: number;
  uploading?: number;
  done?: number;
  failed?: number;
  ready?: number;
  [key: string]: number | undefined;
}

interface EnrichedEntry extends QueueEntry {
  normalizedStatus: string;
}

const TAB_OPTIONS = [
  { label: "All", value: "" },
  { label: "Pending", value: "pending" },
  { label: "Uploading", value: "uploading" },
  { label: "Done", value: "done" },
  { label: "Failed", value: "failed" },
  { label: "Completed", value: "completed" },
];

function normalizeForDisplay(raw: string): string {
  const map: Record<string, string> = {
    queued: "pending",
    uploading: "uploading",
    uploaded: "completed",
    done: "done",
    error: "failed",
    cancelled: "cancelled",
  };
  return map[raw] ?? raw;
}

/* ── UploadQueuePage ── */
function UploadQueuePage() {
  const [entries, setEntries] = useState<EnrichedEntry[]>([]);
  const [stats, setStats] = useState<QueueStats>({});
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [activeTab, setActiveTab] = useState("");

  /* Requeue modal */
  const [requeueJobId, setRequeueJobId] = useState<string | null>(null);
  const [selectedChannels, setSelectedChannels] = useState<string[]>([]);
  const [requeuing, setRequeuing] = useState(false);

  /* ── Fetch ── */
  const fetchAll = useCallback(async () => {
    try {
      setError(null);
      setLoading(true);
      const [queueData, statsData, profilesData] = await Promise.all([
        getUploadQueue(),
        getQueueStats(),
        getUploadProfiles(),
      ]);
      const raw = (queueData as QueueEntry[]) ?? [];
      setEntries(
        raw.map((e) => ({ ...e, normalizedStatus: normalizeForDisplay(e.queue_status ?? "unknown") })),
      );
      setStats((statsData as QueueStats) ?? {});
      setUploadProfiles((profilesData as UploadProfile[]) ?? []);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load upload queue");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  /* ── Actions ── */
  const handleRetry = useCallback(
    async (channelId: string, jobId: string) => {
      try {
        setError(null);
        await retryUpload(channelId, jobId);
        setMessage("Retry initiated");
        fetchAll();
      } catch (e) {
        setError(e instanceof Error ? e.message : "Retry failed");
      }
    },
    [fetchAll],
  );

  const handleCancel = useCallback(
    async (channelId: string, jobId: string) => {
      try {
        setError(null);
        await cancelUpload(channelId, jobId);
        setMessage("Upload cancelled");
        setEntries((prev) =>
          prev.map((e) =>
            e.channel_id === channelId && e.job_id === jobId
              ? { ...e, queue_status: "cancelled", normalizedStatus: "cancelled" }
              : e,
          ),
        );
      } catch (e) {
        setError(e instanceof Error ? e.message : "Cancel failed");
      }
    },
    [],
  );

  const handleDelete = useCallback(
    async (channelId: string, jobId: string) => {
      try {
        setError(null);
        await deleteUpload(channelId, jobId);
        setEntries((prev) =>
          prev.filter((e) => !(e.channel_id === channelId && e.job_id === jobId)),
        );
        setMessage("Upload deleted");
      } catch (e) {
        setError(e instanceof Error ? e.message : "Delete failed");
      }
    },
    [],
  );

  const handleOpen = useCallback(
    (channelId: string, jobId: string) => {
      window.open(`/api/upload-queue/open/${channelId}/${jobId}`, "_blank");
    },
    [],
  );

  /* ── Requeue ── */
  const openRequeue = useCallback((entry: EnrichedEntry) => {
    setRequeueJobId(entry.job_id ?? null);
    setSelectedChannels([]);
  }, []);

  const toggleChannel = useCallback((id: string) => {
    setSelectedChannels((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id],
    );
  }, []);

  const handleRequeue = useCallback(async () => {
    if (!requeueJobId || selectedChannels.length === 0) return;
    setRequeuing(true);
    try {
      await requeueUpload(requeueJobId, selectedChannels);
      setRequeueJobId(null);
      setSelectedChannels([]);
      setMessage("Requeued successfully");
      fetchAll();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Requeue failed");
    } finally {
      setRequeuing(false);
    }
  }, [requeueJobId, selectedChannels, fetchAll]);

  /* ── Filters ── */
  const counts = stats;

  const filtered = entries.filter((e) => {
    if (activeTab && e.normalizedStatus !== activeTab) return false;
    if (search) {
      const q = search.toLowerCase();
      const matches =
        (e.job_id && e.job_id.toLowerCase().includes(q)) ||
        (e.title && e.title.toLowerCase().includes(q)) ||
        (e.channel_name && e.channel_name.toLowerCase().includes(q));
      if (!matches) return false;
    }
    return true;
  });

  /* ── Render ── */
  if (loading && entries.length === 0) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <div className="flex gap-2">
          {Array.from({ length: 5 }).map((_, i) => (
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
          <UploadCloud weight="bold" className="h-5 w-5 text-content-subtle" />
          <h1 className="text-lg font-semibold text-content">Upload Queue</h1>
          <span className="rounded-full bg-surface-muted px-2.5 py-0.5 text-xs text-content-muted">
            {entries.length}
          </span>
        </div>
        <Button size="sm" variant="ghost" onClick={fetchAll}>
          <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          Refresh
        </Button>
      </div>

      {/* Messages */}
      {message && (
        <div className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
          {message}
          <button className="ml-auto" onClick={() => setMessage(null)}>
            <X className="h-4 w-4" />
          </button>
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
          <button className="ml-2 float-right" onClick={() => setError(null)}>
            <X className="h-4 w-4" />
          </button>
        </div>
      )}

      {/* Stats pills */}
      <div className="flex flex-wrap gap-2">
        {TAB_OPTIONS.filter((t) => t.value !== "").map((t) => (
          <button
            key={t.value}
            onClick={() => setActiveTab(activeTab === t.value ? "" : t.value)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium shadow-sm transition-all ${
              activeTab === t.value
                ? "border-primary bg-primary/10 text-primary"
                : "border-border bg-surface text-content-muted hover:border-primary/30 hover:text-content"
            }`}
          >
            {t.label}
            <span className="opacity-70">({counts[t.value] ?? 0})</span>
          </button>
        ))}
      </div>

      {/* Search */}
      <div className="relative flex-1">
        <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
        <input
          type="text"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search by job ID, title, or channel..."
          className="w-full rounded-xl border border-border bg-surface py-2.5 pl-10 pr-4 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
        />
      </div>

      {/* Table or empty */}
      {filtered.length === 0 ? (
        <EmptyState
          icon={UploadCloud}
          title="No uploads found"
          description={
            search
              ? "Try a different search term."
              : activeTab
                ? `No uploads with status "${activeTab}".`
                : "The upload queue is empty."
          }
          action={
            <Button variant="primary" size="sm" onClick={fetchAll}>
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
                  <th className="px-4 py-3">Channel</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3">Timing</th>
                  <th className="px-4 py-3">Actions</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((entry) => (
                  <tr
                    key={`${entry.channel_id}-${entry.job_id}`}
                    className="border-b border-border transition-colors hover:bg-primary/5 last:border-0"
                  >
                    <td className="px-4 py-3">
                      <div className="flex flex-col min-w-0 max-w-[300px]">
                        <span className="truncate text-sm font-medium text-content max-w-full" title={entry.title || "Untitled"}>
                          {entry.title || "Untitled"}
                        </span>
                        <span className="font-mono text-[10px] text-sky-600 dark:text-sky-400 mt-0.5">
                          {entry.job_id ? entry.job_id.slice(0, 12) + "..." : "-"}
                        </span>
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex flex-col gap-0.5 max-w-[180px]">
                        <div className="flex items-center gap-1.5">
                          <PlatformIcon platform={entry.platform ?? ''} size="sm" />
                          <span className="truncate text-xs font-medium text-content">
                            {entry.channel_name && entry.channel_name !== entry.channel_id
                              ? entry.channel_name
                              : entry.channel_id
                                ? `${entry.platform ?? 'unknown'} · ${entry.channel_id.slice(0, 8)}`
                                : "-"}
                          </span>
                        </div>
                        {entry.channel_url && (
                          <a href={entry.channel_url} target="_blank" rel="noreferrer"
                             className="ml-7 text-[10px] text-primary/70 hover:text-primary truncate"
                             title={entry.channel_url}>
                            {entry.channel_url.replace(/^https?:\/\//, '').slice(0, 30)}...
                          </a>
                        )}
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      <Badge status={entry.queue_status ?? "unknown"} />
                    </td>
                    <td className="px-4 py-3 text-xs text-content-muted">
                      {entry.created_at ? toVietnamTime(entry.created_at) : "-"}
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-1.5">
                        {/* Open */}
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleOpen(entry.channel_id!, entry.job_id!)}
                          title="Open"
                        >
                          <ExternalLink weight="bold" className="h-3.5 w-3.5" />
                        </Button>
                        {/* Retry (failed) */}
                        {entry.normalizedStatus === "failed" && (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => handleRetry(entry.channel_id!, entry.job_id!)}
                            title="Retry"
                          >
                            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
                          </Button>
                        )}
                        {/* Cancel (pending / uploading) */}
                        {["pending", "uploading"].includes(entry.normalizedStatus) && (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => handleCancel(entry.channel_id!, entry.job_id!)}
                            className="text-amber-500 hover:text-amber-600"
                            title="Cancel"
                          >
                            <X className="h-3.5 w-3.5" />
                          </Button>
                        )}
                        {/* Requeue (done / completed) */}
                        {["done", "completed"].includes(entry.normalizedStatus) && (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => openRequeue(entry)}
                            title="Requeue"
                          >
                            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
                          </Button>
                        )}
                        {/* Delete */}
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleDelete(entry.channel_id!, entry.job_id!)}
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

      {/* ── Requeue Modal ── */}
      {requeueJobId && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <Card inset className="w-full max-w-lg space-y-4">
            <CardTitle>Requeue to Channels</CardTitle>
            <p className="text-xs text-content-muted">
              Select target channels to requeue job <span className="font-mono text-content">{requeueJobId.slice(0, 12)}...</span>
            </p>

            {uploadProfiles.length === 0 ? (
              <p className="text-sm text-content-muted">No upload profiles configured.</p>
            ) : (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 max-h-64 overflow-y-auto pr-1">
                {uploadProfiles.map((p) => {
                  const hasTarget = Boolean(
                    p.facebook_role || p.fanpage_ready,
                  );
                  const selected = selectedChannels.includes(p.id);
                  return (
                    <button
                      key={p.id}
                      type="button"
                      onClick={() => hasTarget && toggleChannel(p.id)}
                      disabled={!hasTarget}
                      className={`relative flex flex-col gap-1 rounded-xl border p-3 text-left text-sm transition-all ${
                        !hasTarget
                          ? "cursor-not-allowed border-dashed border-border opacity-50"
                          : selected
                            ? "border-primary bg-primary/10 shadow-sm"
                            : "border-border bg-surface hover:border-primary/40 hover:shadow-sm"
                      }`}
                    >
                      {selected && (
                        <span className="absolute right-2 top-2 text-primary">
                          <CheckSquare weight="fill" className="h-3.5 w-3.5" />
                        </span>
                      )}
                      <span className="font-semibold text-content text-xs">
                        {p.name || p.id}
                      </span>
                      {p.facebook_role && (
                        <span className="text-[10px] text-content-muted">
                          {p.facebook_role}
                        </span>
                      )}
                      {!hasTarget && (
                        <span className="text-[10px] text-amber-600 dark:text-amber-400">
                          No target
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            )}

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button
                variant="secondary"
                size="sm"
                onClick={() => {
                  setRequeueJobId(null);
                  setSelectedChannels([]);
                }}
                disabled={requeuing}
              >
                Cancel
              </Button>
              <Button
                variant="primary"
                size="sm"
                onClick={handleRequeue}
                disabled={selectedChannels.length === 0 || requeuing}
              >
                {requeuing ? (
                  <>
                    <RefreshCw weight="bold" className="h-3.5 w-3.5 animate-spin" />
                    Requeuing...
                  </>
                ) : (
                  <>
                    <Plus weight="bold" className="h-3.5 w-3.5" />
                    Requeue ({selectedChannels.length})
                  </>
                )}
              </Button>
            </div>
          </Card>
        </div>
      )}
    </motion.div>
  );
}

export { UploadQueuePage };
