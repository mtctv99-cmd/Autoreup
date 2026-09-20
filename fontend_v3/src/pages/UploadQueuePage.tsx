import { useState, useEffect, useCallback, useMemo, useRef, Fragment } from "react";
import { useSearchParams } from "react-router-dom";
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

/* ── Custom Calendar Icon Component (Native SVG) ── */
function CalendarIcon({ className = "h-3.5 w-3.5" }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <rect x="3" y="4" width="18" height="18" rx="2" ry="2" />
      <line x1="16" y1="2" x2="16" y2="6" />
      <line x1="8" y1="2" x2="8" y2="6" />
      <line x1="3" y1="10" x2="21" y2="10" />
    </svg>
  );
}

/* ── Types ── */
interface QueueStats {
  pending?: number; uploading?: number; done?: number;
  failed?: number; cancelled?: number; [key: string]: number | undefined;
}

interface EnrichedEntry extends QueueEntry {
  normalizedStatus: string;
  isCreatedToday: boolean;
  isScheduledCloud: boolean;
  isPendingServer: boolean;
  isDirectPublished: boolean;
  isUploading: boolean;
  isFailed: boolean;
}

type ViewMode = "date" | "series" | "flat";
type DateGroupingMode = "schedule" | "created";

interface DateGroupInfo {
  dateKey: string;
  displayDate: string;
  dayBadge: string;
  isToday: boolean;
  isTomorrow: boolean;
  isPast: boolean;
  isFuture: boolean;
  doneCount: number;
  pendingCount: number;
  uploadingCount: number;
  failedCount: number;
  totalCount: number;
  channelMap: Record<string, { channelName: string; platform: string; done: number; pending: number; total: number }>;
  items: EnrichedEntry[];
}

const TAB_OPTIONS = [
  { label: "Tất cả", value: "" },
  { label: "✨ Mới vào hôm nay", value: "new_today" },
  { label: "⏳ Chờ server tải lên", value: "pending" },
  { label: "☁️ Đã upload lên lịch", value: "scheduled" },
  { label: "✅ Đã phát trực tiếp", value: "published" },
  { label: "🚀 Đang tải lên", value: "uploading" },
  { label: "❌ Thất bại", value: "failed" },
  { label: "Đã hủy", value: "cancelled" },
];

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

function getQueueStatusStyle(entry: EnrichedEntry | string) {
  if (typeof entry === "string") {
    const s = (entry || "").toLowerCase();
    if (s.includes("fail") || s.includes("err")) {
      return {
        dot: "bg-rose-500 ring-2 ring-rose-500/20",
        row: "border-l-2 border-l-rose-500 bg-rose-500/[0.04] hover:bg-rose-500/[0.08]",
        title: "Lỗi upload",
      };
    }
    if (s.includes("done") || s.includes("uploaded") || s.includes("finish") || s.includes("complete") || s.includes("success")) {
      return {
        dot: "bg-purple-500 ring-2 ring-purple-500/20",
        row: "border-l-2 border-l-purple-500 bg-purple-500/[0.03] hover:bg-purple-500/[0.07]",
        title: "Đã upload lên lịch",
      };
    }
    return {
      dot: "bg-amber-500 ring-2 ring-amber-500/20",
      row: "border-l-2 border-l-amber-500 bg-amber-500/[0.03] hover:bg-surface-muted/30",
      title: "Chờ tải lên",
    };
  }

  if (entry.isFailed) {
    return {
      dot: "bg-rose-500 ring-2 ring-rose-500/20",
      row: "border-l-2 border-l-rose-500 bg-rose-500/[0.04] hover:bg-rose-500/[0.08]",
      title: "Lỗi tải lên",
    };
  }
  if (entry.isUploading) {
    return {
      dot: "bg-sky-500 ring-2 ring-sky-500/20 animate-pulse",
      row: "border-l-2 border-l-sky-500 bg-sky-500/[0.04] hover:bg-sky-500/[0.08]",
      title: "Đang tải lên mạng xã hội",
    };
  }
  if (entry.isScheduledCloud) {
    return {
      dot: "bg-purple-500 ring-2 ring-purple-500/20",
      row: "border-l-2 border-l-purple-500 bg-purple-500/[0.03] hover:bg-purple-500/[0.07]",
      title: "Đã upload lên lịch (chờ giờ chiếu)",
    };
  }
  if (entry.isDirectPublished) {
    return {
      dot: "bg-emerald-500 ring-2 ring-emerald-500/20",
      row: "border-l-2 border-l-emerald-500 bg-emerald-500/[0.04] hover:bg-emerald-500/[0.08]",
      title: "Đã phát trực tiếp",
    };
  }
  // Pending server
  return {
    dot: "bg-amber-500 ring-2 ring-amber-500/20",
    row: "border-l-2 border-l-amber-500 bg-amber-500/[0.03] hover:bg-surface-muted/30",
    title: "Chờ server tải lên",
  };
}

function getVietnamCalendarDay(iso?: string | number | Date | null): string {
  if (!iso) return "no_date";
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "no_date";
    return new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Ho_Chi_Minh",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).format(d);
  } catch {
    return "no_date";
  }
}

