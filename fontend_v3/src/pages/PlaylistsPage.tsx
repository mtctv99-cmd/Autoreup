import { useState, useEffect, useCallback, useMemo } from "react";
import { motion } from "framer-motion";
import { Card, CardTitle, Button, Badge, SkeletonTable, EmptyState } from "../components/ui";
import {
  ListVideo,
  RefreshCw,
  Trash2,
  ExternalLink,
  Search,
  X,
  CheckSquare,
  Clock,
  Film,
} from "../lib/icons";
import {
  getPlaylists,
  getPlaylistVideos,
  deletePlaylist,
  removePlaylistVideo,
  toVietnamTime,
} from "../lib/api";
import ConfirmDialog from "../components/ConfirmDialog";
import { safeHref } from "../lib/url-safety";
import type { PlaylistItem } from "../lib/types";

/* ── Types ── */
interface PlaylistVideo {
  id: string;
  video_id?: string;
  bvid?: string;
  title?: string;
  video_title?: string;
  translated_title?: string;
  name?: string;
  url?: string;
  video_url?: string;
  duration?: number | string;
  duration_seconds?: number | string;
  duration_formatted?: string;
  status?: string;
  publish_state?: string;
  final_concat_state?: string;
  created_at?: string;
  updated_at?: string;
}

