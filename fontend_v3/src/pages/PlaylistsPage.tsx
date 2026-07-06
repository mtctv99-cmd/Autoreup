import { useState, useEffect, useCallback } from "react";
import { motion } from "framer-motion";
import { Card, CardTitle, Button, Badge, SkeletonTable, EmptyState } from "../components/ui";
import {
  ListVideo,
  Plus,
  RefreshCw,
  Trash2,
  UploadCloud,
  RotateCw,
  Search,
  X,
  CheckSquare,
  CaretDown,
  CaretUp,
} from "../lib/icons";
import {
  getPlaylists,
  createPlaylist,
  getPlaylistVideos,
  updatePlaylist,
  rescanPlaylist,
  deletePlaylist,
  reorderPlaylistVideos,
  removePlaylistVideo,
  getRenderProfiles,
  getUploadProfiles,
  getVoices,
  toVietnamTime,
} from "../lib/api";
import type { PlaylistItem, RenderProfile, UploadProfile, VoiceItem } from "../lib/types";

/* ── Types ── */
interface PlaylistVideo {
  id: string;
  video_id?: string;
  title?: string;
  url?: string;
  order_index?: number;
  profile_id?: string;
  channel_id?: string;
  voice_id?: string;
  status?: string;
  created_at?: string;
}

/* ── Requeue Modal ── */
function ChannelGridModal({
  open,
  onClose,
  onConfirm,
  profiles,
  loading,
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: (ids: string[]) => void;
  profiles: UploadProfile[];
  loading?: boolean;
}) {
  const [selected, setSelected] = useState<string[]>([]);

  useEffect(() => {
    if (open) setSelected([]);
  }, [open]);

  if (!open) return null;

  const toggle = (id: string) => {
    setSelected((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id],
    );
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <Card inset className="w-full max-w-lg space-y-4">
        <CardTitle>Select Channels</CardTitle>
        {profiles.length === 0 ? (
          <p className="text-sm text-content-muted">No upload profiles configured.</p>
        ) : (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 max-h-64 overflow-y-auto pr-1">
            {profiles.map((p) => {
              const isFb = (p.platform || "").toLowerCase() === "facebook";
              const hasTarget = !isFb || Boolean(p.facebook_role || p.fanpage_ready);
              const sel = selected.includes(p.id);
              return (
                <button
                  key={p.id}
                  type="button"
                  onClick={() => hasTarget && toggle(p.id)}
                  disabled={!hasTarget}
                  className={`relative flex flex-col gap-1 rounded-xl border p-3 text-left text-sm transition-all ${
                    !hasTarget
                      ? "cursor-not-allowed border-dashed border-border opacity-50"
                      : sel
                        ? "border-primary bg-primary/10 shadow-sm"
                        : "border-border bg-surface hover:border-primary/40 hover:shadow-sm"
                  }`}
                >
                  {sel && (
                    <span className="absolute right-2 top-2 text-primary">
                      <CheckSquare weight="fill" className="h-3.5 w-3.5" />
                    </span>
                  )}
                  <span className="font-semibold text-content text-xs">
                    {p.name || p.id}
                  </span>
                  {p.facebook_role && (
                    <span className="text-[10px] text-content-muted">{p.facebook_role}</span>
                  )}
                  {!hasTarget && (
                    <span className="text-[10px] text-amber-600 dark:text-amber-400">No target</span>
                  )}
                </button>
              );
            })}
          </div>
        )}
        <div className="flex items-center justify-end gap-2 pt-2">
          <Button variant="secondary" size="sm" onClick={onClose} disabled={loading}>
            Cancel
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={() => onConfirm(selected)}
            disabled={selected.length === 0 || loading}
          >
            {loading ? (
              <>
                <RefreshCw weight="bold" className="h-3.5 w-3.5 animate-spin" />
                Processing...
              </>
            ) : (
              <>
                <UploadCloud weight="bold" className="h-3.5 w-3.5" />
                Reup ({selected.length})
              </>
            )}
          </Button>
        </div>
      </Card>
    </div>
  );
}