function getTodayVietnamDateStr(): string {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Ho_Chi_Minh",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}

function isRecentOrToday(dateStr?: string): boolean {
  if (!dateStr) return false;
  try {
    const d = new Date(dateStr).getTime();
    const now = Date.now();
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

function formatDateTime(iso: string | undefined): { time: string; date: string; full: string } {
  if (!iso) return { time: "-", date: "-", full: "-" };
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return { time: "-", date: "-", full: String(iso) };
    const pad = (n: number) => String(n).padStart(2, "0");
    const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const date = `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()}`;
    return { time, date, full: `${time} ${date}` };
  } catch {
    return { time: "-", date: "-", full: String(iso) };
  }
}

function truncate(s: string, n: number): string {
  return s.length > n ? s.slice(0, n) + "…" : s;
}

/* Extract date key YYYY-MM-DD in Vietnam timezone */
function getEntryDateKey(e: QueueEntry, mode: DateGroupingMode = "schedule"): string {
  const raw = mode === "created" ? e.created_at : (e.scheduled_time || e.uploaded_at || e.created_at);
  return getVietnamCalendarDay(raw);
}

/* Parse dateKey into human-friendly Vietnamese label */
function formatDateGroupDetails(dateKey: string, nowVN: string, mode: DateGroupingMode = "schedule") {
  if (dateKey === "no_date") {
    return {
      displayDate: mode === "created" ? "Không có ngày vào hàng chờ" : "Chưa hẹn lịch ngày",
      dayBadge: mode === "created" ? "Không rõ ngày" : "Chưa xếp lịch",
      isToday: false,
      isTomorrow: false,
      isPast: false,
      isFuture: false,
    };
  }
  try {
    const [y, m, d] = dateKey.split("-").map(Number);
    const dateObj = new Date(y, m - 1, d);
    const [ny, nm, nd] = nowVN.split("-").map(Number);
    const todayObj = new Date(ny, nm - 1, nd);
    const diffDays = Math.round((dateObj.getTime() - todayObj.getTime()) / (24 * 60 * 60 * 1000));

    const isToday = diffDays === 0;
    const isTomorrow = diffDays === 1;
    const isPast = diffDays < 0;
    const isFuture = diffDays > 0;

    const weekdayFmt = new Intl.DateTimeFormat("vi-VN", { weekday: "long" }).format(dateObj);
    const dayStr = `${String(d).padStart(2, "0")}/${String(m).padStart(2, "0")}/${y}`;

    let dayBadge = "";
    if (isToday) dayBadge = mode === "created" ? "✨ Vào hôm nay" : "Hôm nay";
    else if (isTomorrow) dayBadge = mode === "created" ? "Vào ngày mai" : "Ngày mai";
    else if (diffDays === -1) dayBadge = mode === "created" ? "Vào hôm qua" : "Hôm qua";
    else if (diffDays > 1 && diffDays <= 7) dayBadge = `${diffDays} ngày tới`;
    else if (isPast) dayBadge = mode === "created" ? `${Math.abs(diffDays)} ngày trước` : "Đã qua";
    else dayBadge = "Tương lai";

    const prefix = mode === "created" ? "Ngày vào queue:" : "Lịch công chiếu:";
    const displayDate = `${prefix} ${weekdayFmt}, ${dayStr}`;
    return { displayDate, dayBadge, isToday, isTomorrow, isPast, isFuture };
  } catch {
    return {
      displayDate: dateKey,
      dayBadge: "",
      isToday: false,
      isTomorrow: false,
      isPast: false,
      isFuture: false,
    };
  }
}

/* ── UploadQueuePage ── */
export function UploadQueuePage() {
  const [entries, setEntries] = useState<EnrichedEntry[]>([]);
  const [stats, setStats] = useState<QueueStats>({});
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const [searchParams] = useSearchParams();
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

  /* View Mode: Date Schedule (default), Series Grouped, Flat List */
  const [viewMode, setViewMode] = useState<ViewMode>("date");
  const [dateGroupingMode, setDateGroupingMode] = useState<DateGroupingMode>("schedule");
  const [selectedDateFilter, setSelectedDateFilter] = useState<string | null>(null);
  const [dateTimelineTab, setDateTimelineTab] = useState<"all" | "upcoming" | "history">("all");
  const [dateGroupsOpen, setDateGroupsOpen] = useState<Record<string, boolean>>({});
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
      const todayVN = getTodayVietnamDateStr();
      setEntries(
        raw.map((e) => {
          const normStatus = normalizeForDisplay(e.queue_status ?? "unknown");
          const createdDay = getVietnamCalendarDay(e.created_at);
          const isCreatedToday = createdDay === todayVN;
          const isScheduledCloud = normStatus === "done" && Boolean(
            e.scheduled_time || (e.upload_result && typeof e.upload_result === "object" && (e.upload_result as any).status === "scheduled")
          );
          const isPendingServer = normStatus === "pending";
          const isDirectPublished = normStatus === "done" && !isScheduledCloud;
          const isUploading = normStatus === "uploading";
          const isFailed = normStatus === "failed";

          return {
            ...e,
            normalizedStatus: normStatus,
            isCreatedToday,
            isScheduledCloud,
            isPendingServer,
            isDirectPublished,
            isUploading,
            isFailed,
          };
        }),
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
    if (activeTab === "new_today") {
      f = f.filter((e) => e.isCreatedToday);
    } else if (activeTab === "scheduled") {
      f = f.filter((e) => e.isScheduledCloud);
    } else if (activeTab === "published") {
      f = f.filter((e) => e.isDirectPublished);
    } else if (activeTab) {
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
    if (seriesFilter && viewMode !== "series") {
      f = f.filter((e) => e.series_key === seriesFilter);
    }
    if (selectedDateFilter) {
      f = f.filter((e) => getEntryDateKey(e, dateGroupingMode) === selectedDateFilter);
    }
    return f;
  }, [entries, activeTab, search, channelFilter, seriesFilter, viewMode, selectedDateFilter, dateGroupingMode]);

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
    let pending = 0;
    let uploading = 0;
    let done = 0;
    let failed = 0;
    let cancelled = 0;
    let newToday = 0;
    let scheduled = 0;
    let published = 0;

    for (const e of entries) {
      const st = e.normalizedStatus;
      if (st === "pending") pending++;
      else if (st === "uploading") uploading++;
      else if (st === "done") done++;
      else if (st === "failed") failed++;
      else if (st === "cancelled") cancelled++;

      if (e.isCreatedToday) newToday++;
      if (e.isScheduledCloud) scheduled++;
      if (e.isDirectPublished) published++;
    }

    const totalAll = entries.length;
    const pctDone = totalAll > 0 ? Math.round((done / totalAll) * 100) : 0;
    return { totalAll, failed, uploading, done, pending, cancelled, newToday, scheduled, published, pctDone };
  }, [entries]);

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

  /* ── Series Groups ── */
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

  /* ── Date Groups (Timeline by Schedule / Created Date) ── */
  const dateGroups = useMemo(() => {
    const map = new Map<string, EnrichedEntry[]>();

    // Note: compute across entries matching search & channel, but not selectedDateFilter
    let baseList = entries;
    if (activeTab === "new_today") {
      baseList = baseList.filter((e) => e.isCreatedToday);
    } else if (activeTab === "scheduled") {
      baseList = baseList.filter((e) => e.isScheduledCloud);
    } else if (activeTab === "published") {
      baseList = baseList.filter((e) => e.isDirectPublished);
    } else if (activeTab) {
      baseList = baseList.filter((e) => e.normalizedStatus === activeTab);
    }

    if (search) {
      const q = search.toLowerCase();
      baseList = baseList.filter((e) =>
        (e.title && e.title.toLowerCase().includes(q))
        || (e.job_id && e.job_id.toLowerCase().includes(q))
        || (e.source_url && e.source_url.toLowerCase().includes(q))
        || (e.channel_name && e.channel_name.toLowerCase().includes(q))
        || (e.series_key && e.series_key.toLowerCase().includes(q))
        || (e.tags && e.tags.some((t) => t.toLowerCase().includes(q)))
      );
    }
    if (channelFilter) {
      baseList = baseList.filter((e) => (e.channel_name || e.channel_id) === channelFilter);
    }

    for (const e of baseList) {
      const k = getEntryDateKey(e, dateGroupingMode);
      if (!map.has(k)) map.set(k, []);
      map.get(k)!.push(e);
    }

    // Sort items within each date by time
    for (const items of map.values()) {
      items.sort((a, b) => {
        const timeA = dateGroupingMode === "created"
          ? (a.created_at || "")
          : (a.scheduled_time || a.uploaded_at || a.created_at || "");
        const timeB = dateGroupingMode === "created"
          ? (b.created_at || "")
          : (b.scheduled_time || b.uploaded_at || b.created_at || "");
        return timeA.localeCompare(timeB);
      });
    }

    const nowVN = getTodayVietnamDateStr();
    const result: DateGroupInfo[] = [];

    for (const [dateKey, items] of map.entries()) {
      const details = formatDateGroupDetails(dateKey, nowVN, dateGroupingMode);
      let doneCount = 0;
      let pendingCount = 0;
      let uploadingCount = 0;
      let failedCount = 0;
      const channelMap: Record<string, { channelName: string; platform: string; done: number; pending: number; total: number }> = {};

      for (const e of items) {
        const st = e.normalizedStatus;
        if (st === "done") doneCount++;
        else if (st === "pending") pendingCount++;
        else if (st === "uploading") uploadingCount++;
        else if (st === "failed") failedCount++;

        const chKey = e.channel_name || e.channel_id || "Kênh chưa đặt tên";
        if (!channelMap[chKey]) {
          channelMap[chKey] = {
            channelName: chKey,
            platform: e.platform || "youtube",
            done: 0,
            pending: 0,
            total: 0,
          };
        }
        channelMap[chKey].total++;
        if (st === "done") channelMap[chKey].done++;
        else if (st === "pending") channelMap[chKey].pending++;
      }

      result.push({
        dateKey,
        displayDate: details.displayDate,
        dayBadge: details.dayBadge,
        isToday: details.isToday,
        isTomorrow: details.isTomorrow,
        isPast: details.isPast,
        isFuture: details.isFuture,
        doneCount,
        pendingCount,
        uploadingCount,
        failedCount,
        totalCount: items.length,
        channelMap,
        items,
      });
    }

    // Sort upcoming dates ASC (Today -> Tomorrow -> Next week)
    const upcoming = result
      .filter((g) => !g.isPast && g.dateKey !== "no_date")
      .sort((a, b) => a.dateKey.localeCompare(b.dateKey));

    // Sort past dates DESC (Yesterday -> earlier)
    const past = result
      .filter((g) => g.isPast && g.dateKey !== "no_date")
      .sort((a, b) => b.dateKey.localeCompare(a.dateKey));

    const noDate = result.filter((g) => g.dateKey === "no_date");

    const timelineDates = dateGroupingMode === "created"
      ? result.filter((g) => g.dateKey !== "no_date").sort((a, b) => b.dateKey.localeCompare(a.dateKey))
      : [...upcoming, ...past];

    return {
      all: result,
      upcoming,
      past,
      noDate,
      timelineDates,
    };
  }, [entries, activeTab, search, channelFilter, dateGroupingMode]);

  /* Pagination */
  const totalPages = useMemo(() => Math.ceil(filteredEntries.length / pageSize), [filteredEntries.length, pageSize]);
  const paginatedEntries = useMemo(() => {
    if (viewMode !== "flat") return filteredEntries;
    return filteredEntries.slice(page * pageSize, (page + 1) * pageSize);
  }, [filteredEntries, page, pageSize, viewMode]);

  /* Reset page when filters change */
  useEffect(() => { setPage(0); }, [search, activeTab, platformFilter, channelFilter, seriesFilter, viewMode, selectedDateFilter]);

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
    if (targets.length === 0) { setMessage("Không có video thất bại nào được chọn"); return; }
    const results = await Promise.allSettled(
      targets.map((e) => retryUpload(e.channel_id!, e.job_id!)),
    );
    const ok = results.filter((r) => r.status === "fulfilled").length;
    const errs = results.filter((r) => r.status === "rejected").length;
    if (errs > 0) setError(`${errs} of ${results.length} retries failed`);
    setMessage(`Đã kích hoạt thử lại ${ok} video`);
    fetchAll();
  }, [entries, selected, fetchAll]);

  const bulkDelete = useCallback(async () => {
    for (const e of entries) {
      if (selected.has(e.job_id ?? "")) {
        try { await deleteUpload(e.channel_id!, e.job_id!); } catch (ex) { console.warn("Bulk delete upload failed:", ex); }
      }
    }
    setConfirmBulkDelete(false);
    setMessage(`Đã xóa ${selected.size} video khỏi hàng đợi`);
    fetchAll();
  }, [entries, selected, fetchAll]);

  /* ── Batch actions per series or date ── */
  const retryItemsFailed = useCallback(async (items: EnrichedEntry[]) => {
    const failedItems = items.filter((e) => e.normalizedStatus === "failed");
    if (failedItems.length === 0) return;
    const results = await Promise.allSettled(
      failedItems.map((e) => retryUpload(e.channel_id!, e.job_id!)),
    );
    const ok = results.filter((r) => r.status === "fulfilled").length;
    setMessage(`Đã thử lại ${ok} video lỗi`);
    fetchAll();
  }, [fetchAll]);

  const deleteItemsGroup = useCallback(async (items: EnrichedEntry[]) => {
    for (const e of items) {
      if (e.channel_id && e.job_id) {
        try { await deleteUpload(e.channel_id, e.job_id); } catch (ex) { console.warn("Delete item failed:", ex); }
      }
    }
    setMessage(`Đã xóa ${items.length} video`);
    fetchAll();
  }, [fetchAll]);

  /* ── Single Actions ── */
  const handleRetry = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await retryUpload(channelId, jobId); setMessage("Đã gửi yêu cầu thử lại"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Retry failed"); }
  }, [fetchAll]);

  const handleUploadNow = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await uploadNow(channelId, jobId); setMessage("Đã đẩy video vào tiến trình tải ngay"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Upload now failed"); }
  }, [fetchAll]);

  const handleCancel = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await cancelUpload(channelId, jobId); setMessage("Đã hủy lượt tải"); fetchAll(); }
    catch (e) { setError(e instanceof Error ? e.message : "Cancel failed"); }
  }, [fetchAll]);

  const handleDelete = useCallback(async (channelId: string, jobId: string) => {
    try { setError(null); await deleteUpload(channelId, jobId); setMessage("Đã xóa khỏi hàng đợi"); fetchAll(); }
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
      setMessage("Đã chuyển hàng đợi sang kênh mới thành công"); fetchAll();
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
    navigator.clipboard.writeText(text).then(() => setMessage(`Đã sao chép ${label}`));
    setContextMenu(null);
  }, []);

  /* ── Render Helpers ── */
  function renderActions(entry: EnrichedEntry) {
    const chId = entry.channel_id!;
    const jId = entry.job_id!;
    const ns = entry.normalizedStatus;
    const publishedUrl = entry.uploaded_video_url || entry.published_url || (entry.upload_result && typeof entry.upload_result === "object" ? (entry.upload_result as any).url : undefined);
    return (
      <div className="flex items-center justify-end gap-1">
        <Button variant="ghost" size="sm" onClick={() => handleOpen(chId, jId, publishedUrl)} title={publishedUrl ? "Mở bài đăng trên nền tảng" : "Xem trước video"} aria-label="Open video">
          <ExternalLink weight="bold" className="h-3.5 w-3.5" />
        </Button>
        {ns === "failed" && (
          <Button variant="ghost" size="sm" onClick={() => handleRetry(chId, jId)} title="Thử lại đăng video" aria-label="Retry upload" className="text-amber-600 hover:text-amber-700">
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {ns === "pending" && (
          <Button variant="ghost" size="sm" onClick={() => handleUploadNow(chId, jId)}
            className="text-emerald-600 hover:text-emerald-700" title="Tải lên ngay lập tức" aria-label="Upload now">
            <UploadCloud weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
        {["pending", "uploading"].includes(ns) && (
          <Button variant="ghost" size="sm" onClick={() => handleCancel(chId, jId)}
            className="text-amber-500 hover:text-amber-600" title="Hủy lượt tải" aria-label="Cancel upload">
            <X className="h-3.5 w-3.5" />
          </Button>
        )}
        {ns === "done" && (
          <Button variant="ghost" size="sm" onClick={() => openRequeue(entry)} title="Đăng lại sang kênh khác (Requeue)" aria-label="Requeue upload">
            <RefreshCw weight="bold" className="h-3.5 w-3.5 text-primary" />
          </Button>
        )}
        {confirmRowDelete === jId ? (
          <div className="flex items-center gap-1 bg-rose-500/10 rounded-lg p-0.5 border border-rose-500/20">
            <Button variant="ghost" size="sm" onClick={() => setConfirmRowDelete(null)}
              className="text-content-muted !px-1.5" title="Hủy">
              <X className="h-3.5 w-3.5" />
            </Button>
            <Button variant="ghost" size="sm" onClick={() => { setConfirmRowDelete(null); handleDelete(chId, jId); }}
              className="text-rose-600 hover:text-rose-700 font-bold !px-1.5 text-[11px]" title="Xác nhận xóa">
              Xóa
            </Button>
          </div>
        ) : (
          <Button variant="ghost" size="sm" onClick={() => setConfirmRowDelete(jId)}
            className="text-rose-500/80 hover:text-rose-600" title="Xóa khỏi hàng đợi" aria-label="Delete upload">
            <Trash2 weight="bold" className="h-3.5 w-3.5" />
          </Button>
        )}
      </div>
    );
  }

  function renderDetailRow(entry: EnrichedEntry, showSeriesCol: boolean = true) {
    const detailColSpan = (bulkMode ? 1 : 0) + 4 + (showSeriesCol ? 1 : 0);
    return (
      <tr key={`detail-${entry.channel_id}-${entry.job_id}`}
        className="border-b border-border/50 last:border-0 bg-surface-muted/20">
        <td colSpan={detailColSpan} className="px-5 py-4">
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
                <span className="text-[10px] font-semibold uppercase tracking-wider text-rose-500 block">Upload Details</span>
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
    const statusStyle = getQueueStatusStyle(entry);
    const isNextUp = Boolean(entry.job_id && nextUpJobIds.has(entry.job_id));

    return (
      <Fragment key={rowId}>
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
            <div className="flex items-center gap-1.5 max-w-[170px]">
              <PlatformIcon platform={entry.platform ?? ""} size="sm" />
              <span className="truncate text-xs font-semibold text-content" title={entry.channel_name || entry.channel_id}>
                {entry.channel_name && entry.channel_name !== entry.channel_id
                  ? entry.channel_name
                  : entry.channel_id ?? "-"}
              </span>
            </div>
            {entry.scheduled_time && (
              <span className="mt-0.5 block text-[9px] font-medium text-amber-600 dark:text-amber-400">
                ⏱ {formatDateTime(entry.scheduled_time).full}
              </span>
            )}
          </td>
          {/* Schedule / Status Badges */}
          <td className="px-3 py-2 text-[11px]">
            <div className="flex flex-col gap-1 items-start min-w-[210px] max-w-[300px]">
              {/* Primary Status Pill: Clearly distinguishes Scheduled Cloud vs Pending Server vs Live */}
              {entry.isScheduledCloud ? (
                <span className="inline-flex items-center gap-1.5 rounded-md bg-purple-500/15 border border-purple-500/30 px-2 py-0.5 text-[10px] font-bold text-purple-700 dark:text-purple-300 shadow-xs">
                  <span className="h-1.5 w-1.5 rounded-full bg-purple-500 shrink-0" />
                  ☁️ ĐÃ UPLOAD LÊN LỊCH
                </span>
              ) : entry.isPendingServer ? (
                <div className="flex items-center gap-1 flex-wrap">
                  <span className="inline-flex items-center gap-1.5 rounded-md bg-amber-500/15 border border-amber-500/30 px-2 py-0.5 text-[10px] font-bold text-amber-700 dark:text-amber-300 shadow-xs">
                    <span className="h-1.5 w-1.5 rounded-full bg-amber-500 shrink-0" />
                    ⏳ CHỜ SERVER TẢI LÊN
                  </span>
                  {isNextUp && (
                    <span className="rounded-md bg-amber-500/25 border border-amber-500/40 px-1.5 py-0.5 text-[9px] font-bold text-amber-800 dark:text-amber-200 animate-pulse">
                      ⚡ Tiếp theo
                    </span>
                  )}
                </div>
              ) : entry.isUploading ? (
                <span className="inline-flex items-center gap-1.5 rounded-md bg-sky-500/15 border border-sky-500/30 px-2 py-0.5 text-[10px] font-bold text-sky-700 dark:text-sky-300">
                  <LoaderCircle className="h-3 w-3 animate-spin shrink-0" />
                  🚀 ĐANG TẢI LÊN...
                </span>
              ) : entry.isFailed ? (
                <span className="inline-flex items-center gap-1.5 rounded-md bg-rose-500/15 border border-rose-500/30 px-2 py-0.5 text-[10px] font-bold text-rose-700 dark:text-rose-300">
                  <AlertCircle weight="bold" className="h-3 w-3 shrink-0" />
                  ⚠️ LỖI TẢI LÊN
                </span>
              ) : (
                <span className="inline-flex items-center gap-1.5 rounded-md bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-[10px] font-bold text-emerald-700 dark:text-emerald-300">
                  <CheckCircle2 weight="bold" className="h-3 w-3 shrink-0" />
                  ✓ ĐÃ PHÁT TRỰC TIẾP
                </span>
              )}

              {/* Tag for newly entered queue today */}
              {entry.isCreatedToday && (
                <span className="inline-flex items-center gap-1 rounded-md bg-emerald-500/10 border border-emerald-500/25 px-1.5 py-0.2 text-[9px] font-bold text-emerald-600 dark:text-emerald-400">
                  ✨ Vừa vào hàng chờ hôm nay
                </span>
              )}

              {/* Timestamps breakdown: clearly contrasting schedule time vs upload time vs queue entry time */}
              <div className="flex flex-col gap-0.5 text-[10px] text-content-muted">
                {entry.scheduled_time && (
                  <span className="font-medium text-amber-600 dark:text-amber-400 flex items-center gap-1">
                    <Clock weight="bold" className="h-3 w-3 shrink-0" />
                    Lịch chiếu: <strong className="font-semibold">{formatDateTime(entry.scheduled_time).full}</strong>
                  </span>
                )}
                {entry.uploaded_at && (
                  <span className="text-[9px] text-emerald-600 dark:text-emerald-400 flex items-center gap-1">
                    ✓ Gửi Cloud: {formatDateTime(entry.uploaded_at).time} ({formatDateTime(entry.uploaded_at).date})
                  </span>
                )}
                {entry.created_at && (
                  <span className="text-[9px] text-content-subtle flex items-center gap-1">
                    📥 Vào queue: {formatDateTime(entry.created_at).time} ({formatDateTime(entry.created_at).date})
                  </span>
                )}
              </div>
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
        {isExpanded && renderDetailRow(entry, showSeriesCol)}
      </Fragment>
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
                <th className="px-3 py-2">Kênh đăng & Nền tảng</th>
                <th className="px-3 py-2">Trạng thái Upload & Thời gian</th>
                {showSeriesCol && <th className="px-3 py-2">Series Key</th>}
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {items.map((e) => renderRow(e, showSeriesCol))}
            </tbody>
          </table>
        </div>
      </Card>
    );
  }

  /* ── Series Grouped Table ── */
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
                <th className="px-3 py-2">Kênh đăng & Nền tảng</th>
                <th className="px-3 py-2">Trạng thái Upload & Thời gian</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            {groups.noSeries.length > 0 && (
              <tbody className="border-b border-border last:border-0">
                {groups.noSeries.map((e) => renderRow(e, false))}
              </tbody>
            )}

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
                <tbody key={g.key} className="border-b border-border last:border-0">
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
                            {pending > 0 && <span className="text-amber-600 dark:text-amber-400">⏱ {pending} Chờ</span>}
                            {uploading > 0 && <span className="text-sky-600 dark:text-sky-400">⚡ {uploading} Đang tải</span>}
                            {done > 0 && <span className="text-emerald-600 dark:text-emerald-400">✓ {done} Xong</span>}
                            {failed > 0 && <span className="text-rose-600 dark:text-rose-400">⚠ {failed} Lỗi</span>}
                          </div>
                        </button>

                        <div className="flex items-center gap-1.5 ml-auto">
                          {failed > 0 && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => retryItemsFailed(g.items)}
                              title="Thử lại các video lỗi trong series"
                              className="text-amber-600 font-semibold text-[11px] !py-0.5 !px-2"
                            >
                              <RefreshCw weight="bold" className="h-3 w-3" /> Thử lại ({failed})
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => deleteItemsGroup(g.items)}
                            title="Xóa tất cả video trong series"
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
                  {isOpen && g.items.map((e) => renderRow(e, false))}
                </tbody>
              );
            })}
          </table>
        </div>
      </Card>
    );
  }

  /* ── Date Timeline Strip (Horizontal Overview) ── */
  function renderDateTimelineStrip() {
    const totalEntries = entries.length;
    const upcomingEntriesCount = dateGroups.upcoming.reduce((acc, g) => acc + g.totalCount, 0);
    const pastEntriesCount = dateGroups.past.reduce((acc, g) => acc + g.totalCount, 0);

    return (
      <div className="space-y-2 rounded-xl border border-border/70 bg-surface/60 p-2.5 backdrop-blur-xs">
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[11px] font-bold uppercase tracking-wider text-content-muted flex items-center gap-1">
              <CalendarIcon className="h-3.5 w-3.5 text-primary" />
              Lịch trình theo ngày
            </span>

            {/* Mode Switcher: Scheduled vs Created */}
            <div className="flex items-center gap-1 rounded-lg border border-border bg-surface-muted/60 p-0.5 text-[11px]">
              <button
                type="button"
                onClick={() => setDateGroupingMode("schedule")}
                className={`px-2 py-0.5 rounded-md font-bold transition-all ${
                  dateGroupingMode === "schedule"
                    ? "bg-primary text-white shadow-xs"
                    : "text-content-muted hover:text-content"
                }`}
                title="Gom nhóm theo ngày hẹn công chiếu trên YouTube/TikTok/Facebook"
              >
                📅 Ngày hẹn chiếu
              </button>
              <button
                type="button"
                onClick={() => setDateGroupingMode("created")}
                className={`px-2 py-0.5 rounded-md font-bold transition-all ${
                  dateGroupingMode === "created"
                    ? "bg-primary text-white shadow-xs"
                    : "text-content-muted hover:text-content"
                }`}
                title="Gom nhóm theo ngày render xong và được đưa vào hàng chờ upload"
              >
                📥 Ngày vào queue
              </button>
            </div>

            {selectedDateFilter && (
              <button
                onClick={() => setSelectedDateFilter(null)}
                className="inline-flex items-center gap-1 rounded-md bg-primary/10 border border-primary/20 px-1.5 py-0.5 text-[10px] font-bold text-primary hover:bg-primary/20 transition-colors"
              >
                Đang lọc ngày: {selectedDateFilter} <X className="h-2.5 w-2.5" />
              </button>
            )}
          </div>

          {/* Quick Segment Filter */}
          <div className="flex items-center gap-1 text-[11px]">
            <button
              onClick={() => { setDateTimelineTab("all"); setSelectedDateFilter(null); }}
              className={`px-2 py-0.5 rounded-md font-semibold transition-all ${
                dateTimelineTab === "all" && !selectedDateFilter
                  ? "bg-primary text-white shadow-xs"
                  : "text-content-muted hover:text-content hover:bg-surface"
              }`}
            >
              Tất cả ({totalEntries})
            </button>
            <button
              onClick={() => { setDateTimelineTab("upcoming"); setSelectedDateFilter(null); }}
              className={`px-2 py-0.5 rounded-md font-semibold transition-all ${
                dateTimelineTab === "upcoming" && !selectedDateFilter
                  ? "bg-primary text-white shadow-xs"
                  : "text-content-muted hover:text-content hover:bg-surface"
              }`}
            >
              {dateGroupingMode === "created" ? "✨ Hôm nay & Gần đây" : "⚡ Sắp tới & Hôm nay"} ({upcomingEntriesCount})
            </button>
            <button
              onClick={() => { setDateTimelineTab("history"); setSelectedDateFilter(null); }}
              className={`px-2 py-0.5 rounded-md font-semibold transition-all ${
                dateTimelineTab === "history" && !selectedDateFilter
                  ? "bg-primary text-white shadow-xs"
                  : "text-content-muted hover:text-content hover:bg-surface"
              }`}
            >
              {dateGroupingMode === "created" ? "📜 Ngày cũ hơn" : "📜 Đã xong"} ({pastEntriesCount})
            </button>
          </div>
        </div>

        {/* Scrollable Day Pills */}
        <div className="flex items-center gap-2 overflow-x-auto pb-1 pt-0.5 no-scrollbar">
          {dateGroups.timelineDates.map((g) => {
            const isSelected = selectedDateFilter === g.dateKey;
            const isToday = g.isToday;
            const isTomorrow = g.isTomorrow;

            return (
              <button
                key={g.dateKey}
                onClick={() => setSelectedDateFilter(isSelected ? null : g.dateKey)}
                className={`flex shrink-0 items-center gap-2 rounded-xl border px-3 py-1.5 text-xs font-semibold transition-all ${
                  isSelected
                    ? "border-primary bg-primary/15 text-primary ring-2 ring-primary/20 shadow-sm"
                    : isToday
                      ? "border-emerald-500/40 bg-emerald-500/[0.08] text-emerald-700 dark:text-emerald-300 hover:border-emerald-500"
                      : isTomorrow
                        ? "border-sky-500/30 bg-sky-500/[0.06] text-sky-700 dark:text-sky-300 hover:border-sky-500"
                        : "border-border bg-surface text-content-muted hover:border-primary/40 hover:text-content"
                }`}
              >
                <div className="flex flex-col text-left">
                  <span className="text-[10px] font-bold leading-tight">
                    {isToday ? (dateGroupingMode === "created" ? "✨ Vào hôm nay" : "Hôm nay") : isTomorrow ? "Ngày mai" : (g.dayBadge || "Lịch ngày")}
                  </span>
                  <span className="text-[9px] text-content-subtle font-mono">
                    {g.dateKey === "no_date" ? "—" : `${g.dateKey.split("-")[2]}/${g.dateKey.split("-")[1]}`}
                  </span>
                </div>
                <div className="flex items-center gap-1 text-[10px] font-bold">
                  {g.doneCount > 0 && (
                    <span className="rounded bg-purple-500/20 px-1 py-0.2 text-purple-600 dark:text-purple-400" title={`${g.doneCount} video đã lên lịch`}>
                      ☁️{g.doneCount}
                    </span>
                  )}
                  {g.pendingCount > 0 && (
                    <span className="rounded bg-amber-500/20 px-1 py-0.2 text-amber-600 dark:text-amber-400" title={`${g.pendingCount} video chờ tải`}>
                      ⏳{g.pendingCount}
                    </span>
                  )}
                  {g.failedCount > 0 && (
                    <span className="rounded bg-rose-500/20 px-1 py-0.2 text-rose-600 dark:text-rose-400" title={`${g.failedCount} video lỗi`}>
                      ⚠{g.failedCount}
                    </span>
                  )}
                </div>
              </button>
            );
          })}
        </div>
      </div>
    );
  }

  /* ── Date Schedule Grouped Table ── */
  function renderDateGroupedTable() {
    let targetGroups: DateGroupInfo[] = [];

    if (selectedDateFilter) {
      targetGroups = dateGroups.all.filter((g) => g.dateKey === selectedDateFilter);
    } else if (dateTimelineTab === "upcoming") {
      targetGroups = dateGroups.upcoming;
    } else if (dateTimelineTab === "history") {
      targetGroups = dateGroups.past;
    } else {
      // Default "all": upcoming first (ASC), then past (DESC), then noDate
      targetGroups = [...dateGroups.upcoming, ...dateGroups.past, ...dateGroups.noDate];
    }

    if (targetGroups.length === 0) {
      return (
        <EmptyState
          icon={CalendarIcon}
          title="Không có video nào trong ngày đã chọn"
          description="Thử chọn ngày khác hoặc xóa bộ lọc ngày."
          action={
            <Button variant="secondary" size="sm" onClick={() => { setSelectedDateFilter(null); setDateTimelineTab("all"); }}>
              Xem tất cả các ngày
            </Button>
          }
        />
      );
    }

    const colSpan = bulkMode ? 6 : 5;

    return (
      <Card className="overflow-hidden p-0 border border-border shadow-xs" inset={false}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-surface-muted/50 text-[10px] font-bold uppercase tracking-wider text-content-muted">
                {bulkMode && <th className="w-8 px-2.5 py-2" />}
                <th className="px-3 py-2">Video / Episode</th>
                <th className="px-3 py-2">Kênh đăng & Nền tảng</th>
                <th className="px-3 py-2">Trạng thái Upload & Thời gian</th>
                <th className="px-3 py-2">Series</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>

            {targetGroups.map((g) => {
              // Default open for today and upcoming dates, collapsed for older past dates
              const defaultOpen = g.isToday || g.isTomorrow || g.isFuture;
              const isOpen = dateGroupsOpen[g.dateKey] !== undefined ? dateGroupsOpen[g.dateKey] : defaultOpen;

              return (
                <tbody key={g.dateKey} className="border-b border-border last:border-0">
                  {/* Date Group Header Row */}
                  <tr className={`border-y border-border transition-colors ${
                    g.isToday
                      ? "bg-emerald-500/[0.08] hover:bg-emerald-500/[0.12] border-l-4 border-l-emerald-500"
                      : g.isTomorrow
                        ? "bg-sky-500/[0.06] hover:bg-sky-500/[0.10] border-l-4 border-l-sky-500"
                        : "bg-surface-muted/60 hover:bg-surface-muted/80"
                  }`}>
                    <td colSpan={colSpan} className="px-3 py-2.5">
                      <div className="flex items-center justify-between gap-3 flex-wrap">
                        {/* Left: Date title and badges */}
                        <button
                          type="button"
                          onClick={() => setDateGroupsOpen((p) => ({ ...p, [g.dateKey]: !isOpen }))}
                          className="flex items-center gap-2.5 text-left hover:opacity-85 transition-opacity min-w-0 flex-wrap"
                        >
                          <div className={`flex h-6 w-6 items-center justify-center rounded-lg shrink-0 ${
                            g.isToday
                              ? "bg-emerald-500/20 text-emerald-600 dark:text-emerald-400"
                              : g.isTomorrow
                                ? "bg-sky-500/20 text-sky-600 dark:text-sky-400"
                                : "bg-primary/15 text-primary"
                          }`}>
                            <CalendarIcon className="h-3.5 w-3.5" />
                          </div>

                          <span className="text-xs font-bold text-content">
                            {g.displayDate}
                          </span>

                          <span className={`rounded-full px-2 py-0.5 text-[9px] font-bold shrink-0 ${
                            g.isToday
                              ? "bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30"
                              : g.isTomorrow
                                ? "bg-sky-500/20 text-sky-700 dark:text-sky-300 border border-sky-500/30"
                                : "bg-surface text-content-muted border border-border"
                          }`}>
                            {g.dayBadge}
                          </span>

                          <span className="rounded-full bg-primary/10 border border-primary/20 px-2 py-0.5 text-[9px] font-bold text-primary shrink-0">
                            {g.totalCount} Video
                          </span>

                          {/* Status breakdown pills */}
                          <div className="flex items-center gap-2 text-[10px] font-semibold ml-1">
                            {g.doneCount > 0 && (
                              <span className="text-emerald-600 dark:text-emerald-400">✓ {g.doneCount} Đã xong</span>
                            )}
                            {g.pendingCount > 0 && (
                              <span className="text-amber-600 dark:text-amber-400">⏱ {g.pendingCount} Chờ đăng</span>
                            )}
                            {g.uploadingCount > 0 && (
                              <span className="text-sky-600 dark:text-sky-400 animate-pulse">⚡ {g.uploadingCount} Đang tải</span>
                            )}
                            {g.failedCount > 0 && (
                              <span className="text-rose-600 dark:text-rose-400">⚠ {g.failedCount} Lỗi</span>
                            )}
                          </div>
                        </button>

                        {/* Middle: Quota indicators per channel */}
                        <div className="flex items-center gap-1.5 flex-wrap">
                          {Object.values(g.channelMap).map((ch) => {
                            const isOverQuota = ch.total > 2;
                            const isExactQuota = ch.total === 2;

                            return (
                              <span
                                key={ch.channelName}
                                className={`rounded-md px-2 py-0.5 text-[9px] font-semibold border ${
                                  isOverQuota
                                    ? "bg-rose-500/10 text-rose-600 border-rose-500/30"
                                    : isExactQuota
                                      ? "bg-emerald-500/10 text-emerald-600 border-emerald-500/30"
                                      : "bg-surface text-content-muted border-border"
                                }`}
                                title={`${ch.channelName}: ${ch.done} đã xong, ${ch.pending} chờ đăng (Tổng ${ch.total})`}
                              >
                                {truncate(ch.channelName, 18)}: {ch.total}/2 video {isOverQuota ? "⚠️" : ""}
                              </span>
                            );
                          })}
                        </div>

                        {/* Right: Actions */}
                        <div className="flex items-center gap-1.5 ml-auto">
                          {g.failedCount > 0 && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => retryItemsFailed(g.items)}
                              title="Thử lại các video lỗi trong ngày này"
                              className="text-amber-600 font-semibold text-[11px] !py-0.5 !px-2"
                            >
                              <RefreshCw weight="bold" className="h-3 w-3" /> Thử lại ({g.failedCount})
                            </Button>
                          )}
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => deleteItemsGroup(g.items)}
                            title="Xóa tất cả video trong ngày này"
                            className="text-rose-500/80 hover:text-rose-600 text-[11px] !py-0.5 !px-1.5"
                          >
                            <Trash2 weight="bold" className="h-3 w-3" />
                          </Button>
                          <button
                            type="button"
                            onClick={() => setDateGroupsOpen((p) => ({ ...p, [g.dateKey]: !isOpen }))}
                            className="flex h-6 w-6 items-center justify-center rounded hover:bg-surface-muted transition-colors text-content-muted"
                          >
                            {isOpen ? <CaretUp weight="bold" className="h-3.5 w-3.5" /> : <CaretDown weight="bold" className="h-3.5 w-3.5" />}
                          </button>
                        </div>
                      </div>
                    </td>
                  </tr>

                  {/* Date Items Rows */}
                  {isOpen && g.items.map((e) => renderRow(e, true))}
                </tbody>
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
    <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className="flex flex-col h-full space-y-3 overflow-hidden">

      <div className="shrink-0 space-y-2.5">
        {/* ── Bento KPI Overview Cards (Quick Diagnosis & Status Breakdown) ── */}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {/* Card 1: Mới vào hôm nay */}
          <button
            type="button"
            onClick={() => setActiveTab(activeTab === "new_today" ? "" : "new_today")}
            className={`flex items-center justify-between rounded-xl border p-2.5 text-left transition-all cursor-pointer ${
              activeTab === "new_today"
                ? "border-emerald-500 bg-emerald-500/15 ring-2 ring-emerald-500/20 shadow-xs"
                : "border-border/80 bg-surface/70 hover:border-emerald-500/40 hover:bg-surface"
            }`}
          >
            <div className="flex flex-col">
              <span className="text-[10px] font-bold uppercase tracking-wider text-content-muted">Mới vào hôm nay</span>
              <span className="text-lg font-extrabold text-emerald-600 dark:text-emerald-400">{summary.newToday}</span>
              <span className="text-[9px] text-content-subtle">Vừa vào hàng chờ</span>
            </div>
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 text-sm font-bold shrink-0">
              ✨
            </div>
          </button>

          {/* Card 2: Chờ server tải lên */}
          <button
            type="button"
            onClick={() => setActiveTab(activeTab === "pending" ? "" : "pending")}
            className={`flex items-center justify-between rounded-xl border p-2.5 text-left transition-all cursor-pointer ${
              activeTab === "pending"
                ? "border-amber-500 bg-amber-500/15 ring-2 ring-amber-500/20 shadow-xs"
                : "border-border/80 bg-surface/70 hover:border-amber-500/40 hover:bg-surface"
            }`}
          >
            <div className="flex flex-col">
              <span className="text-[10px] font-bold uppercase tracking-wider text-content-muted">Chờ server tải lên</span>
              <span className="text-lg font-extrabold text-amber-600 dark:text-amber-400">{summary.pending}</span>
              <span className="text-[9px] text-content-subtle">Đang chờ giờ đăng</span>
            </div>
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-amber-500/10 text-amber-600 dark:text-amber-400 shrink-0">
              <Clock weight="bold" className="h-4 w-4" />
            </div>
          </button>

          {/* Card 3: Đã upload lên lịch */}
          <button
            type="button"
            onClick={() => setActiveTab(activeTab === "scheduled" ? "" : "scheduled")}
            className={`flex items-center justify-between rounded-xl border p-2.5 text-left transition-all cursor-pointer ${
              activeTab === "scheduled"
                ? "border-purple-500 bg-purple-500/15 ring-2 ring-purple-500/20 shadow-xs"
                : "border-border/80 bg-surface/70 hover:border-purple-500/40 hover:bg-surface"
            }`}
          >
            <div className="flex flex-col">
              <span className="text-[10px] font-bold uppercase tracking-wider text-content-muted">Đã upload lên lịch</span>
              <span className="text-lg font-extrabold text-purple-600 dark:text-purple-400">{summary.scheduled}</span>
              <span className="text-[9px] text-content-subtle">Nền tảng giữ, chờ chiếu</span>
            </div>
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-purple-500/10 text-purple-600 dark:text-purple-400 shrink-0">
              <UploadCloud weight="bold" className="h-4 w-4" />
            </div>
          </button>

          {/* Card 4: Lỗi tải lên */}
          <button
            type="button"
            onClick={() => setActiveTab(activeTab === "failed" ? "" : "failed")}
            className={`flex items-center justify-between rounded-xl border p-2.5 text-left transition-all cursor-pointer ${
              activeTab === "failed"
                ? "border-rose-500 bg-rose-500/15 ring-2 ring-rose-500/20 shadow-xs"
                : "border-border/80 bg-surface/70 hover:border-rose-500/40 hover:bg-surface"
            }`}
          >
            <div className="flex flex-col">
              <span className="text-[10px] font-bold uppercase tracking-wider text-content-muted">Lỗi cần xử lý</span>
              <span className="text-lg font-extrabold text-rose-600 dark:text-rose-400">{summary.failed}</span>
              <span className="text-[9px] text-content-subtle">{summary.failed > 0 ? "Bấm để xem và thử lại" : "Hoạt động tốt"}</span>
            </div>
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-rose-500/10 text-rose-600 dark:text-rose-400 shrink-0">
              <AlertCircle weight="bold" className="h-4 w-4" />
            </div>
          </button>
        </div>

        {/* ── Header Toolbar (Row 1: Status Tabs & Search) ── */}
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-bento border border-border/80 bg-surface/80 p-3 shadow-diffuse backdrop-blur">
          {/* Status Tabs */}
          <div className="flex flex-wrap items-center gap-1.5">
            {TAB_OPTIONS.map((t) => {
              const count =
                t.value === "" ? summary.totalAll :
                t.value === "new_today" ? summary.newToday :
                t.value === "scheduled" ? summary.scheduled :
                t.value === "published" ? summary.published :
                t.value === "pending" ? summary.pending :
                t.value === "uploading" ? summary.uploading :
                t.value === "failed" ? summary.failed :
                t.value === "cancelled" ? summary.cancelled :
                (stats[t.value] ?? 0);

              const isActive = activeTab === t.value;

              return (
                <button
                  key={t.value}
                  onClick={() => setActiveTab(isActive ? "" : t.value)}
                  className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-all ${
                    isActive
                      ? t.value === "new_today"
                        ? "border-emerald-500 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 shadow-xs"
                        : t.value === "scheduled"
                          ? "border-purple-500 bg-purple-500/15 text-purple-700 dark:text-purple-300 shadow-xs"
                          : "border-primary bg-primary/15 text-primary shadow-xs"
                      : "border-border/80 bg-surface text-content-muted hover:border-primary/40 hover:text-content"
                  }`}
                >
                  {t.label}
                  <span className={`rounded px-1.5 py-0.2 text-[9px] font-bold ${
                    isActive
                      ? "bg-primary/20 text-content"
                      : "bg-surface-muted text-content-muted"
                  }`}>
                    {count}
                  </span>
                </button>
              );
            })}
          </div>
          <div className="relative min-w-[200px] flex-1 sm:max-w-xs">
            <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
            <input type="text" value={search} onChange={(e) => setSearch(e.target.value)}
              placeholder="Tìm theo tiêu đề, job ID, kênh, series..."
              className="w-full rounded-xl border border-border bg-surface py-1.5 pl-9 pr-4 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
          </div>
        </div>

        {/* ── Sub-Toolbar (Row 2: View Mode Switcher + Controls) ── */}
        <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-border/70 bg-surface/60 px-3 py-2">
          {/* View Mode Switcher */}
          <div className="flex items-center gap-1 rounded-xl border border-border bg-surface-muted/40 p-0.5">
            <button
              type="button"
              onClick={() => setViewMode("date")}
              className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold transition-all ${
                viewMode === "date"
                  ? "bg-primary text-white shadow-xs"
                  : "text-content-muted hover:text-content hover:bg-surface"
              }`}
            >
              <CalendarIcon className="h-3.5 w-3.5" />
              Lịch theo ngày
            </button>
            <button
              type="button"
              onClick={() => setViewMode("series")}
              className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold transition-all ${
                viewMode === "series"
                  ? "bg-primary text-white shadow-xs"
                  : "text-content-muted hover:text-content hover:bg-surface"
              }`}
            >
              <Folder weight="bold" className="h-3.5 w-3.5" />
              Theo Series
            </button>
            <button
              type="button"
              onClick={() => setViewMode("flat")}
              className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-bold transition-all ${
                viewMode === "flat"
                  ? "bg-primary text-white shadow-xs"
                  : "text-content-muted hover:text-content hover:bg-surface"
              }`}
            >
              <Film weight="bold" className="h-3.5 w-3.5" />
              Danh sách phẳng
            </button>
          </div>

          {/* Action Buttons */}
          <div className="flex items-center gap-2">
            <Button
              variant={bulkMode ? "primary" : "secondary"}
              size="sm"
              onClick={() => {
                setBulkMode(!bulkMode);
                if (bulkMode) setSelected(new Set());
              }}
              className="text-xs font-semibold"
            >
              <CheckSquare weight="bold" className="h-3.5 w-3.5" />
              {bulkMode ? "Tắt chọn nhiều" : "Chọn nhiều"}
            </Button>

            <Button
              variant={showFilters ? "primary" : "secondary"}
              size="sm"
              onClick={() => setShowFilters(!showFilters)}
              className="text-xs font-semibold relative"
            >
              <Filter weight="bold" className="h-3.5 w-3.5" />
              Bộ lọc
              {(platformFilter || channelFilter || seriesFilter) && (
                <span className="h-2 w-2 rounded-full bg-amber-500 absolute -top-0.5 -right-0.5" />
              )}
            </Button>

            <Button
              variant="ghost"
              size="sm"
              onClick={fetchAll}
              disabled={loading}
              className="text-xs font-semibold text-content-muted hover:text-content"
              title="Làm mới hàng đợi"
            >
              <RefreshCw weight="bold" className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              Làm mới
            </Button>
          </div>
        </div>

        {/* ── Bulk Action Floating/Docked Bar ── */}
        {selected.size > 0 && (
          <motion.div
            initial={{ opacity: 0, y: -4 }}
            animate={{ opacity: 1, y: 0 }}
            className="flex items-center justify-between gap-3 rounded-xl border border-primary/30 bg-primary/10 px-4 py-2 text-xs font-semibold text-primary shadow-sm"
          >
            <div className="flex items-center gap-2">
              <span>Đã chọn <strong className="text-content font-bold">{selected.size}</strong> video</span>
              <Button variant="ghost" size="sm" onClick={selectAll} className="text-[11px] !py-0.5">
                Chọn tất cả ({filteredEntries.length})
              </Button>
              <Button variant="ghost" size="sm" onClick={clearSelection} className="text-[11px] !py-0.5 text-content-muted">
                Bỏ chọn
              </Button>
            </div>
            <div className="flex items-center gap-2">
              <Button variant="secondary" size="sm" onClick={bulkRetry} className="text-amber-600 font-bold text-xs">
                <RefreshCw weight="bold" className="h-3.5 w-3.5" /> Thử lại lỗi
              </Button>
              <Button variant="danger" size="sm" onClick={() => setConfirmBulkDelete(true)} className="text-xs font-bold">
                <Trash2 weight="bold" className="h-3.5 w-3.5" /> Xóa ({selected.size})
              </Button>
            </div>
          </motion.div>
        )}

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
                      placeholder="Tìm theo series_key…" className="w-full rounded-lg border border-border bg-surface px-2.5 py-1.5 text-xs font-medium text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                  </div>
                  <div className="flex items-end pb-1">
                    <Button variant="secondary" size="sm" onClick={() => { setPlatformFilter(""); setChannelFilter(null); setSeriesFilter(null); }} className="text-xs font-semibold">
                      Xóa bộ lọc
                    </Button>
                  </div>
                </div>
              </Card>
            </motion.div>
          )}
        </AnimatePresence>

        {/* ── Date Timeline Strip (Rendered when in Date View) ── */}
        {viewMode === "date" && renderDateTimelineStrip()}
      </div>

      {/* ── Data Display (Scrollable Container) ── */}
      <div className="flex-1 min-h-0 overflow-auto rounded-xl">
        {filteredEntries.length === 0 ? (
          <EmptyState
            icon={activeTab === "new_today" ? CheckCircle2 : UploadCloud}
            title={
              activeTab === "new_today"
                ? "Chưa có video mới vào hàng chờ hôm nay"
                : activeTab === "scheduled"
                  ? "Chưa có video nào đã upload lên lịch"
                  : activeTab === "pending"
                    ? "Hiện không có video chờ server upload"
                    : "Không tìm thấy video trong hàng đợi"
            }
            description={
              activeTab === "new_today"
                ? "Hôm nay chưa có video mới hoàn thành render vào hàng đợi. Bạn có thể xem các video đang chờ tải lên hoặc đã lên lịch."
                : activeTab === "scheduled"
                  ? "Chưa có video nào trong trạng thái hoàn tất upload hẹn giờ công chiếu."
                  : "Hàng đợi đăng video hiện đang trống hoặc không có mục nào khớp bộ lọc."
            }
            action={
              <div className="flex items-center gap-2">
                {activeTab && (
                  <Button variant="secondary" size="sm" onClick={() => setActiveTab("")}>
                    Xem tất cả ({summary.totalAll})
                  </Button>
                )}
                <Button variant="primary" size="sm" onClick={fetchAll}>
                  <RefreshCw weight="bold" className="h-3.5 w-3.5" /> Làm mới
                </Button>
              </div>
            }
          />
        ) : viewMode === "date" ? (
          renderDateGroupedTable()
        ) : viewMode === "series" ? (
          renderGroupedTable()
        ) : (
          renderTable(paginatedEntries, true)
        )}
      </div>

      {/* ── Pagination (Flat view only) ── */}
      {viewMode === "flat" && totalPages > 1 && (
        <div className="shrink-0 flex items-center justify-between gap-4 pt-1">
          <div className="flex items-center gap-2">
            <span className="text-xs font-semibold text-content-muted">Số hàng mỗi trang:</span>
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
              <Button variant="ghost" size="sm" disabled={page <= 0} onClick={() => setPage(page - 1)}>Trước</Button>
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
              <Button variant="ghost" size="sm" disabled={page >= totalPages - 1} onClick={() => setPage(page + 1)}>Sau</Button>
            </div>
          </div>
        </div>
      )}

      {/* ── Confirm Bulk Delete Modal ── */}
      {confirmBulkDelete && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-xs p-4">
          <Card inset className="w-full max-w-md space-y-4 border-rose-500/30 shadow-xl bg-surface">
            <CardTitle className="text-base font-bold text-rose-600 dark:text-rose-400">Xác nhận xóa hàng đợi</CardTitle>
            <p className="text-xs text-content leading-relaxed">
              Bạn có chắc chắn muốn xóa <strong className="font-bold text-rose-600">{selected.size}</strong> video đã chọn khỏi hàng đợi upload không?
            </p>
            <div className="flex items-center justify-end gap-2 pt-2 border-t border-border">
              <Button variant="secondary" size="sm" onClick={() => setConfirmBulkDelete(false)}>
                Hủy bỏ
              </Button>
              <Button variant="danger" size="sm" onClick={bulkDelete}>
                Xác nhận xóa ({selected.size})
              </Button>
            </div>
          </Card>
        </div>
      )}

      {/* ── Requeue Modal ── */}
      {requeueJobId && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-xs p-4">
          <Card inset className="w-full max-w-lg space-y-4 border-border shadow-xl">
            <CardTitle className="text-base font-bold">Requeue sang kênh khác</CardTitle>
            <p className="text-xs text-content-muted">
              Chọn kênh đích để đăng lại video cho job <span className="font-mono font-semibold text-content">{requeueJobId.slice(0, 14)}…</span>
            </p>
            {uploadProfiles.length === 0 ? (
              <p className="text-sm text-content-muted">Chưa có cấu hình kênh nào.</p>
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
                      {!hasTarget && <span className="text-[10px] text-amber-600 dark:text-amber-400 font-semibold">Chưa cấu hình trang đích</span>}
                    </button>
                  );
                })}
              </div>
            )}
            <div className="flex items-center justify-end gap-2 pt-2 border-t border-border">
              <Button variant="secondary" size="sm" onClick={() => { setRequeueJobId(null); setSelectedChannels([]); }} disabled={requeuing}>
                Hủy bỏ
              </Button>
              <Button variant="primary" size="sm" onClick={handleRequeue}
                disabled={selectedChannels.length === 0 || requeuing}>
                {requeuing ? (
                  <><RefreshCw weight="bold" className="h-3.5 w-3.5 animate-spin" /> Đang chuyển…</>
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
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-content hover:bg-surface-muted transition-colors">Sao chép Job ID</button>
            <button onClick={() => copyToClipboard(contextMenu.entry.channel_id ?? "", "Channel ID")}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-content hover:bg-surface-muted transition-colors">Sao chép Channel ID</button>
            <button onClick={() => copyToClipboard(contextMenu.entry.source_url ?? "", "Source URL")}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-content hover:bg-surface-muted transition-colors">Sao chép Source URL</button>
            <div className="my-1 border-t border-border" />
            <button onClick={() => { handleOpen(contextMenu.entry.channel_id!, contextMenu.entry.job_id!); setContextMenu(null); }}
              className="w-full px-3.5 py-2 text-left text-xs font-semibold text-primary hover:bg-primary/10 transition-colors">Mở xem video</button>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}

export default UploadQueuePage;
