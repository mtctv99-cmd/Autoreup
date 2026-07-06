import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { motion, AnimatePresence } from "framer-motion";
import {
  Card, CardTitle, Button, Badge, SkeletonTable, EmptyState,
} from "../components/ui";
import { PlatformIcon } from "../components/ui/PlatformIcon";
import {
  UploadCloud, RefreshCw, ExternalLink, Trash2,
  Search, X, CheckSquare, Plus, Filter, CaretDown, CaretUp,
  Folder, Clock, Film, CheckCircle2, AlertCircle,
  LoaderCircle,
} from "../lib/icons";
import {
  getUploadQueue, getQueueStats, getUploadProfiles,
  retryUpload, uploadNow, cancelUpload, deleteUpload, requeueUpload,
  toVietnamTime,
} from "../lib/api";
import type { QueueEntry, UploadProfile } from "../lib/types";
import { safeHref } from "../lib/url-safety";

/* ── Types ── */
interface QueueStats {
  pending?: number; uploading?: number; done?: number;
  failed?: number; cancelled?: number; [key: string]: number | undefined;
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
  { label: "Cancelled", value: "cancelled" },
];

/* Map display tab values → backend queue_status values */
const TAB_TO_BACKEND: Record<string, string> = {
  pending: "queued",
  uploading: "uploading",
  done: "uploaded",
  failed: "error",
  cancelled: "cancelled",
};

const PLATFORM_OPTIONS = [
  { label: "All", value: "" },
  { label: "TikTok", value: "tiktok" },
  { label: "Facebook", value: "facebook" },
  { label: "YouTube", value: "youtube" },
  { label: "Bilibili", value: "bilibili" },
];

const STATUS_META: Record<string, { icon: typeof CheckCircle2; color: string; label: string }> = {
  pending:    { icon: Clock,      color: "text-amber-500",    label: "Pending" },
  uploading:  { icon: LoaderCircle, color: "text-sky-500",    label: "Uploading" },
  done:       { icon: CheckCircle2, color: "text-emerald-500", label: "Done" },
  failed:     { icon: AlertCircle, color: "text-rose-500",    label: "Failed" },
  cancelled:  { icon: X,             color: "text-content-muted", label: "Cancelled" },
};

function normalizeForDisplay(raw: string): string {
  const map: Record<string, string> = {
    queued: "pending", uploading: "uploading", uploaded: "done",
    done: "done", error: "failed", cancelled: "cancelled",
  };
  return map[raw] ?? raw;
}

function formatTime(iso: string | undefined): string {
  return iso ? toVietnamTime(iso) : "-";
}

function truncate(s: string, n: number): string {
  return s.length > n ? s.slice(0, n) + "…" : s;
}