/* ── Confirm Dialog ── */
function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel,
  onConfirm,
  onCancel,
  loading,
}: {
  open: boolean;
  title: string;
  message: string;
  confirmLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
  loading?: boolean;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <Card inset className="w-full max-w-sm space-y-4">
        <CardTitle>{title}</CardTitle>
        <p className="text-sm text-content-muted">{message}</p>
        <div className="flex items-center justify-end gap-2 pt-2">
          <Button variant="secondary" size="sm" onClick={onCancel} disabled={loading}>
            Keep
          </Button>
          <Button variant="danger" size="sm" onClick={onConfirm} disabled={loading}>
            {loading ? "Processing..." : confirmLabel}
          </Button>
        </div>
      </Card>
    </div>
  );
}

/* ── PlaylistsPage ── */
function PlaylistsPage() {
  /* Data */
  const [playlists, setPlaylists] = useState<PlaylistItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [videos, setVideos] = useState<PlaylistVideo[]>([]);
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [voices, setVoices] = useState<VoiceItem[]>([]);

  /* UI */
  const [loading, setLoading] = useState(true);
  const [videosLoading, setVideosLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [search] = useState("");

  /* Reup modal */
  const [reupVideoId, setReupVideoId] = useState<string | null>(null);
  const [reupLoading, setReupLoading] = useState(false);

  /* Delete confirm */
  const [deletePlaylistId, setDeletePlaylistId] = useState<string | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);

  /* Add form */
  const [addUrl, setAddUrl] = useState("");
  const [addProfileId, setAddProfileId] = useState("");
  const [addChannelId, setAddChannelId] = useState("");
  const [addSeriesReuse, setAddSeriesReuse] = useState(false);
  const [addSourceType, setAddSourceType] = useState<"playlist" | "short_film">("playlist");
  const [addLoading, setAddLoading] = useState(false);

  /* Playlist detail */
  const selected = playlists.find((p) => p.id === selectedId) ?? null;

  /* ── Fetch ── */
  const fetchPlaylists = useCallback(async () => {
    try {
      setError(null);
      setLoading(true);
      const [pData, upData, rpData, vData] = await Promise.all([
        getPlaylists(),
        getUploadProfiles(),
        getRenderProfiles(),
        getVoices(),
      ]);
      setPlaylists((pData as PlaylistItem[]) ?? []);
      setUploadProfiles((upData as UploadProfile[]) ?? []);
      setRenderProfiles((rpData as RenderProfile[]) ?? []);
      setVoices((vData as VoiceItem[]) ?? []);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load playlists");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchPlaylists();
  }, [fetchPlaylists]);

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

  /* ── Add playlist ── */
  const handleCreate = useCallback(async () => {
    if (!addUrl.trim()) return;
    setAddLoading(true);
    setError(null);
    try {
      await createPlaylist({
        url: addUrl.trim(),
        profile_id: addProfileId || undefined,
        channel_id: addChannelId || undefined,
        series_title_reuse: addSeriesReuse,
        source_type: addSourceType,
      });
      setAddUrl("");
      setAddProfileId("");
      setAddChannelId("");
      setAddSeriesReuse(false);
      setAddSourceType("playlist");
      setMessage("Playlist created");
      fetchPlaylists();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to create playlist");
    } finally {
      setAddLoading(false);
    }
  }, [addUrl, addProfileId, addChannelId, addSeriesReuse, addSourceType, fetchPlaylists]);

  /* ── Update playlist (toggle active) ── */
  const handleToggleActive = useCallback(
    async (id: string, current: boolean) => {
      try {
        await updatePlaylist(id, { active: !current });
        setPlaylists((prev) =>
          prev.map((p) => (p.id === id ? { ...p, active: !current } : p)),
        );
        setMessage(!current ? "Playlist enabled" : "Playlist disabled");
      } catch (e) {
        setError(e instanceof Error ? e.message : "Toggle failed");
      }
    },
    [],
  );

  /* ── Rescan ── */
  const handleRescan = useCallback(
    async (id: string) => {
      try {
        setError(null);
        await rescanPlaylist(id);
        setMessage("Rescan triggered");
        fetchVideos(id);
      } catch (e) {
        setError(e instanceof Error ? e.message : "Rescan failed");
      }
    },
    [fetchVideos],
  );

  /* ── Delete playlist ── */
  const handleDelete = useCallback(async () => {
    if (!deletePlaylistId) return;
    setDeleteLoading(true);
    try {
      await deletePlaylist(deletePlaylistId);
      if (selectedId === deletePlaylistId) setSelectedId(null);
      setPlaylists((prev) => prev.filter((p) => p.id !== deletePlaylistId));
      setDeletePlaylistId(null);
      setMessage("Playlist deleted");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed");
    } finally {
      setDeleteLoading(false);
    }
  }, [deletePlaylistId, selectedId]);

  /* ── Reorder ── */
  const moveVideo = useCallback(
    async (videoId: string, direction: "up" | "down") => {
      const idx = videos.findIndex((v) => v.id === videoId);
      if (idx === -1) return;
      if (direction === "up" && idx === 0) return;
      if (direction === "down" && idx === videos.length - 1) return;

      const swap = direction === "up" ? idx - 1 : idx + 1;
      const newVideos = [...videos];
      [newVideos[idx], newVideos[swap]] = [newVideos[swap], newVideos[idx]];
      setVideos(newVideos);

      if (!selectedId) return;
      try {
        await reorderPlaylistVideos(
          selectedId,
          newVideos.map((v) => v.id),
        );
      } catch (e) {
        setError(e instanceof Error ? e.message : "Reorder failed");
        fetchVideos(selectedId);
      }
    },
    [videos, selectedId, fetchVideos],
  );

  /* ── Remove video ── */
  const handleRemoveVideo = useCallback(
    async (videoId: string) => {
      if (!selectedId) return;
      try {
        await removePlaylistVideo(selectedId, videoId);
        setVideos((prev) => prev.filter((v) => v.id !== videoId));
        setMessage("Video removed");
      } catch (e) {
        setError(e instanceof Error ? e.message : "Remove failed");
      }
    },
    [selectedId],
  );

  /* ── Reup handler ── */
  const handleReup = useCallback(
    async (channelIds: string[]) => {
      if (!reupVideoId || !selectedId) return;
      setReupLoading(true);
      try {
        await updatePlaylist(selectedId, {
          reup_video_id: reupVideoId,
          channel_ids: channelIds,
        } as any);
        setReupVideoId(null);
        setMessage("Video requeued");
      } catch (e) {
        setError(e instanceof Error ? e.message : "Reup failed");
      } finally {
        setReupLoading(false);
      }
    },
    [reupVideoId, selectedId],
  );

  /* ── Stats ── */
  const stats = {
    total: playlists.length,
    active: playlists.filter((p) => p.active !== false).length,
    videos: videos.length,
    pending: videos.filter((v) => v.status === "pending" || v.status === "queued").length,
  };

  /* ── Filtered playlists ── */
  const filteredPlaylists = search
    ? playlists.filter(
        (p) =>
          (p.title && p.title.toLowerCase().includes(search.toLowerCase())) ||
          (p.url && p.url.toLowerCase().includes(search.toLowerCase())),
      )
    : playlists;

  /* ── Render ── */
  if (loading) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <div className="flex gap-2">
          {Array.from({ length: 4 }).map((_, i) => (
            <div key={i} className="h-7 w-20 rounded-full bg-surface-muted animate-pulse" />
          ))}
        </div>
        <div className="xl:grid-cols-[360px_minmax(0,1fr)] grid gap-4">
          <SkeletonTable rows={4} cols={2} />
          <SkeletonTable rows={6} cols={5} />
        </div>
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
          <ListVideo weight="bold" className="h-5 w-5 text-content-subtle" />
          <h1 className="text-lg font-semibold text-content">Playlists</h1>
          <span className="rounded-full bg-surface-muted px-2.5 py-0.5 text-xs text-content-muted">
            {playlists.length}
          </span>
        </div>
        <Button size="sm" variant="ghost" onClick={fetchPlaylists}>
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

      {/* Stats */}
      <div className="flex flex-wrap gap-3">
        <div className="rounded-full border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content-muted">
          Total <span className="ml-1 text-content">{stats.total}</span>
        </div>
        <div className="rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-xs font-medium text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          Active <span className="ml-1">{stats.active}</span>
        </div>
        <div className="rounded-full border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700 dark:border-blue-800 dark:bg-blue-950/30 dark:text-blue-300">
          Videos <span className="ml-1">{stats.videos}</span>
        </div>
        <div className="rounded-full border border-amber-200 bg-amber-50 px-3 py-1.5 text-xs font-medium text-amber-700 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-300">
          Pending <span className="ml-1">{stats.pending}</span>
        </div>
      </div>

      {/* Split layout */}
      <div className="xl:grid-cols-[360px_minmax(0,1fr)] grid gap-4">
        {/* ── Left: Playlist list + add form ── */}
        <div className="space-y-4">
          {/* Add form */}
          <Card inset className="space-y-3">
            <CardTitle>Add Playlist</CardTitle>
            <div className="space-y-2.5">
              <input
                type="text"
                value={addUrl}
                onChange={(e) => setAddUrl(e.target.value)}
                placeholder="URL"
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
              <div className="flex gap-2">
                <select
                  value={addProfileId}
                  onChange={(e) => setAddProfileId(e.target.value)}
                  className="flex-1 rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                >
                  <option value="">Render profile</option>
                  {renderProfiles.map((rp) => (
                    <option key={rp.id ?? rp.name} value={String(rp.id ?? rp.name)}>
                      {rp.name ?? rp.id}
                    </option>
                  ))}
                </select>
                <select
                  value={addChannelId}
                  onChange={(e) => setAddChannelId(e.target.value)}
                  className="flex-1 rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                >
                  <option value="">Channel</option>
                  {uploadProfiles
                    .filter((p) => p.facebook_role || p.fanpage_ready)
                    .map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name || p.id}
                      </option>
                    ))}
                </select>
              </div>
              <div className="flex items-center gap-3">
                <label className="flex items-center gap-1.5 text-xs text-content-muted">
                  <input
                    type="checkbox"
                    checked={addSeriesReuse}
                    onChange={(e) => setAddSeriesReuse(e.target.checked)}
                    className="rounded border-border text-primary focus:ring-primary/30"
                  />
                  Series title reuse
                </label>
                <select
                  value={addSourceType}
                  onChange={(e) => setAddSourceType(e.target.value as "playlist" | "short_film")}
                  className="rounded-xl border border-border bg-surface px-2.5 py-1.5 text-xs text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                >
                  <option value="playlist">Playlist</option>
                  <option value="short_film">Short Film</option>
                </select>
              </div>
              <Button
                variant="primary"
                size="sm"
                onClick={handleCreate}
                disabled={!addUrl.trim() || addLoading}
                className="w-full"
              >
                {addLoading ? (
                  <RefreshCw weight="bold" className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Plus weight="bold" className="h-3.5 w-3.5" />
                )}
                {addLoading ? "Adding..." : "Add Playlist"}
              </Button>
            </div>
          </Card>

          {/* Playlist list */}
          <Card inset={false} className="divide-y divide-border overflow-hidden">
            {playlists.length === 0 ? (
              <div className="p-6">
                <EmptyState
                  icon={ListVideo}
                  title="No playlists"
                  description="Add a playlist URL above to get started."
                />
              </div>
            ) : (
              <div className="max-h-[500px] overflow-y-auto">
                {filteredPlaylists.map((p) => (
                  <button
                    key={p.id}
                    onClick={() => setSelectedId(p.id)}
                    className={`flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-primary/5 ${
                      selectedId === p.id ? "bg-primary/10" : ""
                    }`}
                  >
                    <div className="flex flex-1 flex-col min-w-0">
                      <span className="truncate text-xs font-medium text-content">
                        {p.title || p.url || p.id}
                      </span>
                      <span className="text-[10px] text-content-subtle">
                        {p.video_count ?? 0} videos
                        {p.pending_count ? ` (${p.pending_count} pending)` : ""}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {p.active === false ? (
                        <span className="text-[10px] text-content-subtle bg-surface-muted px-1.5 py-0.5 rounded">disabled</span>
                      ) : null}
                      <Badge status={p.platform || "playlist"} size="sm" />
                    </div>
                  </button>
                ))}
              </div>
            )}
          </Card>
        </div>

        {/* ── Right: Playlist detail ── */}
        <div className="space-y-4">
          {!selectedId ? (
            <EmptyState
              icon={ListVideo}
              title="Select a playlist"
              description="Choose a playlist from the left panel to view its videos."
            />
          ) : (
            <>
              {/* Playlist header */}
              <Card inset className="space-y-3">
                <div className="flex items-center justify-between">
                  <div className="flex flex-col min-w-0">
                    <CardTitle>{selected?.title || "Untitled Playlist"}</CardTitle>
                    <span className="mt-0.5 text-[11px] text-content-subtle truncate">
                      {selected?.url || selected?.id}
                    </span>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleToggleActive(selectedId, selected?.active !== false)}
                    >
                      {selected?.active === false ? "Enable" : "Disable"}
                    </Button>
                    <Button variant="ghost" size="sm" onClick={() => handleRescan(selectedId)}>
                      <RotateCw weight="bold" className="h-3.5 w-3.5" />
                      Rescan
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="text-rose-500 hover:text-rose-600"
                      onClick={() => setDeletePlaylistId(selectedId)}
                      aria-label="Delete playlist"
                    >
                      <Trash2 weight="bold" className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </div>
              </Card>

              {/* Search */}
              <div className="relative">
                <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
                <input
                  type="text"
                  placeholder="Search in videos..."
                  className="w-full rounded-xl border border-border bg-surface py-2.5 pl-10 pr-4 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                />
              </div>

              {/* Videos table */}
              {videosLoading ? (
                <SkeletonTable rows={5} cols={5} />
              ) : videos.length === 0 ? (
                <EmptyState
                  icon={ListVideo}
                  title="No videos"
                  description="This playlist has no videos yet. Try rescanning."
                  action={
                    <Button variant="primary" size="sm" onClick={() => handleRescan(selectedId)}>
                      <RotateCw weight="bold" className="h-3.5 w-3.5" />
                      Rescan
                    </Button>
                  }
                />
              ) : (
                <Card className="overflow-hidden p-0">
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-sm">
                      <thead>
                        <tr className="border-b border-border text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                          <th className="px-3 py-3 w-10">#</th>
                          <th className="px-3 py-3">Video</th>
                          <th className="px-3 py-3">Render</th>
                          <th className="px-3 py-3">Channel</th>
                          <th className="px-3 py-3">Voice</th>
                          <th className="px-3 py-3">Status</th>
                          <th className="px-3 py-3 w-28">Actions</th>
                        </tr>
                      </thead>
                      <tbody>
                        {videos.map((v, idx) => (
                          <tr
                            key={v.id}
                            className="border-b border-border transition-colors hover:bg-primary/5 last:border-0"
                          >
                            {/* Order / arrows */}
                            <td className="px-3 py-3">
                              <div className="flex flex-col items-center gap-0.5">
                                <button
                                  onClick={() => moveVideo(v.id, "up")}
                                  disabled={idx === 0}
                                  className="disabled:opacity-30 hover:text-primary transition-colors"
                                >
                                  <CaretUp weight="bold" className="h-3 w-3" />
                                </button>
                                <span className="text-[10px] text-content-subtle font-mono">
                                  {v.order_index ?? idx + 1}
                                </span>
                                <button
                                  onClick={() => moveVideo(v.id, "down")}
                                  disabled={idx === videos.length - 1}
                                  className="disabled:opacity-30 hover:text-primary transition-colors"
                                >
                                  <CaretDown weight="bold" className="h-3 w-3" />
                                </button>
                              </div>
                            </td>
                            {/* Video info */}
                            <td className="px-3 py-3">
                              <div className="flex flex-col">
                                <span className="font-mono text-[10px] text-sky-600 dark:text-sky-400">
                                  {v.video_id || v.id.slice(0, 12)}
                                </span>
                                <span className="mt-0.5 max-w-[200px] truncate text-xs text-content-muted">
                                  {v.title || "Untitled"}
                                </span>
                                {v.created_at && (
                                  <span className="text-[10px] text-content-subtle">
                                    {toVietnamTime(v.created_at)}
                                  </span>
                                )}
                              </div>
                            </td>
                            {/* Render profile select */}
                            <td className="px-3 py-3">
                              <select
                                value={v.profile_id ?? ""}
                                onChange={async (e) => {
                                  const val = e.target.value;
                                  try {
                                    await updatePlaylist(selectedId, {
                                      video_id: v.id,
                                      profile_id: val || null,
                                    } as any);
                                    setVideos((prev) =>
                                      prev.map((x) =>
                                        x.id === v.id ? { ...x, profile_id: val || undefined } : x,
                                      ),
                                    );
                                  } catch (_) {}
                                }}
                                className="max-w-[120px] rounded-lg border border-border bg-surface px-2 py-1 text-[11px] text-content focus:border-primary focus:outline-none"
                              >
                                <option value="">Default</option>
                                {renderProfiles.map((rp) => (
                                  <option key={rp.id ?? rp.name} value={String(rp.id ?? rp.name)}>
                                    {rp.name ?? rp.id}
                                  </option>
                                ))}
                              </select>
                            </td>
                            {/* Channel select */}
                            <td className="px-3 py-3">
                              <select
                                value={v.channel_id ?? ""}
                                onChange={async (e) => {
                                  const val = e.target.value;
                                  try {
                                    await updatePlaylist(selectedId, {
                                      video_id: v.id,
                                      channel_id: val || null,
                                    } as any);
                                    setVideos((prev) =>
                                      prev.map((x) =>
                                        x.id === v.id ? { ...x, channel_id: val || undefined } : x,
                                      ),
                                    );
                                  } catch (_) {}
                                }}
                                className="max-w-[120px] rounded-lg border border-border bg-surface px-2 py-1 text-[11px] text-content focus:border-primary focus:outline-none"
                              >
                                <option value="">Default</option>
                                {uploadProfiles
                                  .filter((p) => p.facebook_role || p.fanpage_ready)
                                  .map((p) => (
                                    <option key={p.id} value={p.id}>
                                      {p.name || p.id}
                                    </option>
                                  ))}
                              </select>
                            </td>
                            {/* Voice select */}
                            <td className="px-3 py-3">
                              <select
                                value={v.voice_id ?? ""}
                                onChange={async (e) => {
                                  const val = e.target.value;
                                  try {
                                    await updatePlaylist(selectedId, {
                                      video_id: v.id,
                                      voice_id: val || null,
                                    } as any);
                                    setVideos((prev) =>
                                      prev.map((x) =>
                                        x.id === v.id ? { ...x, voice_id: val || undefined } : x,
                                      ),
                                    );
                                  } catch (_) {}
                                }}
                                className="max-w-[100px] rounded-lg border border-border bg-surface px-2 py-1 text-[11px] text-content focus:border-primary focus:outline-none"
                              >
                                <option value="">Default</option>
                                {voices.map((vv) => (
                                  <option key={vv.id ?? vv.voice_id} value={vv.voice_id ?? String(vv.id)}>
                                    {vv.name ?? vv.voice_id ?? vv.id}
                                  </option>
                                ))}
                              </select>
                            </td>
                            {/* Status */}
                            <td className="px-3 py-3">
                              <Badge status={v.status ?? "pending"} />
                            </td>
                            {/* Actions */}
                            <td className="px-3 py-3">
                              <div className="flex items-center gap-1">
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  onClick={() => setReupVideoId(v.id)}
                                  aria-label="Reup video"
                                >
                                  <UploadCloud weight="bold" className="h-3.5 w-3.5" />
                                </Button>
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  onClick={() => handleRemoveVideo(v.id)}
                                  className="text-rose-500 hover:text-rose-600"
                                  aria-label="Remove video"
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

              {/* Reup modal */}
              <ChannelGridModal
                open={!!reupVideoId}
                onClose={() => setReupVideoId(null)}
                onConfirm={handleReup}
                profiles={uploadProfiles}
                loading={reupLoading}
              />

              {/* Delete playlist confirm */}
              <ConfirmDialog
                open={!!deletePlaylistId}
                title="Delete Playlist"
                message={`Are you sure you want to delete this playlist? This cannot be undone.`}
                confirmLabel="Delete"
                onConfirm={handleDelete}
                onCancel={() => setDeletePlaylistId(null)}
                loading={deleteLoading}
              />
            </>
          )}
        </div>
      </div>
    </motion.div>
  );
}

export { PlaylistsPage };