function formatDuration(val: number | string | undefined): string {
  if (val === undefined || val === null || val === "") return "-";
  if (typeof val === "string" && val.includes(":")) return val;
  const sec = typeof val === "number" ? val : parseFloat(val);
  if (isNaN(sec) || sec <= 0) return "-";
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  const h = Math.floor(m / 60);
  if (h > 0) {
    const remM = m % 60;
    return `${h}:${remM.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
  }
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function getVideoStatusStyle(v: PlaylistVideo) {
  const s = (v.status || "").toLowerCase();
  const pub = (v.publish_state || "").toLowerCase();
  const concat = (v.final_concat_state || "").toLowerCase();

  // 1. FAIL / ERROR (Đỏ)
  if (s.includes("fail") || s.includes("err") || pub.includes("fail") || concat.includes("fail")) {
    return {
      dot: "bg-rose-500 ring-2 ring-rose-500/20",
      row: "border-l-2 border-l-rose-500 bg-rose-500/[0.04] hover:bg-rose-500/[0.08]",
      title: "Failed",
    };
  }

  // 2. DONE / PROCESSED / READY_FOR_UPLOAD / UPLOADED (Xanh lá)
  if (
    s.includes("done") ||
    s.includes("finish") ||
    s.includes("complete") ||
    s.includes("success") ||
    s.includes("ready_for_upload") ||
    s.includes("uploaded") ||
    pub === "done" ||
    concat === "done"
  ) {
    return {
      dot: "bg-emerald-500 ring-2 ring-emerald-500/20",
      row: "border-l-2 border-l-emerald-500 bg-emerald-500/[0.04] hover:bg-emerald-500/[0.08]",
      title: "Done / Ready for upload",
    };
  }

  // 3. QUEUED / PENDING / NOT STARTED (Trắng / Xám)
  return {
    dot: "bg-slate-300 dark:bg-slate-400 ring-2 ring-slate-400/20",
    row: "border-l-2 border-l-slate-300 dark:border-l-slate-600 hover:bg-surface-muted/30",
    title: "Queued",
  };
}

function PlaylistsPage() {
  /* Data */
  const [playlists, setPlaylists] = useState<PlaylistItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [videos, setVideos] = useState<PlaylistVideo[]>([]);

  /* UI */
  const [loading, setLoading] = useState(true);
  const [videosLoading, setVideosLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [searchPlaylist, setSearchPlaylist] = useState("");
  const [searchVideo, setSearchVideo] = useState("");

  /* Delete states */
  const [deletePlaylistId, setDeletePlaylistId] = useState<string | null>(null);
  const [deleteVideoTarget, setDeleteVideoTarget] = useState<{ id: string; title: string } | null>(null);
  const [actionLoading, setActionLoading] = useState(false);

  /* ── Fetch playlists ── */
  const fetchPlaylists = useCallback(async () => {
    try {
      setError(null);
      setLoading(true);
      const pData = await getPlaylists();
      const list = (pData as PlaylistItem[]) ?? [];
      setPlaylists(list);
      if (list.length > 0 && !selectedId) {
        setSelectedId(list[0].id);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load playlists");
    } finally {
      setLoading(false);
    }
  }, [selectedId]);

  useEffect(() => {
    fetchPlaylists();
  }, [fetchPlaylists]);

  /* ── Fetch videos in playlist ── */
  const fetchVideos = useCallback(async (id: string) => {
    setVideosLoading(true);
    try {
      const vData = await getPlaylistVideos(id);
      setVideos((vData as PlaylistVideo[]) ?? []);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load videos");
    } finally {
      setVideosLoading(false);
    }
  }, []);

  useEffect(() => {
    if (selectedId) {
      fetchVideos(selectedId);
    } else {
      setVideos([]);
    }
  }, [selectedId, fetchVideos]);

  /* ── Delete playlist ── */
  const handleDeletePlaylist = useCallback(async () => {
    if (!deletePlaylistId) return;
    setActionLoading(true);
    try {
      await deletePlaylist(deletePlaylistId);
      const remaining = playlists.filter((p) => p.id !== deletePlaylistId);
      setPlaylists(remaining);
      if (selectedId === deletePlaylistId) {
        setSelectedId(remaining[0]?.id || null);
      }
      setDeletePlaylistId(null);
      setMessage("Playlist deleted successfully");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed");
    } finally {
      setActionLoading(false);
    }
  }, [deletePlaylistId, selectedId, playlists]);

  /* ── Remove video ── */
  const handleRemoveVideo = useCallback(async () => {
    if (!selectedId || !deleteVideoTarget) return;
    setActionLoading(true);
    try {
      await removePlaylistVideo(selectedId, deleteVideoTarget.id);
      setVideos((prev) => prev.filter((v) => v.id !== deleteVideoTarget.id));
      setPlaylists((prev) =>
        prev.map((p) =>
          p.id === selectedId
            ? { ...p, video_count: Math.max(0, (p.video_count ?? 1) - 1) }
            : p,
        ),
      );
      setDeleteVideoTarget(null);
      setMessage("Video removed from series");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to remove video");
    } finally {
      setActionLoading(false);
    }
  }, [selectedId, deleteVideoTarget]);

  /* ── Filtered Playlists & Videos ── */
  const filteredPlaylists = useMemo(() => {
    if (!searchPlaylist.trim()) return playlists;
    const q = searchPlaylist.toLowerCase();
    return playlists.filter((p) => {
      const displayTitle = p.translated_title || p.title || p.name || p.url || p.id;
      return (
        displayTitle.toLowerCase().includes(q) ||
        (p.url && p.url.toLowerCase().includes(q)) ||
        p.id.toLowerCase().includes(q)
      );
    });
  }, [playlists, searchPlaylist]);

  const filteredVideos = useMemo(() => {
    if (!searchVideo.trim()) return videos;
    const q = searchVideo.toLowerCase();
    return videos.filter((v) => {
      const t = v.translated_title || v.title || v.video_title || v.name || "";
      const vid = v.video_id || v.bvid || v.id || "";
      return t.toLowerCase().includes(q) || vid.toLowerCase().includes(q);
    });
  }, [videos, searchVideo]);

  const selectedPlaylist = useMemo(
    () => playlists.find((p) => p.id === selectedId),
    [playlists, selectedId],
  );

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="h-9 w-48 animate-pulse rounded-lg bg-surface-muted" />
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
          <SkeletonTable rows={5} cols={2} />
          <SkeletonTable rows={6} cols={4} />
        </div>
      </div>
    );
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      className="space-y-4"
    >
      {/* Messages */}
      {message && (
        <div className="flex items-center justify-between rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-xs text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          <div className="flex items-center gap-2">
            <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
            <span>{message}</span>
          </div>
          <button onClick={() => setMessage(null)} className="hover:opacity-75">
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {error && (
        <div className="flex items-center justify-between rounded-lg border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <span>{error}</span>
          <button onClick={() => setError(null)} className="hover:opacity-75">
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* ── Main Split View ── */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
        {/* Left: Playlists Navigation */}
        <div className="space-y-3">
          <div className="flex items-center gap-2">
            <div className="relative flex-1">
              <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-content-subtle" />
              <input
                type="text"
                placeholder="Search series..."
                value={searchPlaylist}
                onChange={(e) => setSearchPlaylist(e.target.value)}
                className="h-8.5 w-full rounded-lg border border-border bg-surface pl-8 pr-3 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
              />
            </div>
            <Button size="sm" variant="ghost" onClick={fetchPlaylists} className="h-8.5 w-8.5 p-0 shrink-0" title="Refresh playlists">
              <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            </Button>
          </div>

          <Card inset={false} className="divide-y divide-border/60 overflow-hidden shadow-xs">
            {filteredPlaylists.length === 0 ? (
              <div className="p-6 text-center text-xs text-content-muted">
                No series found.
              </div>
            ) : (
              <div className="max-h-[calc(100vh-250px)] overflow-y-auto">
                {filteredPlaylists.map((p) => {
                  const isSelected = selectedId === p.id;
                  return (
                    <button
                      key={p.id}
                      onClick={() => setSelectedId(p.id)}
                      className={`flex w-full items-center justify-between gap-2.5 p-3 text-left transition-colors hover:bg-surface-muted/40 ${
                        isSelected ? "bg-primary/10 border-l-2 border-primary" : ""
                      }`}
                    >
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-xs font-semibold text-content">
                          {p.translated_title || p.title || p.name || p.url || p.id}
                        </div>
                        <div className="mt-0.5 flex items-center gap-2 text-[10px] text-content-muted">
                          <span className="flex items-center gap-1">
                            <Film weight="bold" className="h-3 w-3 opacity-70" />
                            {p.video_count ?? 0} eps
                          </span>
                          {p.last_scan && (
                            <span className="truncate opacity-70">
                              {toVietnamTime(p.last_scan).split(",")[0]}
                            </span>
                          )}
                        </div>
                      </div>
                      <Badge status={p.platform || "playlist"} size="sm" />
                    </button>
                  );
                })}
              </div>
            )}
          </Card>
        </div>

        {/* Right: Series Videos List */}
        <div className="space-y-3">
          {!selectedPlaylist ? (
            <EmptyState
              icon={ListVideo}
              title="Select a Series"
              description="Choose a series from the left list to view videos and duration."
            />
          ) : (
            <>
              {/* Selected Series Banner */}
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-card border border-border bg-surface p-3.5 shadow-xs">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <h2 className="truncate text-sm font-bold text-content">
                      {selectedPlaylist.translated_title || selectedPlaylist.title || selectedPlaylist.name || selectedPlaylist.id}
                    </h2>
                    {selectedPlaylist.url && (
                      <a
                        href={safeHref(selectedPlaylist.url)}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-content-muted hover:text-primary transition-colors"
                        title="Open source URL"
                      >
                        <ExternalLink weight="bold" className="h-3.5 w-3.5" />
                      </a>
                    )}
                  </div>
                  <div className="mt-0.5 text-[11px] text-content-muted">
                    Total {videos.length} videos inside series
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setDeletePlaylistId(selectedPlaylist.id)}
                    className="h-8 text-xs text-rose-500 hover:bg-rose-500/10 hover:text-rose-600"
                  >
                    <Trash2 weight="bold" className="h-3.5 w-3.5" />
                    Delete Series
                  </Button>
                </div>
              </div>

              {/* Video Search & Count */}
              <div className="flex items-center justify-between gap-3">
                <div className="relative flex-1 max-w-sm">
                  <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-content-subtle" />
                  <input
                    type="text"
                    placeholder="Search video name or ID..."
                    value={searchVideo}
                    onChange={(e) => setSearchVideo(e.target.value)}
                    className="h-8.5 w-full rounded-lg border border-border bg-surface pl-8 pr-3 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
                  />
                </div>
                <span className="text-xs text-content-muted font-mono">
                  {filteredVideos.length} / {videos.length} videos
                </span>
              </div>

              {/* Videos Table */}
              {videosLoading ? (
                <SkeletonTable rows={6} cols={4} />
              ) : filteredVideos.length === 0 ? (
                <EmptyState
                  icon={ListVideo}
                  title="No Videos Found"
                  description={videos.length === 0 ? "This series currently has no videos." : "No videos match your search query."}
                />
              ) : (
                <div className="overflow-hidden rounded-bento border border-border bg-surface shadow-xs">
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs">
                      <thead>
                        <tr className="border-b border-border bg-surface-muted/60 text-[10px] font-bold uppercase tracking-wider text-content-muted">
                          <th className="px-3.5 py-2.5 w-12 text-center">#</th>
                          <th className="px-3.5 py-2.5">Title & Source</th>
                          <th className="px-3.5 py-2.5 w-28 text-center">Duration</th>
                          <th className="px-3.5 py-2.5 w-16 text-right">Delete</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-border/60 font-medium">
                        {filteredVideos.map((v, idx) => {
                          const displayTitle = v.translated_title || v.title || v.video_title || v.name || "Untitled Video";
                          const vid = v.video_id || v.bvid || v.id;
                          const dur = formatDuration(v.duration ?? v.duration_seconds ?? v.duration_formatted);
                          const url = v.url || v.video_url || (v.bvid ? `https://www.bilibili.com/video/${v.bvid}` : "");
                          const statusStyle = getVideoStatusStyle(v);

                          return (
                            <tr key={v.id || idx} className={`transition-colors ${statusStyle.row}`}>
                              {/* Index & Status indicator */}
                              <td className="px-3.5 py-2.5 text-center font-mono text-content-subtle">
                                <div className="flex items-center justify-center gap-1.5">
                                  <span
                                    className={`h-2 w-2 rounded-full shrink-0 ${statusStyle.dot}`}
                                    title={statusStyle.title}
                                  />
                                  <span>{idx + 1}</span>
                                </div>
                              </td>

                              {/* Title & Link */}
                              <td className="px-3.5 py-2.5">
                                <div className="flex flex-col">
                                  <div className="flex items-center gap-1.5">
                                    <span className="font-semibold text-content line-clamp-1" title={displayTitle}>
                                      {displayTitle}
                                    </span>
                                    {url && (
                                      <a
                                        href={safeHref(url)}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                        className="text-content-subtle hover:text-primary transition-colors shrink-0"
                                        title="Watch Video"
                                      >
                                        <ExternalLink weight="bold" className="h-3 w-3" />
                                      </a>
                                    )}
                                  </div>
                                  <span className="font-mono text-[10px] text-content-subtle">
                                    {vid}
                                  </span>
                                </div>
                              </td>

                              {/* Duration */}
                              <td className="px-3.5 py-2.5 text-center font-mono text-content-muted">
                                <span className="inline-flex items-center gap-1 rounded bg-surface-muted px-2 py-0.5 text-[11px]">
                                  <Clock weight="bold" className="h-3 w-3 opacity-60" />
                                  {dur}
                                </span>
                              </td>

                              {/* Delete button */}
                              <td className="px-3.5 py-2.5 text-right">
                                <button
                                  type="button"
                                  onClick={() => setDeleteVideoTarget({ id: v.id, title: displayTitle })}
                                  className="inline-flex h-7 w-7 items-center justify-center rounded-lg text-content-subtle transition-colors hover:bg-rose-500/10 hover:text-rose-500"
                                  title="Delete video from series"
                                  aria-label="Delete video"
                                >
                                  <Trash2 weight="bold" className="h-3.5 w-3.5" />
                                </button>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </div>

      {/* Delete playlist confirm */}
      <ConfirmDialog
        open={!!deletePlaylistId}
        title="Delete Series"
        description="Are you sure you want to delete this series? This will remove all its tracked videos."
        confirmLabel="Delete"
        tone="danger"
        onConfirm={handleDeletePlaylist}
        onCancel={() => setDeletePlaylistId(null)}
        busy={actionLoading}
      />

      {/* Delete video confirm */}
      <ConfirmDialog
        open={!!deleteVideoTarget}
        title="Delete Video"
        description={`Are you sure you want to remove "${deleteVideoTarget?.title}" from this series?`}
        confirmLabel="Delete"
        tone="danger"
        onConfirm={handleRemoveVideo}
        onCancel={() => setDeleteVideoTarget(null)}
        busy={actionLoading}
      />
    </motion.div>
  );
}

export { PlaylistsPage };
export default PlaylistsPage;
