import { useState, useEffect, useCallback, useMemo, useRef, Fragment } from "react";
import { useSearchParams, Link } from "react-router-dom";
import { motion, AnimatePresence } from "framer-motion";
import {
  Card, CardTitle, Button, SkeletonTable, EmptyState,
} from "../components/ui";
import { PlatformIcon } from "../components/ui/PlatformIcon";
import { getLanguageFlag } from "../lib/utils";
import {
  UploadCloud, RefreshCw, ExternalLink, Trash2,
  Search, X, CheckSquare, Filter, CaretDown, CaretUp,
  Folder, Clock, Film, CheckCircle2, AlertCircle,
  LoaderCircle, Plus,
} from "../lib/icons";
import {
  getUploadQueue, getQueueStats, getUploadProfiles,
  retryUpload, uploadNow, cancelUpload, deleteUpload, requeueUpload,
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
  isLocal: boolean;
  isCloud: boolean;
  isPublic: boolean;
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

function normalizeForDisplay(raw: string): string {
  const map: Record<string, string> = {
    queued: "pending", uploading: "uploading", uploaded: "done",
    done: "done", error: "failed", cancelled: "cancelled",
  };
  return map[raw] ?? raw;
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

/* Extract date key YYYY-MM-DD in Vietnam timezone (Default to created_at: when video done processing and entered queue) */
function getEntryDateKey(e: QueueEntry, mode: DateGroupingMode = "created"): string {
  const raw = mode === "schedule" ? (e.scheduled_time || e.uploaded_at || e.created_at) : e.created_at;
  return getVietnamCalendarDay(raw);
}

/* Parse dateKey into human-friendly Vietnamese label for done processing date */
function formatDateGroupDetails(dateKey: string, nowVN: string, mode: DateGroupingMode = "created") {
  if (dateKey === "no_date") {
    return {
      displayDate: "Không rõ ngày hoàn thành",
      dayBadge: "Không rõ ngày",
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
    if (isToday) dayBadge = "Hôm nay";
    else if (diffDays === -1) dayBadge = "Hôm qua";
    else if (isPast) dayBadge = `${Math.abs(diffDays)} ngày trước`;
    else if (isTomorrow) dayBadge = "Ngày mai";
    else dayBadge = "Tương lai";

    const displayDate = `Hoàn thành: ${weekdayFmt}, ${dayStr}`;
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

  const channelProfileMap = useMemo(() => {
    const map: Record<string, UploadProfile> = {};
    for (const p of uploadProfiles) {
      if (p.id) map[p.id] = p;
    }
    return map;
  }, [uploadProfiles]);

  const getChannelLangInfo = useCallback((channelId?: string, channelName?: string, sourcePath?: string) => {
    if (channelId && channelProfileMap[channelId]?.language) {
      return getLanguageFlag(channelProfileMap[channelId].language);
    }
    if (sourcePath) {
      const match = sourcePath.match(/_([a-z]{2})\.(mp4|mkv)$/i);
      if (match) {
        return getLanguageFlag(match[1]);
      }
    }
    const nameLower = (channelName || "").toLowerCase();
    if (nameLower.includes("thái") || nameLower.includes("thai") || nameLower.includes("thailan")) {
      return getLanguageFlag("th");
    }
    if (nameLower.includes("khmer") || nameLower.includes("campuchia") || nameLower.includes("cambodia") || nameLower.includes("bili")) {
      return getLanguageFlag("km");
    }
    if (nameLower.includes("trung") || nameLower.includes("china")) {
      return getLanguageFlag("zh");
    }
    return getLanguageFlag("vi");
  }, [channelProfileMap]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const [searchParams] = useSearchParams();
  const initialTab = searchParams.get("tab");

  /* Filters: All (""), Local ("local"), Cloud ("cloud"), Public ("public") */
  const [activeTab, setActiveTab] = useState<string>(() => {
    if (initialTab === "local" || initialTab === "pending") return "local";
    if (initialTab === "cloud" || initialTab === "scheduled") return "cloud";
    if (initialTab === "public" || initialTab === "published" || initialTab === "done") return "public";
    return "";
  });

  useEffect(() => {
    const tabParam = searchParams.get("tab");
    if (tabParam !== null) {
      if (tabParam === "local" || tabParam === "pending") setActiveTab("local");
      else if (tabParam === "cloud" || tabParam === "scheduled") setActiveTab("cloud");
      else if (tabParam === "public" || tabParam === "published" || tabParam === "done") setActiveTab("public");
      else setActiveTab("");
    }
  }, [searchParams]);

  const [search, setSearch] = useState("");
  const [platformFilter, setPlatformFilter] = useState("");
  const [channelFilter, setChannelFilter] = useState<string | null>(null);
  const [seriesFilter, setSeriesFilter] = useState<string | null>(null);
  const [showFilters, setShowFilters] = useState(false);
  const [showMoreStatus, setShowMoreStatus] = useState(false);

  /* View Mode: Done Date (default), Series Grouped, Flat List */
  const [viewMode, setViewMode] = useState<ViewMode>("date");
  const dateGroupingMode: DateGroupingMode = "created"; // created_at = processing done, entered upload queue.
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
      const nowMs = Date.now();
      setEntries(
        raw.map((e) => {
          const normStatus = normalizeForDisplay(e.queue_status ?? "unknown");
          const createdDay = getVietnamCalendarDay(e.created_at);
          const isCreatedToday = createdDay === todayVN;
          const schedTimeMs = e.scheduled_time ? new Date(e.scheduled_time).getTime() : 0;
          const isSchedFuture = schedTimeMs > nowMs;

          // Local: file on server local waiting to upload
          const isLocal = normStatus === "pending" || normStatus === "uploading";

          // Cloud: uploaded to platform (done), waiting for future broadcast schedule
          const isCloud = normStatus === "done" && Boolean(
            e.scheduled_time || (e.upload_result && typeof e.upload_result === "object" && (e.upload_result as any).status === "scheduled")
          ) && isSchedFuture;

          // Public: uploaded (done) and either direct broadcast or scheduled time has passed
          const isPublic = normStatus === "done" && !isCloud;

          const isScheduledCloud = normStatus === "done" && isCloud;
          const isPendingServer = normStatus === "pending";
          const isDirectPublished = normStatus === "done" && !isCloud;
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
            isLocal,
            isCloud,
            isPublic,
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
    if (activeTab === "local") {
      f = f.filter((e) => e.isLocal);
    } else if (activeTab === "cloud") {
      f = f.filter((e) => e.isCloud);
    } else if (activeTab === "public") {
      f = f.filter((e) => e.isPublic);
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
    // Sort flat entries: most recently completed / created first
    return [...f].sort((a, b) => {
      const timeA = a.uploaded_at || a.uploading_started_at || a.failed_at || a.created_at || "";
      const timeB = b.uploaded_at || b.uploading_started_at || b.failed_at || b.created_at || "";
      return timeB.localeCompare(timeA);
    });
  }, [entries, activeTab, channelFilter, seriesFilter, viewMode, selectedDateFilter, dateGroupingMode]);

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
    }).map((e) => {
      const lang = getChannelLangInfo(e.channel_id, e.channel_name, (e as any).source_video_path || e.video_path);
      const name = e.channel_name || e.channel_id || "?";
      return { label: `${lang.flag} ${name}`, value: e.channel_name || e.channel_id || "" };
    });
  }, [entries, getChannelLangInfo]);

  const summary = useMemo(() => {
    let local = 0;
    let cloud = 0;
    let publicCount = 0;
    let failed = 0;

    for (const e of entries) {
      if (e.isLocal) local++;
      if (e.isCloud) cloud++;
      if (e.isPublic) publicCount++;
      if (e.isFailed) failed++;
    }

    const totalAll = entries.length;
    return { totalAll, local, cloud, publicCount, failed };
  }, [entries]);

  const isAuthErrorEntry = useCallback((e: QueueEntry) => {
    const norm = (e as any).normalizedStatus || e.status;
    if (norm === "done") return false;
    if (e.channel_id && channelProfileMap[e.channel_id]) {
      const p = channelProfileMap[e.channel_id];
      if (p.login_required === false && p.cookies_valid === true) {
        return false;
      }
    }
    const err = `${e.last_error || ""} ${e.upload_error || ""} ${typeof e.upload_result === "object" && e.upload_result ? (e.upload_result as any).error || "" : ""}`.toLowerCase();
    return (
      err.includes("not logged in") ||
      err.includes("requires login") ||
      err.includes("is not available or account is not logged in") ||
      err.includes("browser profile is not upload-ready")
    );
  }, [channelProfileMap]);

  const authFailedEntries = useMemo(() => entries.filter(isAuthErrorEntry), [entries, isAuthErrorEntry]);
  const authFailedCount = authFailedEntries.length;
  const authFailedChannelNames = useMemo(() => {
    const names = new Set<string>();
    for (const e of authFailedEntries) {
      names.add(e.channel_name || e.channel_id || "Kênh");
    }
    return Array.from(names);
  }, [authFailedEntries]);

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

    // Note: compute across entries matching channel & series, but not selectedDateFilter
    let baseList = entries;
    if (activeTab === "local") {
      baseList = baseList.filter((e) => e.isLocal);
    } else if (activeTab === "cloud") {
      baseList = baseList.filter((e) => e.isCloud);
    } else if (activeTab === "public") {
      baseList = baseList.filter((e) => e.isPublic);
    }

    if (channelFilter) {
      baseList = baseList.filter((e) => (e.channel_name || e.channel_id) === channelFilter);
    }
    if (seriesFilter) {
      baseList = baseList.filter((e) => e.series_key === seriesFilter);
    }

    for (const e of baseList) {
      const k = getEntryDateKey(e, dateGroupingMode);
      if (!map.has(k)) map.set(k, []);
      map.get(k)!.push(e);
    }

    // Sort items within each date: latest first for completed/uploaded, chronological for upcoming schedules
    for (const items of map.values()) {
      items.sort((a, b) => {
        if (dateGroupingMode === "created" || activeTab === "done" || activeTab === "published" || activeTab === "scheduled") {
          const timeA = a.uploaded_at || a.uploading_started_at || a.created_at || a.scheduled_time || "";
          const timeB = b.uploaded_at || b.uploading_started_at || b.created_at || b.scheduled_time || "";
          return timeB.localeCompare(timeA);
        }
        const timeA = a.scheduled_time || a.uploaded_at || a.created_at || "";
        const timeB = b.scheduled_time || b.uploaded_at || b.created_at || "";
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

    // Show only today and previous done dates, newest first. Future dates are irrelevant here.
    const history = result
      .filter((g) => !g.isFuture && g.dateKey !== "no_date")
      .sort((a, b) => b.dateKey.localeCompare(a.dateKey));

    const noDate = result.filter((g) => g.dateKey === "no_date");

    return {
      all: history,
      upcoming: [],
      past: history,
      noDate,
      timelineDates: history,
    };
  }, [entries, activeTab, channelFilter, seriesFilter, dateGroupingMode]);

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

  /* ── Context menu & dropdown dismissal ── */
  useEffect(() => {
    const handler = () => {
      setContextMenu(null);
      setShowMoreStatus(false);
    };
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
    const publishedUrl = entry.uploaded_video_url || (entry as any).published_url || (entry.upload_result && typeof entry.upload_result === "object" ? (entry.upload_result as any).url : undefined);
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

  function renderDetailRow(entry: EnrichedEntry) {
    const detailColSpan = (bulkMode ? 1 : 0) + 4;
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
                <span className="font-mono text-content select-all font-medium flex items-center gap-1.5">
                  <span>{getChannelLangInfo(entry.channel_id, entry.channel_name, (entry as any).source_video_path || entry.video_path).flag}</span>
                  <span>{entry.channel_id}</span>
                </span>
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

  function renderRow(entry: EnrichedEntry) {
    const rowId = `${entry.channel_id}-${entry.job_id}`;
    const isSelected = selected.has(entry.job_id ?? "");
    const isExpanded = expandedRow === rowId;
    const statusStyle = getQueueStatusStyle(entry);
    const isNextUp = Boolean(entry.job_id && nextUpJobIds.has(entry.job_id));
    const isAuthErr = isAuthErrorEntry(entry);
    const langInfo = getChannelLangInfo(entry.channel_id, entry.channel_name, (entry as any).source_video_path || entry.video_path);

    return (
      <Fragment key={rowId}>
        <tr className={`border-b border-border transition-all duration-150 last:border-0 group ${statusStyle.row} ${
          isSelected ? "bg-primary/10" : ""
        } ${isNextUp ? "bg-amber-500/[0.05] dark:bg-amber-500/[0.08]" : ""} ${
          isAuthErr ? "bg-rose-500/[0.06] dark:bg-rose-500/[0.1] border-rose-500/30" : ""
        }`}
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
                  {isAuthErr && (
                    <span className="shrink-0 bg-rose-600 text-white px-1.5 py-0.5 rounded text-[9px] font-bold shadow-xs animate-pulse">
                      🚨 MẤT LOGIN
                    </span>
                  )}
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
                <div className="flex items-center gap-1.5 mt-0.5 flex-wrap">
                  <span className="font-mono text-[9px] text-content-muted font-medium bg-surface-muted px-1 py-0.2 rounded">
                    {entry.job_id ? entry.job_id.slice(0, 10) + "…" : "-"}
                  </span>
                  {entry.series_key && (
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        setSeriesFilter(seriesFilter === entry.series_key ? null : entry.series_key!);
                      }}
                      className={`rounded px-1.5 py-0.2 text-[9px] font-semibold transition-all max-w-[150px] truncate cursor-pointer ${
                        seriesFilter === entry.series_key
                          ? "bg-primary/25 text-primary border border-primary/40 font-bold"
                          : "bg-primary/10 text-primary hover:bg-primary/20 border border-primary/20"
                      }`}
                      title={`Lọc theo Series: ${entry.series_key}`}
                    >
                      📁 {entry.series_key}
                    </button>
                  )}
                </div>
              </div>
            </div>
          </td>
          {/* Channel */}
          <td className="px-3 py-2">
            <div className="flex items-center gap-1.5 max-w-[170px]">
              <span className="text-sm select-none shrink-0" title={`${langInfo.name} (${langInfo.code})`}>
                {langInfo.flag}
              </span>
              <PlatformIcon platform={entry.platform ?? ""} size="sm" />
              <span className="truncate text-xs font-semibold text-content" title={entry.channel_name || entry.channel_id}>
                {entry.channel_name && entry.channel_name !== entry.channel_id
                  ? entry.channel_name
                  : entry.channel_id ?? "-"}
              </span>
            </div>
            {entry.scheduled_time && (
              <span className="mt-0.5 block text-[10px] font-medium text-amber-600 dark:text-amber-400">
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

              {/* Timestamps breakdown */}
              <div className="flex flex-col gap-0.5 text-[9px] text-content-muted mt-0.5">
                {entry.uploaded_at && (
                  <span className="text-emerald-600 dark:text-emerald-400 flex items-center gap-1">
                    ✓ Gửi Cloud: {formatDateTime(entry.uploaded_at).time} ({formatDateTime(entry.uploaded_at).date})
                  </span>
                )}
                {entry.created_at && (
                  <span className="text-content-subtle flex items-center gap-1">
                    📥 Vào queue: {formatDateTime(entry.created_at).time} ({formatDateTime(entry.created_at).date})
                  </span>
                )}
              </div>
            </div>
          </td>
          {/* Actions */}
          <td className="px-3 py-2 text-right">{renderActions(entry)}</td>
        </tr>
        {isExpanded && renderDetailRow(entry)}
      </Fragment>
    );
  }

  function renderTable(items: EnrichedEntry[]) {
    return (
      <Card className="overflow-hidden p-0 border border-border shadow-xs" inset={false}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-surface-muted/50 text-[10px] font-bold uppercase tracking-wider text-content-muted">
                {bulkMode && <th className="w-8 px-2.5 py-2" />}
                <th className="px-3 py-2">Video / Tập & Series</th>
                <th className="px-3 py-2">Kênh đăng & Lịch chiếu</th>
                <th className="px-3 py-2">Trạng thái Upload</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {items.map((e) => renderRow(e))}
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
                <th className="px-3 py-2">Video / Tập</th>
                <th className="px-3 py-2">Kênh đăng & Lịch chiếu</th>
                <th className="px-3 py-2">Trạng thái Upload</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>
            {groups.noSeries.length > 0 && (
              <tbody className="border-b border-border last:border-0">
                {groups.noSeries.map((e) => renderRow(e))}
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
                  {isOpen && g.items.map((e) => renderRow(e))}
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
    return (
      <div className="flex items-center gap-2 rounded-xl border border-border/70 bg-surface/60 px-2.5 py-1.5 backdrop-blur-xs">
        {/* Title */}
        <div className="flex shrink-0 items-center gap-1.5 text-xs font-bold text-content-muted pl-1">
          <CalendarIcon className="h-3.5 w-3.5 text-primary" />
          <span className="text-[11px] font-semibold text-content-muted">Video done:</span>
        </div>

        {/* Clear filter indicator if active */}
        {selectedDateFilter && (
          <button
            type="button"
            onClick={() => setSelectedDateFilter(null)}
            className="inline-flex shrink-0 items-center gap-1 rounded-md bg-primary/15 border border-primary/30 px-2 py-0.5 text-[11px] font-bold text-primary hover:bg-primary/25 transition-colors cursor-pointer"
            title="Bỏ lọc ngày này"
          >
            {selectedDateFilter} <X className="h-3 w-3" />
          </button>
        )}

        <div className="h-4 w-px bg-border shrink-0" />

        {/* Scrollable Day Pills */}
        <div className="flex items-center gap-1.5 overflow-x-auto pb-0.5 pt-0.5 no-scrollbar flex-1">
          {dateGroups.timelineDates.map((g) => {
            const isSelected = selectedDateFilter === g.dateKey;
            const isToday = g.isToday;
            const isTomorrow = g.isTomorrow;

            return (
              <button
                key={g.dateKey}
                type="button"
                onClick={() => setSelectedDateFilter(isSelected ? null : g.dateKey)}
                className={`flex shrink-0 items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-all cursor-pointer ${
                  isSelected
                    ? "border-primary bg-primary/15 text-primary ring-2 ring-primary/20 shadow-xs"
                    : isToday
                      ? "border-emerald-500/40 bg-emerald-500/[0.08] text-emerald-700 dark:text-emerald-300 hover:border-emerald-500"
                      : isTomorrow
                        ? "border-sky-500/30 bg-sky-500/[0.06] text-sky-700 dark:text-sky-300 hover:border-sky-500"
                        : "border-border bg-surface text-content-muted hover:border-primary/40 hover:text-content"
                }`}
              >
                <span className="text-[11px] font-bold">
                  {isToday ? "Hôm nay" : (g.dayBadge || "Ngày")}
                </span>
                <span className="text-[10px] text-content-subtle font-mono">
                  {g.dateKey === "no_date" ? "—" : `${g.dateKey.split("-")[2]}/${g.dateKey.split("-")[1]}`}
                </span>
                <span
                  className="rounded bg-primary/15 px-1 text-[10px] font-bold text-primary"
                  title={`${g.totalCount} video xử lý xong và được đưa vào Upload Queue`}
                >
                  ✓{g.totalCount}
                </span>
              </button>
            );
          })}
        </div>
      </div>
    );
  }

  /* ── Processing-Done Date Grouped Table ── */
  function renderDateGroupedTable() {
    let targetGroups: DateGroupInfo[] = [];

    if (selectedDateFilter) {
      targetGroups = dateGroups.all.filter((g) => g.dateKey === selectedDateFilter);
    } else if (dateTimelineTab === "upcoming") {
      targetGroups = dateGroups.upcoming;
    } else if (dateTimelineTab === "history") {
      targetGroups = dateGroups.past;
    } else {
      // Default: processing-done history, newest day first.
      targetGroups = [...dateGroups.timelineDates, ...dateGroups.noDate];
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

    const colSpan = bulkMode ? 5 : 4;

    return (
      <Card className="overflow-hidden p-0 border border-border shadow-xs" inset={false}>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-border bg-surface-muted/50 text-[10px] font-bold uppercase tracking-wider text-content-muted">
                {bulkMode && <th className="w-8 px-2.5 py-2" />}
                <th className="px-3 py-2">Video / Tập & Series</th>
                <th className="px-3 py-2">Kênh đăng & Lịch chiếu</th>
                <th className="px-3 py-2">Trạng thái Upload</th>
                <th className="px-3 py-2 text-right">Actions</th>
              </tr>
            </thead>

            {targetGroups.map((g, groupIndex) => {
              // Keep today and the newest available done-day open; older history stays compact.
              const defaultOpen = g.isToday || groupIndex === 0;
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
                            const chLang = getChannelLangInfo(undefined, ch.channelName);

                            return (
                              <span
                                key={ch.channelName}
                                className={`rounded-md px-2 py-0.5 text-[9px] font-semibold border flex items-center gap-1 ${
                                  isOverQuota
                                    ? "bg-rose-500/10 text-rose-600 border-rose-500/30"
                                    : isExactQuota
                                      ? "bg-emerald-500/10 text-emerald-600 border-emerald-500/30"
                                      : "bg-surface text-content-muted border-border"
                                }`}
                                title={`${ch.channelName}: ${ch.done} đã xong, ${ch.pending} chờ đăng (Tổng ${ch.total})`}
                              >
                                <span>{chLang.flag}</span>
                                <span>{truncate(ch.channelName, 18)}: {ch.total}/2 video {isOverQuota ? "⚠️" : ""}</span>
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
                  {isOpen && g.items.map((e) => renderRow(e))}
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

      <div className="shrink-0 space-y-2">
        {/* ── Unified Clean Toolbar (Single row ~38px) ── */}
        <div className="flex items-center justify-between gap-2 rounded-xl border border-border/80 bg-surface/80 px-3 py-1.5 shadow-xs backdrop-blur">
          {/* Left: 4 Filter Buttons (Tất cả, Local, Cloud, Đã public) */}
          <div className="flex items-center gap-1.5 flex-wrap">
            {/* Tất cả */}
            <button
              type="button"
              onClick={() => setActiveTab("")}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-all cursor-pointer ${
                activeTab === ""
                  ? "border-primary bg-primary/15 text-primary shadow-xs"
                  : "border-border/80 bg-surface text-content-muted hover:border-primary/40 hover:text-content"
              }`}
            >
              Tất cả
              <span className={`rounded px-1.5 py-0.2 text-[9px] font-bold ${
                activeTab === "" ? "bg-primary/20 text-content" : "bg-surface-muted text-content-muted"
              }`}>
                {summary.totalAll}
              </span>
            </button>

            {/* Local */}
            <button
              type="button"
              onClick={() => setActiveTab(activeTab === "local" ? "" : "local")}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-all cursor-pointer ${
                activeTab === "local"
                  ? "border-amber-500 bg-amber-500/15 text-amber-700 dark:text-amber-300 shadow-xs"
                  : "border-border/80 bg-surface text-content-muted hover:border-amber-500/40 hover:text-content"
              }`}
              title="File trên server local, chờ upload"
            >
              💻 Local
              <span className={`rounded px-1.5 py-0.2 text-[9px] font-bold ${
                activeTab === "local" ? "bg-amber-500/20 text-amber-800 dark:text-amber-200" : "bg-surface-muted text-content-muted"
              }`}>
                {summary.local}
              </span>
            </button>

            {/* Cloud */}
            <button
              type="button"
              onClick={() => setActiveTab(activeTab === "cloud" ? "" : "cloud")}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-all cursor-pointer ${
                activeTab === "cloud"
                  ? "border-purple-500 bg-purple-500/15 text-purple-700 dark:text-purple-300 shadow-xs"
                  : "border-border/80 bg-surface text-content-muted hover:border-purple-500/40 hover:text-content"
              }`}
              title="Đã upload lên kênh/platform, đang hẹn giờ chiếu"
            >
              ☁️ Cloud
              <span className={`rounded px-1.5 py-0.2 text-[9px] font-bold ${
                activeTab === "cloud" ? "bg-purple-500/20 text-purple-800 dark:text-purple-200" : "bg-surface-muted text-content-muted"
              }`}>
                {summary.cloud}
              </span>
            </button>

            {/* Đã public */}
            <button
              type="button"
              onClick={() => setActiveTab(activeTab === "public" ? "" : "public")}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-semibold transition-all cursor-pointer ${
                activeTab === "public"
                  ? "border-emerald-500 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 shadow-xs"
                  : "border-border/80 bg-surface text-content-muted hover:border-emerald-500/40 hover:text-content"
              }`}
              title="Đã phát sóng / công chiếu trên kênh"
            >
              ✅ Đã public
              <span className={`rounded px-1.5 py-0.2 text-[9px] font-bold ${
                activeTab === "public" ? "bg-emerald-500/20 text-emerald-800 dark:text-emerald-200" : "bg-surface-muted text-content-muted"
              }`}>
                {summary.publicCount}
              </span>
            </button>

            {/* Active Series Filter Chip */}
            {seriesFilter && (
              <span className="inline-flex items-center gap-1.5 rounded-lg border border-primary/30 bg-primary/10 px-2 py-0.5 text-xs font-semibold text-primary">
                <span>📁 {seriesFilter}</span>
                <button
                  type="button"
                  onClick={() => setSeriesFilter(null)}
                  className="hover:text-rose-500 cursor-pointer"
                  title="Bỏ lọc series"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            )}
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

        {/* ── Auth Failure Alert ── */}
        {authFailedCount > 0 && (
          <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 rounded-xl border-2 border-rose-500/50 bg-rose-500/10 p-3 text-xs text-rose-800 dark:text-rose-200 shadow-xs">
            <div className="flex items-center gap-2 overflow-hidden">
              <span className="flex h-2 w-2 rounded-full bg-rose-500 animate-ping shrink-0" />
              <span className="font-bold text-rose-700 dark:text-rose-300">
                ⚠️ Có {authFailedCount} video bị hoãn upload do kênh mất login:
              </span>
              <span className="truncate opacity-90 font-medium">
                {authFailedChannelNames.join(", ")}
              </span>
            </div>
            <Link
              to="/browser-identities"
              className="flex shrink-0 items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-1.5 text-xs font-semibold text-white shadow-xs hover:bg-rose-700 transition-all"
            >
              <span>Mở Browser IDs đăng nhập lại</span>
              <span>→</span>
            </Link>
          </div>
        )}

        {/* ── Date Timeline Strip (Rendered when in Date View) ── */}
        {viewMode === "date" && renderDateTimelineStrip()}
      </div>

      {/* ── Data Display (Scrollable Container) ── */}
      <div className="flex-1 min-h-0 overflow-auto rounded-xl">
        {filteredEntries.length === 0 ? (
          <EmptyState
            icon={activeTab === "public" ? CheckCircle2 : UploadCloud}
            title={
              activeTab === "local"
                ? "Không có video nào đang chờ upload ở local"
                : activeTab === "cloud"
                  ? "Không có video nào đang hẹn giờ trên cloud"
                  : activeTab === "public"
                    ? "Chưa có video nào đã public"
                    : "Không tìm thấy video trong hàng đợi"
            }
            description={
              activeTab === "local"
                ? "Tất cả video đã được upload lên kênh hoặc chưa có video nào hoàn thành render."
                : activeTab === "cloud"
                  ? "Chưa có video nào đang trong trạng thái hẹn giờ công chiếu trong tương lai."
                  : activeTab === "public"
                    ? "Chưa có video nào hoàn tất công chiếu trên kênh."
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
          renderTable(paginatedEntries)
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
                  const pLang = getLanguageFlag(p.language);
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
                      <span className="font-bold text-content text-xs flex items-center gap-1.5">
                        <span className="select-none">{pLang.flag}</span>
                        <span>{p.name || p.id}</span>
                      </span>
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
