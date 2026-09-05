import { useState, useEffect, useCallback, useMemo, useRef, Fragment } from "react";
import { useSearchParams } from "react-router-dom";
import { motion, AnimatePresence } from "framer-motion";
import {
  Card, CardTitle, Button, Badge, SkeletonTable, EmptyState, PageHeader,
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
  { label: "All Items", value: "" },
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
  { label: "All Platforms", value: "" },
  { label: "TikTok", value: "tiktok" },
  { label: "Facebook", value: "facebook" },
  { label: "YouTube", value: "youtube" },
  { label: "Bilibili", value: "bilibili" },
];

const STATUS_META: Record<string, { icon: typeof CheckCircle2; color: string; bg: string; border: string; label: string }> = {
  pending:    { icon: Clock,        color: "text-amber-500",   bg: "bg-amber-500/10", border: "border-amber-500/20", label: "Pending" },
  uploading:  { icon: LoaderCircle, color: "text-sky-500",     bg: "bg-sky-500/10",   border: "border-sky-500/20",   label: "Uploading" },
  done:       { icon: CheckCircle2, color: "text-emerald-500", bg: "bg-emerald-500/10", border: "border-emerald-500/20", label: "Done" },
  failed:     { icon: AlertCircle,  color: "text-rose-500",    bg: "bg-rose-500/10",  border: "border-rose-500/20",  label: "Failed" },
  cancelled:  { icon: X,            color: "text-content-muted", bg: "bg-surface-muted", border: "border-border",     label: "Cancelled" },
};

function getQueueStatusStyle(status: string) {
  const s = (status || "").toLowerCase();
  if (s.includes("fail") || s.includes("err")) {
    return {
      dot: "bg-rose-500 ring-2 ring-rose-500/20",
      row: "border-l-2 border-l-rose-500 bg-rose-500/[0.04] hover:bg-rose-500/[0.08]",
      title: "Failed",
    };
  }
  if (s.includes("done") || s.includes("uploaded") || s.includes("finish") || s.includes("complete") || s.includes("success")) {
    return {
      dot: "bg-emerald-500 ring-2 ring-emerald-500/20",
      row: "border-l-2 border-l-emerald-500 bg-emerald-500/[0.04] hover:bg-emerald-500/[0.08]",
      title: "Done",
    };
  }
  // pending / uploading / queued / cancelled -> white / neutral
  return {
    dot: "bg-slate-300 dark:bg-slate-400 ring-2 ring-slate-400/20",
    row: "border-l-2 border-l-slate-300 dark:border-l-slate-600 hover:bg-surface-muted/30",
    title: s === "uploading" ? "Uploading" : "Pending / Queued",
  };
}