/* ── UploadQueuePage ── */
function UploadQueuePage() {
  const [entries, setEntries] = useState<EnrichedEntry[]>([]);
  const [stats, setStats] = useState<QueueStats>({});
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  /* Filters */
  const [search, setSearch] = useState("");
  const [activeTab, setActiveTab] = useState("");
  const [platformFilter, setPlatformFilter] = useState("");
  const [channelFilter, setChannelFilter] = useState<string | null>(null);
  const [seriesFilter, setSeriesFilter] = useState<string | null>(null);
  const [showFilters, setShowFilters] = useState(false);
  const [groupBySeries, setGroupBySeries] = useState(true);
  const [seriesOpen, setSeriesOpen] = useState<Record<string, boolean>>({});
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);

  /* Bulk select */
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [bulkMode, setBulkMode] = useState(false);

  /* Detail expand */
  const [expandedRow, setExpandedRow] = useState<string | null>(null);

  /* Requeue modal */
  const [requeueJobId, setRequeueJobId] = useState<string | null>(null);
  const [selectedChannels, setSelectedChannels] = useState<string[]>([]);
  const [requeuing, setRequeuing] = useState(false);

  /* Context menu */
  const [contextMenu, setContextMenu] = useState<{ x: number; y: number; entry: EnrichedEntry } | null>(null);
  const contextRef = useRef<HTMLDivElement>(null);

  /* Confirm delete */
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false);
  const [confirmRowDelete, setConfirmRowDelete] = useState<string | null>(null);

  /* ── Fetch ── */
  const fetchAll = useCallback(async () => {
    try {
      setError(null);
      setLoading(true);
      const [queueData, statsData, profilesData] = await Promise.all([
        getUploadQueue({ status: activeTab ? TAB_TO_BACKEND[activeTab] || activeTab : undefined, platform: platformFilter || undefined }),
        getQueueStats(),
        getUploadProfiles(),
      ]);
      const raw = (queueData as QueueEntry[]) ?? [];
      setEntries(
        raw.map((e) => ({ ...e, normalizedStatus: normalizeForDisplay(e.queue_status ?? "unknown") })),
      );
      setStats((statsData as QueueStats) ?? {});
      setUploadProfiles((profilesData as UploadProfile[]) ?? []);
      setSelected(new Set());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load upload queue");
    } finally {
      setLoading(false);
    }
  }, [activeTab, platformFilter]);

  useEffect(() => { fetchAll(); }, [fetchAll]);

  /* ── Local filter & derived data (BEFORE callbacks that reference them) ── */
  const filteredEntries = useMemo(() => {
    let f = entries;
    if (search) {
      const q = search.toLowerCase();
      f = f.filter((e) =>
        (e.title && e.title.toLowerCase().includes(q))
        || (e.job_id && e.job_id.toLowerCase().includes(q))
        || (e.source_url && e.source_url.toLowerCase().includes(q))
        || (e.channel_name && e.channel_name.toLowerCase().includes(q))
        || (e.series_key && e.series_key.toLowerCase().includes(q))
        || (e.tags && e.tags.some((t) => t.toLowerCase().includes(q)))
      );
    }
    if (channelFilter) {
      f = f.filter((e) => (e.channel_name || e.channel_id) === channelFilter);
    }
    if (seriesFilter && !groupBySeries) {
      f = f.filter((e) => e.series_key === seriesFilter);
    }
    return f;
  }, [entries, search, channelFilter, seriesFilter, groupBySeries]);

  /* Preserve selected across filter changes */
  useEffect(() => {
    const ids = new Set(filteredEntries.map((e) => e.job_id ?? "").filter(Boolean));
    setSelected((prev) => new Set([...prev].filter((id) => ids.has(id))));
  }, [filteredEntries]);

  const channelOptions = useMemo(() => {
    const seen = new Set<string>();
    return entries.filter((e) => {
      const ch = e.channel_name || e.channel_id;
      if (!ch || seen.has(ch)) return false;
      seen.add(ch);
      return true;
    }).map((e) => ({ label: e.channel_name || e.channel_id || "?", value: e.channel_name || e.channel_id || "" }));
  }, [entries]);

  const summary = useMemo(() => {
    const total = stats;
    const pending = total.pending ?? 0;
    const uploading = total.uploading ?? 0;
    const done = total.done ?? 0;
    const failed = total.failed ?? 0;
    const totalAll = pending + uploading + done + failed;
    return { totalAll, failed, uploading, done, pending };
  }, [stats]);

  const groups = useMemo(() => {
    const g = new Map<string, EnrichedEntry[]>();
    const noSeries: EnrichedEntry[] = [];
    for (const e of filteredEntries) {
      if (e.series_key) {
        if (!g.has(e.series_key)) g.set(e.series_key, []);
        g.get(e.series_key)!.push(e);
      } else {
        noSeries.push(e);
      }
    }
    return {
      noSeries,
      series: Array.from(g.entries()).map(([key, items]) => ({ key, items })).sort((a, b) => b.items.length - a.items.length),
    };
  }, [filteredEntries]);

  /* Pagination */
  const totalPages = useMemo(() => Math.ceil(filteredEntries.length / pageSize), [filteredEntries.length, pageSize]);
  const paginatedEntries = useMemo(() => {
    if (groupBySeries) return filteredEntries; // series grouping handles its own display
    return filteredEntries.slice(page * pageSize, (page + 1) * pageSize);
  }, [filteredEntries, page, pageSize, groupBySeries]);

  /* Reset page when filters change */
  useEffect(() => { setPage(0); }, [search, activeTab, platformFilter, channelFilter, seriesFilter, groupBySeries]);

  /* ── Bulk ops ── */
  const toggleSelect = useCallback((id: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const selectAll = useCallback(() => {
    setSelected(new Set(filteredEntries.map((e) => e.job_id ?? "").filter(Boolean)));
  }, [filteredEntries]);

  const clearSelection = useCallback(() => setSelected(new Set()), []);

  const bulkRetry = useCallback(async () => {
    const targets = entries.filter((e) => selected.has(e.job_id ?? "") && e.normalizedStatus === "failed");
    if (targets.length === 0) { setMessage("No failed uploads selected"); return; }
    const results = await Promise.allSettled(
      targets.map((e) => retryUpload(e.channel_id!, e.job_id!)),
    );
    const ok = results.filter((r) => r.status === "fulfilled").length;
    const errs = results.filter((r) => r.status === "rejected").length;
    if (errs > 0) setError(`${errs} of ${results.length} retries failed`);
    setMessage(`Retried ${ok} upload(s)`); fetchAll();
  }, [entries, selected, fetchAll]);

  const bulkDelete = useCallback(async () => {
    for (const e of entries) {
      if (selected.has(e.job_id ?? "")) {
        try { await deleteUpload(e.channel_id!, e.job_id!); } catch (ex) { console.warn("Bulk delete upload failed:", ex); }
      }
    }
    setConfirmBulkDelete(false);
    setMessage(`Deleted ${selected.size} uploads`); fetchAll();
  }, [entries, selected, fetchAll]);

  /* ── Actions ── */
  const handleRetry = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await retryUpload(channelId, jobId); setMessage("Retry initiated"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Retry failed"); }
  }, [fetchAll]);

  const handleUploadNow = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await uploadNow(channelId, jobId); setMessage("Upload now queued"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Upload now failed"); }
  }, [fetchAll]);

  const handleCancel = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await cancelUpload(channelId, jobId); setMessage("Upload cancelled"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Cancel failed"); }
  }, [fetchAll]);

  const handleDelete = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await deleteUpload(channelId, jobId); setMessage("Upload deleted"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Delete failed"); }
  }, [fetchAll]);

  const handleOpen = useCallback((channelId: string, jobId: string) => {
    window.open(`/api/upload-queue/open/${channelId}/${jobId}`, "_blank");
  }, []);

  /* Requeue */
  const openRequeue = useCallback((entry: EnrichedEntry) => {
    setRequeueJobId(entry.job_id ?? null);
    setSelectedChannels([]);
  }, []);

  const toggleChannel = useCallback((id: string) => {
    setSelectedChannels((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id]);
  }, []);

  const handleRequeue = useCallback(async () => {
    if (!requeueJobId || selectedChannels.length === 0) return;
    setRequeuing(true);
    try {
      await requeueUpload(requeueJobId, selectedChannels);
      setRequeueJobId(null); setSelectedChannels([]);
      setMessage("Requeued successfully"); fetchAll();
    } catch (e) { setError(e instanceof Error ? e.message : "Requeue failed"); }
    finally { setRequeuing(false); }
  }, [requeueJobId, selectedChannels, fetchAll]);

  /* ── Context menu ── */
  useEffect(() => {
    const handler = () => setContextMenu(null);
    document.addEventListener("click", handler);
    return () => document.removeEventListener("click", handler);
  }, []);

  const showContext = useCallback((e: React.MouseEvent, entry: EnrichedEntry) => {
    e.preventDefault();
    setContextMenu({ x: e.clientX, y: e.clientY, entry });
  }, []);

  const copyToClipboard = useCallback((text: string, label: string) => {
    navigator.clipboard.writeText(text).then(() => setMessage(`${label} copied`));
    setContextMenu(null);
  }, []);


  /* ── Render helpers ── */

  function renderActions(entry: EnrichedEntry) {
    const chId = entry.channel_id!;
    const jId = entry.job_id!;
    const ns = entry.normalizedStatus;
    return (
      <div className="flex items-center gap-1.5">
        <Button variant="ghost" size="sm" onClick={() => handleOpen(chId, jId)} title="Open" aria-label="Open video">
          <ExternalLink weight="bold" className="h-3.5 w-3.5" />
        </Button>
        {ns === "failed" && (
          <Button variant="ghost" size="sm" onClick={() => handleRetry(chId, jId)} title="Retry" aria-label="Retry upload">
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {ns === "pending" && (
          <Button variant="ghost" size="sm" onClick={() => handleUploadNow(chId, jId)}
            className="text-emerald-600 hover:text-emerald-700" title="Upload now" aria-label="Upload now">
            <UploadCloud weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {["pending", "uploading"].includes(ns) && (
          <Button variant="ghost" size="sm" onClick={() => handleCancel(chId, jId)}
            className="text-amber-500 hover:text-amber-600" title="Cancel" aria-label="Cancel upload">
            <X className="h-3.5 w-3.5" />
          </Button>
        )}
        {ns === "done" && (
          <Button variant="ghost" size="sm" onClick={() => openRequeue(entry)} title="Requeue" aria-label="Requeue upload">
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {confirmRowDelete === jId ? (
          <>
            <Button variant="ghost" size="sm" onClick={() => setConfirmRowDelete(null)}
              className="text-content-muted" title="Cancel" aria-label="Cancel delete">
              <X className="h-3.5 w-3.5" />
            </Button>
            <Button variant="ghost" size="sm" onClick={() => { setConfirmRowDelete(null); handleDelete(chId, jId); }}
              className="text-rose-500 hover:text-rose-600" title="Confirm delete" aria-label="Confirm delete">
              <Trash2 weight="bold" className="h-3.5 w-3.5" />
            </Button>
          </>
        ) : (
          <Button variant="ghost" size="sm" onClick={() => setConfirmRowDelete(jId)}
            className="text-rose-500 hover:text-rose-600" title="Delete" aria-label="Delete upload">
            <Trash2 weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
      </div>
    );
  }

  function StatusIcon({ status }: { status: string }) {
    const meta = STATUS_META[status] ?? STATUS_META.pending;
    const Icon = meta.icon;
    const spin = status === "uploading" || status === "pending";
    return <Icon weight={status === "uploading" ? "bold" : "fill"}
      className={`h-3.5 w-3.5 shrink-0 ${meta.color} ${spin ? "animate-spin" : ""}`} />;
  }

  function statBarItem(label: string, value: number, color: string) {
    return (
      <div key={label} className="flex items-center gap-2">
        <div className={`h-2.5 w-2.5 shrink-0 rounded-full ${color}`} />
        <span className="text-xs font-medium text-content">{value}</span>
        <span className="text-[10px] text-content-muted">{label}</span>
      </div>
    );
  }

  function renderDetailRow(entry: EnrichedEntry) {
    return (
      <tr key={`detail-${entry.channel_id}-${entry.job_id}`}
        className="border-b border-border/50 last:border-0 bg-surface-muted/30">
        <td colSpan={6} className="px-4 py-3">
          <div className="grid grid-cols-2 gap-x-6 gap-y-2 text-[11px] sm:grid-cols-3 lg:grid-cols-4">
            {entry.job_id && (
              <div>
                <span className="text-content-muted">Job ID</span>
                <span className="ml-2 font-mono text-content">{entry.job_id}</span>
              </div>
            )}
            {entry.source_url && (
              <div className="col-span-2">
                <span className="text-content-muted">Source</span>
                <a href={safeHref(entry.source_url)} target="_blank" rel="noreferrer"
                  className="ml-2 text-primary/70 hover:text-primary truncate">{entry.source_url}</a>
              </div>
            )}
            {entry.description && (
              <div className="col-span-full">
                <span className="text-content-muted">Description</span>
                <span className="ml-2 text-content">{truncate(entry.description, 120)}</span>
              </div>
            )}
            {entry.tags && entry.tags.length > 0 && (
              <div className="col-span-full flex items-center gap-1.5 flex-wrap">
                <span className="text-content-muted">Tags</span>
                {entry.tags.map((t) => (
                  <span key={t} className="rounded-md bg-surface-muted px-1.5 py-0.5 text-[10px] text-content-muted">{t}</span>
                ))}
              </div>
            )}
            {entry.hashtags && entry.hashtags.length > 0 && (
              <div className="col-span-full flex items-center gap-1.5 flex-wrap">
                <span className="text-content-muted">Hashtags</span>
                {entry.hashtags.map((h) => (
                  <span key={h} className="text-[10px] text-sky-600 dark:text-sky-400">#{h}</span>
                ))}
              </div>
            )}
            {entry.upload_result && (
              <div className="col-span-full">
                <span className="text-content-muted">Upload Result</span>
                <pre className="mt-1 max-h-20 overflow-auto rounded-md bg-surface-muted p-2 font-mono text-[10px] text-content">
                  {JSON.stringify(entry.upload_result, null, 2)}
                </pre>
              </div>
            )}
            {entry.video_path && (
              <div>
                <span className="text-content-muted">Video Path</span>
                <span className="ml-2 text-content truncate block max-w-[200px]">{entry.video_path}</span>
              </div>
            )}
          </div>
        </td>
      </tr>
    );
  }

  function renderRow(entry: EnrichedEntry, showSeriesCol: boolean) {
    const rowId = `${entry.channel_id}-${entry.job_id}`;
    const isSelected = selected.has(entry.job_id ?? "");
    const isExpanded = expandedRow === rowId;
    // StatusIcon component handles icon rendering per-status
    // No need to destructure STATUS_META here

    return (
      <tbody key={rowId}>
        <tr className={`border-b border-border transition-all duration-150 last:border-0 group ${
          isSelected ? "bg-primary/5" : "hover:bg-primary/3"
        }`}
          onContextMenu={(e) => showContext(e, entry)}>
          {/* Bulk checkbox */}
          {bulkMode && (
            <td className="w-8 px-2 py-3">
              <input type="checkbox" checked={isSelected}
                onChange={() => toggleSelect(entry.job_id ?? "")}
                className="h-4 w-4 rounded border-border text-primary focus:ring-primary/20" />
            </td>
          )}
          {/* Thumbnail + Title */}
          <td className="px-4 py-3 cursor-pointer" onClick={() => setExpandedRow(isExpanded ? null : rowId)}>
            <div className="flex items-center gap-3">
              <div className="relative h-[54px] w-24 shrink-0 overflow-hidden rounded-lg bg-surface-muted shadow-xs">
                {entry.thumbnail_path ? (
                  <img src={`/api/upload-queue/thumb/${entry.channel_id}/${entry.job_id}`}
                    alt="" className="h-full w-full object-cover"
                    onError={(e) => { (e.target as HTMLImageElement).style.display = "none"; }}
                  />
                ) : (
                  <div className="flex h-full w-full items-center justify-center">
                    <Film weight="bold" className="h-5 w-5 text-content-muted/40" />
                  </div>
                )}
                {entry.episode_number != null && (
                  <span className="absolute bottom-0 left-0 right-0 bg-black/60 px-1 py-[1px] text-center text-[9px] font-semibold text-white/90">
                    EP{entry.episode_number}
                  </span>
                )}
              </div>
              <div className="flex flex-col min-w-0 max-w-[300px]">
                <span className="truncate text-sm font-medium text-content" title={entry.title || "Untitled"}>
                  {entry.title || "Untitled"}
                </span>
                <div className="flex items-center gap-2 mt-1">
                  <span className="font-mono text-[9px] text-sky-600 dark:text-sky-400">
                    {entry.job_id ? entry.job_id.slice(0, 10) + "…" : "-"}
                  </span>
                  {entry.series_key && (
                    <span className="text-[9px] text-content-muted">· {entry.series_key.slice(0, 14)}</span>
                  )}
                </div>
              </div>
            </div>
          </td>
          {/* Channel */}
          <td className="px-4 py-3">
            <div className="flex items-center gap-1.5 max-w-[140px]">
              <PlatformIcon platform={entry.platform ?? ""} size="sm" />
              <span className="truncate text-xs font-medium text-content">
                {entry.channel_name && entry.channel_name !== entry.channel_id
                  ? entry.channel_name
                  : entry.channel_id ?? "-"}
              </span>
            </div>
            {entry.scheduled_time && (
              <span className="mt-1 flex items-center gap-1 text-[9px] text-amber-600 dark:text-amber-400">
                ⏱ {formatTime(entry.scheduled_time)}
              </span>
            )}
          </td>
          {/* Status */}
          <td className="px-4 py-3">
            <div className="flex items-center gap-1.5">
              <StatusIcon status={entry.normalizedStatus} />
              <Badge status={entry.queue_status ?? "unknown"} />
            </div>
            {entry.normalizedStatus === "uploading" && (
              <div className="mt-1.5 h-1 w-20 overflow-hidden rounded-full bg-surface-muted">
                <div className="h-full w-2/3 rounded-full bg-sky-400 animate-pulse" />
              </div>
            )}
          </td>
          {/* Timings */}
          <td className="px-4 py-3 text-[11px] text-content-muted">
            <span className="block">📅 {formatTime(entry.created_at).slice(0, 16)}</span>
            {entry.uploaded_at && (
              <span className="block text-emerald-600 dark:text-emerald-400">✓ {formatTime(entry.uploaded_at).slice(0, 16)}</span>
            )}
          </td>
          {/* Series col */}
          {showSeriesCol && (
            <td className="px-4 py-3">
              {entry.series_key ? (
                <button onClick={(e) => { e.stopPropagation(); setSeriesFilter(seriesFilter === entry.series_key ? null : entry.series_key!); }}
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium transition-all
                    ${seriesFilter === entry.series_key
                      ? "bg-primary/15 text-primary"
                      : "bg-surface-muted text-content-muted hover:text-content"}`}>
                  {entry.series_key.slice(0, 16)}
                </button>
              ) : <span className="text-[10px] text-content-muted">—</span>}
            </td>
          )}
          {/* Actions */}
          <td className="px-4 py-3">{renderActions(entry)}</td>
        </tr>
        {isExpanded && renderDetailRow(entry)}
      </tbody>
    );
  }

  function renderTable(items: EnrichedEntry[], showSeriesCol: boolean) {
    return (
      <Card className="overflow-hidden p-0" inset={false}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-border bg-surface-muted/40 text-[10px] font-semibold uppercase tracking-wider text-content-muted">
                {bulkMode && <th className="w-8 px-2 py-3" />}
                <th className="px-4 py-3">Video</th>
                <th className="px-4 py-3">Channel</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Timing</th>
                {showSeriesCol && <th className="px-4 py-3">Series</th>}
                <th className="px-4 py-3">Actions</th>
              </tr>
            </thead>
            {items.map((e) => renderRow(e, showSeriesCol))}
          </table>
        </div>
      </Card>
    );
  }

  function renderSkeleton() {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <div className="flex gap-2">
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} className="h-7 w-20 rounded-full bg-surface-muted animate-pulse" />
          ))}
        </div>
        <SkeletonTable rows={8} cols={6} />
      </motion.div>
    );
  }

  /* ── Main Render ── */
  if (loading && entries.length === 0) return renderSkeleton();

  return (
    <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className="space-y-5">

      {/* ── Header ── */}
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div className="flex items-center gap-3">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-primary/10">
            <UploadCloud weight="bold" className="h-4 w-4 text-primary" />
          </div>
          <h1 className="text-lg font-semibold text-content">Upload Queue</h1>
          <span className="rounded-full bg-surface-muted px-2.5 py-0.5 text-xs text-content-muted">
            {summary.totalAll}
          </span>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          <Button size="sm" variant={bulkMode ? "primary" : "ghost"} onClick={() => { setBulkMode(!bulkMode); setSelected(new Set()); }}>
            <CheckSquare weight="bold" className="h-3.5 w-3.5" />
            {bulkMode ? `Selected ${selected.size}` : "Select"}
          </Button>
          {bulkMode && selected.size > 0 && (
            <>
              <Button size="sm" variant="ghost" onClick={selectAll}>All</Button>
              <Button size="sm" variant="ghost" onClick={clearSelection}>Clear</Button>
              <Button size="sm" variant="ghost" onClick={bulkRetry} className="text-amber-600">Retry</Button>
              {confirmBulkDelete ? (
                <>
                  <Button size="sm" variant="ghost" onClick={() => setConfirmBulkDelete(false)}>Cancel</Button>
                  <Button size="sm" variant="ghost" onClick={bulkDelete} className="text-rose-600">
                    Confirm Delete {selected.size} items
                  </Button>
                </>
              ) : (
                <Button size="sm" variant="ghost" onClick={() => setConfirmBulkDelete(true)} className="text-rose-600">Delete</Button>
              )}
            </>
          )}
          <Button size="sm" variant="ghost" onClick={() => setShowFilters(!showFilters)}>
            <Filter weight="bold" className="h-3.5 w-3.5" />
            Filters
          </Button>
          <Button size="sm" variant="ghost" onClick={fetchAll}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </div>
      </div>

      {/* ── Summary bar ── */}
      <Card inset className="p-3" role="status" aria-live="polite">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
          {statBarItem("Pending", summary.pending, "bg-amber-400")}
          {statBarItem("Uploading", summary.uploading, "bg-sky-400")}
          {statBarItem("Done", summary.done, "bg-emerald-400")}
          {statBarItem("Failed", summary.failed, "bg-rose-400")}
          {/* Progress bar */}
          <div className="ml-auto flex items-center gap-2 w-full sm:w-auto max-w-[260px]">
            {summary.totalAll > 0 && (
              <>
                <div className="text-[10px] text-content-muted whitespace-nowrap">
                  <span className="font-medium text-emerald-600 dark:text-emerald-400">{summary.done}</span>
                  /{summary.totalAll} uploaded
                </div>
                <div className="h-2 flex-1 overflow-hidden rounded-full bg-surface-muted" role="progressbar" aria-valuenow={summary.done} aria-valuemin={0} aria-valuemax={summary.totalAll}>
                  <div className="flex h-full">
                    <div className="h-full bg-amber-400 transition-all" style={{ width: `${(summary.pending / summary.totalAll) * 100}%` }} />
                    <div className="h-full bg-sky-400 transition-all" style={{ width: `${(summary.uploading / summary.totalAll) * 100}%` }} />
                    <div className="h-full bg-emerald-400 transition-all" style={{ width: `${(summary.done / summary.totalAll) * 100}%` }} />
                    <div className="h-full bg-rose-400 transition-all" style={{ width: `${(summary.failed / summary.totalAll) * 100}%` }} />
                  </div>
                </div>
                <span className="text-[10px] text-content-muted whitespace-nowrap">
                  {Math.round(((summary.done + summary.failed) / summary.totalAll) * 100)}%
                </span>
              </>
            )}
          </div>
        </div>
      </Card>

      {/* ── Messages ── */}
      <AnimatePresence>
        {message && (
          <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
            exit={{ opacity: 0, height: 0 }}
            className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300"
            role="status" aria-live="polite">
            <CheckCircle2 weight="fill" className="h-4 w-4 shrink-0" />
            {message}
            <button className="ml-auto" onClick={() => setMessage(null)} aria-label="Dismiss message"><X className="h-4 w-4" /></button>
          </motion.div>
        )}
        {error && (
          <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
            exit={{ opacity: 0, height: 0 }}
            className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300"
            role="alert">
            {error}
            <button className="ml-2 float-right" onClick={() => setError(null)} aria-label="Dismiss error"><X className="h-4 w-4" /></button>
          </motion.div>
        )}
      </AnimatePresence>

      {/* ── Status Tabs ── */}
      <div className="flex flex-wrap gap-2">
        {TAB_OPTIONS.map((t) => (
          <button key={t.value}
            onClick={() => setActiveTab(activeTab === t.value ? "" : t.value)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium shadow-xs transition-all ${
              activeTab === t.value
                ? "border-primary bg-primary/10 text-primary shadow-sm"
                : "border-border bg-surface text-content-muted hover:border-primary/30 hover:text-content"
            }`}>
            {t.label}
            <span className="opacity-70">({stats[t.value] ?? 0})</span>
          </button>
        ))}
      </div>

      {/* ── Filters Panel ── */}
      <AnimatePresence>
        {showFilters && (
          <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
            exit={{ opacity: 0, height: 0 }} className="overflow-hidden">
            <Card inset className="p-4 space-y-3">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <div>
                  <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-muted">Platform</label>
                  <select value={platformFilter} onChange={(e) => setPlatformFilter(e.target.value)}
                    className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                    {PLATFORM_OPTIONS.map((o) => (<option key={o.value} value={o.value}>{o.label}</option>))}
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-muted">Channel</label>
                  <select value={channelFilter ?? ""} onChange={(e) => setChannelFilter(e.target.value || null)}
                    className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                    <option value="">All</option>
                    {channelOptions.map((o) => (<option key={o.value} value={o.value}>{truncate(o.label, 28)}</option>))}
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-muted">Series Key</label>
                  <input value={seriesFilter ?? ""} onChange={(e) => setSeriesFilter(e.target.value || null)}
                    placeholder="series_key…" className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                </div>
                <div className="flex items-end">
                  <label className="flex items-center gap-2 cursor-pointer">
                    <input type="checkbox" checked={groupBySeries} onChange={(e) => setGroupBySeries(e.target.checked)}
                      className="h-4 w-4 rounded border-border text-primary focus:ring-primary/20" />
                    <span className="text-xs text-content">Group by series</span>
                  </label>
                </div>
              </div>
            </Card>
          </motion.div>
        )}
      </AnimatePresence>

      {/* ── Search ── */}
      <div className="relative">
        <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
        <input type="text" value={search} onChange={(e) => setSearch(e.target.value)}
          placeholder="Search title, job ID, source URL, channel, tags…"
          className="w-full rounded-xl border border-border bg-surface py-2.5 pl-10 pr-4 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
      </div>

      {/* ── Data ── */}
      {filteredEntries.length === 0 ? (
        <EmptyState icon={UploadCloud} title="No uploads found"
          description={search ? "Try a different search term." : "The upload queue is empty."}
          action={<Button variant="primary" size="sm" onClick={fetchAll}><RefreshCw weight="bold" className="h-3.5 w-3.5" /> Refresh</Button>} />
      ) : groupBySeries ? (
        <div className="space-y-4">
          {groups.noSeries.length > 0 && renderTable(groups.noSeries, false)}
          {groups.series.map((g) => (
            <GroupSection key={g.key} label={g.key} count={g.items.length}
              defaultOpen={seriesOpen[g.key] !== false}
              onToggle={(open) => setSeriesOpen((p) => ({ ...p, [g.key]: open }))}>
              {renderTable(g.items, true)}
              {g.items.length === 0 && (
                <div className="p-6 text-center text-sm text-content-muted">Empty group</div>
              )}
            </GroupSection>
          ))}
        </div>
      ) : (
        renderTable(paginatedEntries, true)
      )}

      {/* ── Pagination ── */}
      {!groupBySeries && totalPages > 1 && (
        <div className="flex items-center justify-between gap-4">
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-content-muted">Rows per page:</span>
            <select value={pageSize} onChange={(e) => { setPageSize(Number(e.target.value)); setPage(0); }}
              className="rounded-lg border border-border bg-surface px-2 py-1 text-[10px] text-content focus:border-primary focus:outline-none">
              {[10, 25, 50, 100].map((n) => (<option key={n} value={n}>{n}</option>))}
            </select>
          </div>
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-content-muted">
              {page * pageSize + 1}–{Math.min((page + 1) * pageSize, filteredEntries.length)} of {filteredEntries.length}
            </span>
            <div className="flex items-center gap-1">
              <Button variant="ghost" size="sm" disabled={page <= 0} onClick={() => setPage(page - 1)}>Prev</Button>
              {Array.from({ length: Math.min(totalPages, 10) }, (_, i) => {
                const startPage = Math.max(0, Math.min(page - 4, totalPages - 10));
                const p = startPage + i;
                if (p >= totalPages) return null;
                return (
                  <Button key={p} variant={p === page ? "primary" : "ghost"} size="sm"
                    className="min-w-[28px] !px-1" onClick={() => setPage(p)}>
                    {p + 1}
                  </Button>
                );
              })}
              <Button variant="ghost" size="sm" disabled={page >= totalPages - 1} onClick={() => setPage(page + 1)}>Next</Button>
            </div>
          </div>
        </div>
      )}

      {/* ── Requeue Modal ── */}
      {requeueJobId && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <Card inset className="w-full max-w-lg space-y-4">
            <CardTitle>Requeue to Channels</CardTitle>
            <p className="text-xs text-content-muted">
              Select target channels for <span className="font-mono text-content">{requeueJobId.slice(0, 12)}…</span>
            </p>
            {uploadProfiles.length === 0 ? (
              <p className="text-sm text-content-muted">No upload profiles configured.</p>
            ) : (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 max-h-64 overflow-y-auto pr-1">
                {uploadProfiles.map((p) => {
                  const isFb = (p.platform || "").toLowerCase() === "facebook";
                  const hasTarget = !isFb || Boolean(p.facebook_role || p.fanpage_ready);
                  const sel = selectedChannels.includes(p.id);
                  return (
                    <button key={p.id} type="button"
                      onClick={() => hasTarget && toggleChannel(p.id)} disabled={!hasTarget}
                      className={`relative flex flex-col gap-1 rounded-xl border p-3 text-left text-sm transition-all ${
                        !hasTarget
                          ? "cursor-not-allowed border-dashed border-border opacity-50"
                          : sel
                            ? "border-primary bg-primary/10 shadow-sm"
                            : "border-border bg-surface hover:border-primary/40 hover:shadow-sm"
                      }`}>
                      {sel && <span className="absolute right-2 top-2 text-primary"><CheckSquare weight="fill" className="h-3.5 w-3.5" /></span>}
                      <span className="font-semibold text-content text-xs">{p.name || p.id}</span>
                      {p.facebook_role && <span className="text-[10px] text-content-muted">{p.facebook_role}</span>}
                      {!hasTarget && <span className="text-[10px] text-amber-600 dark:text-amber-400">No target</span>}
                    </button>
                  );
                })}
              </div>
            )}
            <div className="flex items-center justify-end gap-2 pt-2">
              <Button variant="secondary" size="sm" onClick={() => { setRequeueJobId(null); setSelectedChannels([]); }} disabled={requeuing}>
                Cancel
              </Button>
              <Button variant="primary" size="sm" onClick={handleRequeue}
                disabled={selectedChannels.length === 0 || requeuing}>
                {requeuing ? (
                  <><RefreshCw weight="bold" className="h-3.5 w-3.5 animate-spin" /> Requeuing…</>
                ) : (
                  <><Plus weight="bold" className="h-3.5 w-3.5" /> Requeue ({selectedChannels.length})</>
                )}
              </Button>
            </div>
          </Card>
        </div>
      )}

      {/* ── Context Menu ── */}
      <AnimatePresence>
        {contextMenu && (
          <motion.div ref={contextRef} initial={{ opacity: 0, scale: 0.95 }} animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.95 }}
            style={{ position: "fixed", left: contextMenu.x, top: contextMenu.y, zIndex: 100 }}
            className="min-w-[160px] rounded-xl border border-border bg-surface py-1 shadow-lg">
            <button onClick={() => copyToClipboard(contextMenu.entry.job_id ?? "", "Job ID")}
              className="w-full px-3 py-2 text-left text-xs text-content hover:bg-surface-muted transition-colors">Copy Job ID</button>
            <button onClick={() => copyToClipboard(contextMenu.entry.channel_id ?? "", "Channel ID")}
              className="w-full px-3 py-2 text-left text-xs text-content hover:bg-surface-muted transition-colors">Copy Channel ID</button>
            <button onClick={() => copyToClipboard(contextMenu.entry.source_url ?? "", "Source URL")}
              className="w-full px-3 py-2 text-left text-xs text-content hover:bg-surface-muted transition-colors">Copy Source URL</button>
            <div className="my-1 border-t border-border" />
            <button onClick={() => { handleOpen(contextMenu.entry.channel_id!, contextMenu.entry.job_id!); setContextMenu(null); }}
              className="w-full px-3 py-2 text-left text-xs text-content hover:bg-surface-muted transition-colors">Open Video</button>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}

/* ── Collapsible Group ── */
function GroupSection({
  label, count, defaultOpen, onToggle, children,
}: {
  label: string; count: number; defaultOpen: boolean;
  onToggle: (open: boolean) => void; children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Card className="overflow-hidden p-0">
      <button onClick={() => { const n = !open; setOpen(n); onToggle(n); }}
        className="flex w-full items-center gap-3 border-b border-border px-4 py-3 text-left transition-colors hover:bg-surface-muted/40">
        <div className="flex h-6 w-6 items-center justify-center rounded-md bg-primary/10">
          <Folder weight="bold" className="h-3.5 w-3.5 text-primary" />
        </div>
        <span className="text-sm font-semibold text-content truncate">{label}</span>
        <span className="shrink-0 rounded-full bg-surface-muted px-2 py-0.5 text-[10px] font-medium text-content-muted">{count}</span>
        {open ? <CaretUp weight="bold" className="ml-auto h-3.5 w-3.5 text-content-muted" />
          : <CaretDown weight="bold" className="ml-auto h-3.5 w-3.5 text-content-muted" />}
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div initial={{ height: 0 }} animate={{ height: "auto" }} exit={{ height: 0 }}
            className="overflow-hidden">
            {children}
          </motion.div>
        )}
      </AnimatePresence>
    </Card>
  );
}

export { UploadQueuePage };