function isRecentOrToday(dateStr?: string): boolean {
  if (!dateStr) return false;
  try {
    const d = new Date(dateStr).getTime();
    const now = Date.now();
    // Video added within last 24 hours
    return now - d < 24 * 60 * 60 * 1000;
  } catch {
    return false;
  }
}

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

  const [searchParams, setSearchParams] = useSearchParams();
  const initialTab = searchParams.get("tab");

  /* Filters */
  const [activeTab, setActiveTab] = useState(
    initialTab !== null ? (initialTab === "all" ? "" : initialTab) : "pending"
  );

  useEffect(() => {
    const tabParam = searchParams.get("tab");
    if (tabParam !== null) {
      setActiveTab(tabParam === "all" ? "" : tabParam);
    }
  }, [searchParams]);
  const [search, setSearch] = useState("");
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
        getUploadQueue({ platform: platformFilter || undefined }),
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
  }, [platformFilter]);

  useEffect(() => { fetchAll(); }, [fetchAll]);

  /* ── Local filter & derived data ── */
  const filteredEntries = useMemo(() => {
    let f = entries;
    if (activeTab) {
      f = f.filter((e) => e.normalizedStatus === activeTab);
    }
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
  }, [entries, activeTab, search, channelFilter, seriesFilter, groupBySeries]);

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
    const pctDone = totalAll > 0 ? Math.round((done / totalAll) * 100) : 0;
    return { totalAll, failed, uploading, done, pending, pctDone };
  }, [stats]);

  /* Find Next Up entries (earliest scheduled pending upload per channel) */
  const nextUpJobIds = useMemo(() => {
    const nextMap = new Map<string, { jobId: string; time: number }>();
    for (const e of entries) {
      if (e.normalizedStatus !== "pending" || !e.job_id) continue;
      const targetCh = e.channel_name || e.channel_id || "default";
      const schedTime = e.scheduled_time ? new Date(e.scheduled_time).getTime() : Infinity;
      const current = nextMap.get(targetCh);
      if (!current || schedTime < current.time) {
        nextMap.set(targetCh, { jobId: e.job_id, time: schedTime });
      }
    }
    return new Set(Array.from(nextMap.values()).map((v) => v.jobId));
  }, [entries]);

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

    // Sort items within each series by episode_number ascending, then scheduled/created time
    for (const items of g.values()) {
      items.sort((a, b) => {
        if (a.episode_number != null && b.episode_number != null) {
          return a.episode_number - b.episode_number;
        }
        if (a.episode_number != null) return -1;
        if (b.episode_number != null) return 1;
        const timeA = a.scheduled_time || a.created_at || "";
        const timeB = b.scheduled_time || b.created_at || "";
        return timeA.localeCompare(timeB);
      });
    }

    return {
      noSeries,
      series: Array.from(g.entries())
        .map(([key, items]) => ({ key, items }))
        .sort((a, b) => b.items.length - a.items.length),
    };
  }, [filteredEntries]);

  /* Pagination */
  const totalPages = useMemo(() => Math.ceil(filteredEntries.length / pageSize), [filteredEntries.length, pageSize]);
  const paginatedEntries = useMemo(() => {
    if (groupBySeries) return filteredEntries;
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

  /* ── Batch actions per series ── */
  const retrySeriesFailed = useCallback(async (seriesItems: EnrichedEntry[]) => {
    const failedItems = seriesItems.filter((e) => e.normalizedStatus === "failed");
    if (failedItems.length === 0) return;
    const results = await Promise.allSettled(
      failedItems.map((e) => retryUpload(e.channel_id!, e.job_id!)),
    );
    const ok = results.filter((r) => r.status === "fulfilled").length;
    setMessage(`Retried ${ok} failed item(s) in series`);
    fetchAll();
  }, [fetchAll]);

  const deleteSeriesItems = useCallback(async (seriesItems: EnrichedEntry[]) => {
    for (const e of seriesItems) {
      if (e.channel_id && e.job_id) {
        try { await deleteUpload(e.channel_id, e.job_id); } catch (ex) { console.warn("Delete series item failed:", ex); }
      }
    }
    setMessage(`Deleted ${seriesItems.length} items from series`);
    fetchAll();
  }, [fetchAll]);

  /* ── Single Actions ── */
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

  const handleOpen = useCallback((channelId: string, jobId: string, publishedUrl?: string) => {
    const safe = publishedUrl ? safeHref(publishedUrl) : undefined;
    if (safe) {
      window.open(safe, "_blank");
    } else {
      window.open(`/api/upload-queue/open/${channelId}/${jobId}`, "_blank");
    }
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

  /* ── Render Helpers ── */
  function renderActions(entry: EnrichedEntry) {
    const chId = entry.channel_id!;
    const jId = entry.job_id!;
    const ns = entry.normalizedStatus;
    const publishedUrl = entry.uploaded_video_url || entry.published_url || (entry.upload_result && typeof entry.upload_result === 'object' ? (entry.upload_result as any).url : undefined);
    return (
      <div className="flex items-center justify-end gap-1">
        <Button variant="ghost" size="sm" onClick={() => handleOpen(chId, jId, publishedUrl)} title={publishedUrl ? "Open Published Post" : "Open Video Preview"} aria-label="Open video">
          <ExternalLink weight="bold" className="h-3.5 w-3.5" />
        </Button>
        {ns === "failed" && (
          <Button variant="ghost" size="sm" onClick={() => handleRetry(chId, jId)} title="Retry Upload" aria-label="Retry upload" className="text-amber-600 hover:text-amber-700">
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {ns === "pending" && (
          <Button variant="ghost" size="sm" onClick={() => handleUploadNow(chId, jId)}
            className="text-emerald-600 hover:text-emerald-700" title="Upload Now" aria-label="Upload now">
            <UploadCloud weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {["pending", "uploading"].includes(ns) && (
          <Button variant="ghost" size="sm" onClick={() => handleCancel(chId, jId)}
            className="text-amber-500 hover:text-amber-600" title="Cancel Upload" aria-label="Cancel upload">
            <X className="h-3.5 w-3.5" />
          </Button>
        )}
        {ns === "done" && (
          <Button variant="ghost" size="sm" onClick={() => openRequeue(entry)} title="Requeue to other channels" aria-label="Requeue upload">
            <RefreshCw weight="bold" className="h-3.5 w-3.5 text-primary" />
          </Button>
        )}
        {confirmRowDelete === jId ? (
          <div className="flex items-center gap-1 bg-rose-500/10 rounded-lg p-0.5 border border-rose-500/20">
            <Button variant="ghost" size="sm" onClick={() => setConfirmRowDelete(null)}
              className="text-content-muted !px-1.5" title="Cancel">
              <X className="h-3.5 w-3.5" />
            </Button>
            <Button variant="ghost" size="sm" onClick={() => { setConfirmRowDelete(null); handleDelete(chId, jId); }}
              className="text-rose-600 hover:text-rose-700 font-medium !px-1.5 text-[11px]" title="Confirm Delete">
              Delete
            </Button>
          </div>
        ) : (
          <Button variant="ghost" size="sm" onClick={() => setConfirmRowDelete(jId)}
            className="text-rose-500/80 hover:text-rose-600" title="Delete Upload" aria-label="Delete upload">
            <Trash2 weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
      </div>
    );
  }

  function StatusIcon({ status }: { status: string }) {
    const meta = STATUS_META[status] ?? STATUS_META.pending;
    const Icon = meta.icon;
    const spin = status === "uploading";
    return <Icon weight={status === "uploading" ? "bold" : "fill"}
      className={`h-3.5 w-3.5 shrink-0 ${meta.color} ${spin ? "animate-spin" : ""}`} />;
  }

  function renderDetailRow(entry: EnrichedEntry) {
    return (
      <tr key={`detail-${entry.channel_id}-${entry.job_id}`}
        className="border-b border-border/50 last:border-0 bg-surface-muted/20">
        <td colSpan={6} className="px-5 py-4">
          <div className="grid grid-cols-1 gap-x-6 gap-y-3 text-xs sm:grid-cols-2 lg:grid-cols-4">
            {entry.job_id && (
              <div className="space-y-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted block">Job ID</span>
                <span className="font-mono text-content select-all font-medium">{entry.job_id}</span>
              </div>
            )}
            {entry.channel_id && (
              <div className="space-y-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted block">Channel ID</span>
                <span className="font-mono text-content select-all font-medium">{entry.channel_id}</span>
              </div>
            )}
            {entry.source_url && (
              <div className="col-span-2 space-y-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted block">Source Video URL</span>
                <a href={safeHref(entry.source_url)} target="_blank" rel="noreferrer"
                  className="text-primary hover:underline truncate block max-w-full font-medium">{entry.source_url}</a>
              </div>
            )}
            {entry.description && (
              <div className="col-span-full space-y-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted block">Description</span>
                <p className="text-content rounded-lg bg-surface p-2.5 border border-border text-xs leading-relaxed">{entry.description}</p>
              </div>
            )}
            {entry.tags && entry.tags.length > 0 && (
              <div className="col-span-full flex items-center gap-1.5 flex-wrap">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted">Tags:</span>
                {entry.tags.map((t) => (
                  <span key={t} className="rounded-md bg-surface border border-border px-2 py-0.5 text-[10px] text-content-muted font-medium">{t}</span>
                ))}
              </div>
            )}
            {entry.hashtags && entry.hashtags.length > 0 && (
              <div className="col-span-full flex items-center gap-1.5 flex-wrap">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted">Hashtags:</span>
                {entry.hashtags.map((h) => (
                  <span key={h} className="text-[11px] font-medium text-sky-600 dark:text-sky-400">#{h}</span>
                ))}
              </div>
            )}
            {entry.upload_result && (
              <div className="col-span-full space-y-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-rose-500 block">Upload Error Details</span>
                <pre className="max-h-32 overflow-auto rounded-lg bg-rose-500/10 p-3 border border-rose-500/20 font-mono text-[11px] text-rose-700 dark:text-rose-300">
                  {JSON.stringify(entry.upload_result, null, 2)}
                </pre>
              </div>
            )}
            {entry.video_path && (
              <div className="col-span-2 space-y-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-content-muted block">Local File Path</span>
                <span className="font-mono text-content truncate block text-[11px] bg-surface p-1.5 rounded border border-border">{entry.video_path}</span>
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
    const statusStyle = getQueueStatusStyle(entry.normalizedStatus);
    const isToday = isRecentOrToday(entry.created_at);
    const isNextUp = Boolean(entry.job_id && nextUpJobIds.has(entry.job_id));

    return (
      <tbody key={rowId}>
        <tr className={`border-b border-border transition-all duration-150 last:border-0 group ${statusStyle.row} ${
          isSelected ? "bg-primary/10" : ""
        } ${isNextUp ? "bg-amber-500/[0.05] dark:bg-amber-500/[0.08]" : ""}`}
          onContextMenu={(e) => showContext(e, entry)}>
          {/* Bulk checkbox */}
          {bulkMode && (
            <td className="w-8 px-3 py-3.5">
              <input type="checkbox" checked={isSelected}
                onChange={() => toggleSelect(entry.job_id ?? "")}
                className="h-4 w-4 rounded border-border text-primary focus:ring-primary/20 cursor-pointer" />
            </td>
          )}
          {/* Title + Meta with Status Dot */}
          <td className="px-3 py-2 cursor-pointer" onClick={() => setExpandedRow(isExpanded ? null : rowId)}>
            <div className="flex items-start gap-2.5">
              <span
                className={`mt-1 h-2 w-2 rounded-full shrink-0 ${statusStyle.dot}`}
                title={statusStyle.title}
              />
              <div className="flex flex-col min-w-0 max-w-[360px]">
                <div className="flex items-center gap-1.5 flex-wrap">
                  {entry.episode_number != null && (
                    <span className="shrink-0 bg-primary/15 border border-primary/25 px-1.5 py-0.5 rounded text-[9px] font-bold text-primary">
                      EP {entry.episode_number}
                    </span>
                  )}
                  {Number(entry.upload_retry_count || 0) > 0 && (
                    <span className="shrink-0 bg-amber-500/15 border border-amber-500/25 px-1.5 py-0.5 rounded text-[9px] font-bold text-amber-600 dark:text-amber-400" title={`Upload retried ${entry.upload_retry_count} times`}>
                      Retry {entry.upload_retry_count}
                    </span>
                  )}
                  <span className="truncate text-xs font-semibold text-content group-hover:text-primary transition-colors" title={entry.title || "Untitled"}>
                    {entry.title || "Untitled"}
                  </span>
                </div>
                <div className="flex items-center gap-1.5 mt-0.5">
                  <span className="font-mono text-[9px] text-content-muted font-medium bg-surface-muted px-1 py-0.2 rounded">
                    {entry.job_id ? entry.job_id.slice(0, 10) + "…" : "-"}
                  </span>
                  {entry.series_key && (
                    <span className="text-[9px] font-medium text-primary/80 truncate">· {entry.series_key.slice(0, 14)}</span>
                  )}
                </div>
              </div>
            </div>
          </td>
          {/* Channel */}
          <td className="px-3 py-2">
            <div className="flex items-center gap-1.5 max-w-[150px]">
              <PlatformIcon platform={entry.platform ?? ""} size="sm" />
              <span className="truncate text-xs font-semibold text-content">
                {entry.channel_name && entry.channel_name !== entry.channel_id
                  ? entry.channel_name
                  : entry.channel_id ?? "-"}
              </span>
            </div>
            {entry.scheduled_time && (
              <span className="mt-0.5 block text-[9px] font-medium text-amber-600 dark:text-amber-400">
                ⏱ {formatTime(entry.scheduled_time)}
              </span>
            )}
          </td>
          {/* Schedule / Status Badges */}
          <td className="px-3 py-2 text-[11px] whitespace-nowrap">
            <div className="flex flex-col gap-1 items-start">
              {isNextUp && (
                <span className="inline-flex items-center gap-1 rounded-md bg-amber-500/15 border border-amber-500/30 px-2 py-0.5 text-[10px] font-bold text-amber-600 dark:text-amber-400 animate-pulse">
                  ⚡ Sắp đăng đợt tới
                </span>
              )}
              {isToday && (
                <span className="inline-flex items-center gap-1 rounded-md bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[10px] font-bold text-emerald-600 dark:text-emerald-400">
                  ✨ Mới thêm hôm nay
                </span>
              )}
              {entry.uploaded_at ? (
                <span className="text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 flex items-center gap-1">
                  ✓ Đã đăng: {formatTime(entry.uploaded_at).slice(0, 16)}
                </span>
              ) : entry.scheduled_time ? (
                <span className="text-[10px] font-medium text-content-muted flex items-center gap-1">
                  ⏱ Hẹn giờ: {formatTime(entry.scheduled_time).slice(0, 16)}
                </span>
              ) : (
                <span className="text-[10px] text-content-subtle italic">Chờ xếp lịch</span>
              )}
            </div>
          </td>
          {/* Series col */}
          {showSeriesCol && (
            <td className="px-3 py-2">
              {entry.series_key ? (
                <button onClick={(e) => { e.stopPropagation(); setSeriesFilter(seriesFilter === entry.series_key ? null : entry.series_key!); }}
                  className={`rounded-full px-2 py-0.5 text-[10px] font-semibold transition-all
                    ${seriesFilter === entry.series_key
                      ? "bg-primary/20 text-primary border border-primary/30"
                      : "bg-surface-muted text-content-muted hover:text-content hover:bg-surface-muted/80"}`}>
                  {entry.series_key.slice(0, 14)}
                </button>
              ) : <span className="text-[10px] text-content-muted">—</span>}
            </td>
          )}
          {/* Actions */}
          <td className="px-3 py-2 text-right">{renderActions(entry)}</td>
        </tr>
        {isExpanded && renderDetailRow(entry)}
      </tbody>
    );
  }

  function renderTable(items: EnrichedEntry[], showSeriesCol: boolean) {
    return (
      <Card className="overflow-hidden p-0 border border-border shadow-xs" inset={false}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-surface-muted/50 text-[10px] font-bold uppercase tracking-wider text-content-muted">
                {bulkMode && <th className="w-8 px-2.5 py-2" />}
                <th className="px-3 py-2">Video / Episode</th>
                <th className="px-3 py-2">Target Channel</th>
                <th className="px-3 py-2">Đợt đăng & Trạng thái</th>
                {showSeriesCol && <th className="px-3 py-2">Series Key</th>}
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            {items.map((e) => renderRow(e, showSeriesCol))}
          </table>
        </div>
      </Card>
    );
  }

  function renderGroupedTable() {
    const colSpan = bulkMode ? 5 : 4;
    return (
      <Card className="overflow-hidden p-0 border border-border shadow-xs" inset={false}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-surface-muted/50 text-[10px] font-bold uppercase tracking-wider text-content-muted">
                {bulkMode && <th className="w-8 px-2.5 py-2" />}
                <th className="px-3 py-2">Video / Episode</th>
                <th className="px-3 py-2">Target Channel</th>
                <th className="px-3 py-2">Đợt đăng & Trạng thái</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            {/* Items without series */}
            {groups.noSeries.length > 0 && groups.noSeries.map((e) => renderRow(e, false))}

            {/* Series Groups */}
            {groups.series.map((g) => {
              const isOpen = seriesOpen[g.key] !== false;
              let pending = 0, uploading = 0, done = 0, failed = 0;
              for (const e of g.items) {
                if (e.normalizedStatus === "pending") pending++;
                else if (e.normalizedStatus === "uploading") uploading++;
                else if (e.normalizedStatus === "done") done++;
                else if (e.normalizedStatus === "failed") failed++;
              }
              const total = g.items.length;

              return (
                <Fragment key={g.key}>
                  {/* Series Section Header Row */}
                  <tr className="border-y border-border bg-surface-muted/60 hover:bg-surface-muted/80 transition-colors">
                    <td colSpan={colSpan} className="px-3 py-2">
                      <div className="flex items-center justify-between gap-3">
                        <button
                          onClick={() => setSeriesOpen((p) => ({ ...p, [g.key]: !isOpen }))}
                          className="flex items-center gap-2 text-left hover:opacity-80 transition-opacity min-w-0"
                        >
                          <div className="flex h-6 w-6 items-center justify-center rounded-lg bg-primary/15 text-primary shrink-0">
                            <Folder weight="bold" className="h-3.5 w-3.5" />
                          </div>
                          <span className="text-xs font-bold text-content truncate">{g.key}</span>
                          <span className="rounded-full bg-primary/10 border border-primary/20 px-2 py-0.5 text-[9px] font-bold text-primary shrink-0">
                            {total} Episodes
                          </span>
                          <div className="flex items-center gap-2 text-[10px] font-semibold text-content-muted ml-2">
                            {pending > 0 && <span className="text-amber-600 dark:text-amber-400">⏱ {pending} Pending</span>}
                            {uploading > 0 && <span className="text-sky-600 dark:text-sky-400">⚡ {uploading} Uploading</span>}
                            {done > 0 && <span className="text-emerald-600 dark:text-emerald-400">✓ {done} Done</span>}
                            {failed > 0 && <span className="text-rose-600 dark:text-rose-400">⚠ {failed} Failed</span>}
                          </div>
                        </button>

                        <div className="flex items-center gap-1.5 ml-auto">
                          {failed > 0 && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => retrySeriesFailed(g.items)}
                              title="Retry all failed in series"
                              className="text-amber-600 font-semibold text-[11px] !py-0.5 !px-2"
                            >
                              <RefreshCw weight="bold" className="h-3 w-3" /> Retry Failed ({failed})
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => deleteSeriesItems(g.items)}
                            title="Delete all items in series"
                            className="text-rose-500/80 hover:text-rose-600 text-[11px] !py-0.5 !px-1.5"
                          >
                            <Trash2 weight="bold" className="h-3 w-3" />
                          </Button>
                          <button
                            onClick={() => setSeriesOpen((p) => ({ ...p, [g.key]: !isOpen }))}
                            className="flex h-6 w-6 items-center justify-center rounded hover:bg-surface-muted transition-colors text-content-muted"
                          >
                            {isOpen ? <CaretUp weight="bold" className="h-3.5 w-3.5" /> : <CaretDown weight="bold" className="h-3.5 w-3.5" />}
                          </button>
                        </div>
                      </div>
                    </td>
                  </tr>

                  {/* Series Items */}
                  {isOpen && g.items.map((e) => renderRow(e, false))}
                </Fragment>
              );
            })}
          </table>
        </div>
      </Card>
    );
  }

  function renderSkeleton() {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-5">
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <SkeletonTable rows={8} cols={6} />
      </motion.div>
    );
  }

  /* ── Main Render ── */
  if (loading && entries.length === 0) return renderSkeleton();

  return (
    <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className="flex flex-col h-full space-y-4 overflow-hidden">

      <div className="shrink-0 space-y-3">
        {/* ── Header Toolbar (Tabs) ── */}
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-bento border border-border/80 bg-surface/80 p-3 shadow-diffuse backdrop-blur">
          {/* Status Tabs */}
          <div className="flex flex-wrap items-center gap-1.5">
            {TAB_OPTIONS.map((t) => (
              <button key={t.value}
                onClick={() => setActiveTab(activeTab === t.value ? "" : t.value)}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-all ${
                  activeTab === t.value
                    ? "border-primary bg-primary/15 text-primary shadow-xs"
                    : "border-border/80 bg-surface text-content-muted hover:border-primary/40 hover:text-content"
                }`}>
                {t.label}
                <span className="rounded bg-surface-muted px-1.5 py-0.2 text-[9px] font-bold opacity-80">
                  {t.value === "" ? summary.totalAll : (stats[t.value] ?? 0)}
                </span>
              </button>
            ))}
          </div>
          <div className="relative min-w-[200px] flex-1 sm:max-w-xs">
            <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
            <input type="text" value={search} onChange={(e) => setSearch(e.target.value)}
              placeholder="Search by title, job ID, channel, series, tag..."
              className="w-full rounded-xl border border-border bg-surface py-1.5 pl-9 pr-4 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
          </div>
        </div>

        {/* ── Messages ── */}
        <AnimatePresence>
          {message && (
            <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
              exit={{ opacity: 0, height: 0 }}
              className="flex items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-semibold text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300"
              role="status" aria-live="polite">
              <CheckCircle2 weight="fill" className="h-3.5 w-3.5 shrink-0" />
              {message}
              <button className="ml-auto" onClick={() => setMessage(null)} aria-label="Dismiss message"><X className="h-3.5 w-3.5" /></button>
            </motion.div>
          )}
          {error && (
            <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
              exit={{ opacity: 0, height: 0 }}
              className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300"
              role="alert">
              {error}
              <button className="ml-2 float-right" onClick={() => setError(null)} aria-label="Dismiss error"><X className="h-3.5 w-3.5" /></button>
            </motion.div>
          )}
        </AnimatePresence>

        {/* ── Filters Panel ── */}
        <AnimatePresence>
          {showFilters && (
            <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
              exit={{ opacity: 0, height: 0 }} className="overflow-hidden">
              <Card inset className="p-3 space-y-2 border-primary/20 bg-primary/5">
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <div>
                    <label className="mb-1 block text-[9px] font-bold uppercase tracking-wider text-content-muted">Target Platform</label>
                    <select value={platformFilter} onChange={(e) => setPlatformFilter(e.target.value)}
                      className="w-full rounded-lg border border-border bg-surface px-2.5 py-1.5 text-xs font-medium text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                      {PLATFORM_OPTIONS.map((o) => (<option key={o.value} value={o.value}>{o.label}</option>))}
                    </select>
                  </div>
                  <div>
                    <label className="mb-1 block text-[9px] font-bold uppercase tracking-wider text-content-muted">Channel Filter</label>
                    <select value={channelFilter ?? ""} onChange={(e) => setChannelFilter(e.target.value || null)}
                      className="w-full rounded-lg border border-border bg-surface px-2.5 py-1.5 text-xs font-medium text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                      <option value="">All Channels</option>
                      {channelOptions.map((o) => (<option key={o.value} value={o.value}>{truncate(o.label, 28)}</option>))}
                    </select>
                  </div>
                  <div>
                    <label className="mb-1 block text-[9px] font-bold uppercase tracking-wider text-content-muted">Series Key</label>
                    <input value={seriesFilter ?? ""} onChange={(e) => setSeriesFilter(e.target.value || null)}
                      placeholder="Search series_key…" className="w-full rounded-lg border border-border bg-surface px-2.5 py-1.5 text-xs font-medium text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                  </div>
                  <div className="flex items-end pb-1">
                    <label className="flex items-center gap-2 cursor-pointer font-medium">
                      <input type="checkbox" checked={groupBySeries} onChange={(e) => setGroupBySeries(e.target.checked)}
                        className="h-3.5 w-3.5 rounded border-border text-primary focus:ring-primary/20 cursor-pointer" />
                      <span className="text-xs text-content font-semibold">Group by Series (Accordion)</span>
                    </label>
                  </div>
                </div>
              </Card>
            </motion.div>
          )}
        </AnimatePresence>
      </div>

      {/* ── Data Display (Scrollable Container) ── */}
      <div className="flex-1 min-h-0 overflow-auto rounded-xl">
        {filteredEntries.length === 0 ? (
          <EmptyState icon={UploadCloud} title="No upload queue items found"
            description="The upload queue is empty."
            action={<Button variant="primary" size="sm" onClick={fetchAll}><RefreshCw weight="bold" className="h-3.5 w-3.5" /> Refresh Queue</Button>} />
        ) : groupBySeries ? (
          renderGroupedTable()
        ) : (
          renderTable(paginatedEntries, true)
        )}
      </div>

      {/* ── Pagination ── */}
      {!groupBySeries && totalPages > 1 && (
        <div className="shrink-0 flex items-center justify-between gap-4 pt-1">
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold text-content-muted">Rows per page:</span>
            <select value={pageSize} onChange={(e) => { setPageSize(Number(e.target.value)); setPage(0); }}
              className="rounded-lg border border-border bg-surface px-2 py-0.5 text-xs font-medium text-content focus:border-primary focus:outline-none">
              {[10, 25, 50, 100].map((n) => (<option key={n} value={n}>{n}</option>))}
            </select>
          </div>
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold text-content-muted">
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
                    className="min-w-[24px] !px-1 font-semibold" onClick={() => setPage(p)}>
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
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-xs p-4">
          <Card inset className="w-full max-w-lg space-y-4 border-border shadow-xl">
            <CardTitle className="text-base font-bold">Requeue to Target Channels</CardTitle>
            <p className="text-xs text-content-muted">
              Select channels to upload job <span className="font-mono font-semibold text-content">{requeueJobId.slice(0, 14)}…</span>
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
                      className={`relative flex flex-col gap-1 rounded-xl border p-3 text-left text-xs transition-all ${
                        !hasTarget
                          ? "cursor-not-allowed border-dashed border-border opacity-50 bg-surface-muted"
                          : sel
                            ? "border-primary bg-primary/10 shadow-sm font-semibold"
                            : "border-border bg-surface hover:border-primary/40 hover:shadow-xs"
                      }`}>
                      {sel && <span className="absolute right-2.5 top-2.5 text-primary"><CheckSquare weight="fill" className="h-4 w-4" /></span>}
                      <span className="font-bold text-content text-xs">{p.name || p.id}</span>
                      {p.facebook_role && <span className="text-[10px] text-content-muted font-medium">{p.facebook_role}</span>}
                      {!hasTarget && <span className="text-[10px] text-amber-600 dark:text-amber-400 font-semibold">No target configured</span>}
                    </button>
                  );
                })}
              </div>
            )}
            <div className="flex items-center justify-end gap-2 pt-2 border-t border-border">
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
            className="min-w-[170px] rounded-xl border border-border bg-surface py-1.5 shadow-xl">
            <button onClick={() => copyToClipboard(contextMenu.entry.job_id ?? "", "Job ID")}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-content hover:bg-surface-muted transition-colors">Copy Job ID</button>
            <button onClick={() => copyToClipboard(contextMenu.entry.channel_id ?? "", "Channel ID")}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-content hover:bg-surface-muted transition-colors">Copy Channel ID</button>
            <button onClick={() => copyToClipboard(contextMenu.entry.source_url ?? "", "Source URL")}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-content hover:bg-surface-muted transition-colors">Copy Source URL</button>
            <div className="my-1 border-t border-border" />
            <button onClick={() => { handleOpen(contextMenu.entry.channel_id!, contextMenu.entry.job_id!); setContextMenu(null); }}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-primary hover:bg-primary/10 transition-colors">Open Video</button>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}

export { UploadQueuePage };
