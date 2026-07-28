import { useState, useEffect, useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, Button, Badge, SkeletonTable, EmptyState, PageHeader } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Search,
  RefreshCw,
  Trash2,
  Plus,
  CheckSquare,
  LoaderCircle,
  X,
  ListVideo,
} from "../../lib/icons";
import {
  getJobs,
  deleteJob,
  cancelJob,
  createJob,
  getRenderProfiles,
  getVoices,
  getUploadProfiles,
  toVietnamTime,
} from "../../lib/api";
import type { Job, RenderProfile, VoiceItem, UploadProfile } from "../../lib/types";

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

/* ── Target channel card ── */
function TargetCard({ profile, selected, onToggle }: {
  profile: UploadProfile; selected: boolean; onToggle: (id: string) => void;
}) {
  const isFacebook = (profile.platform || "").toLowerCase() === "facebook";
  const hasTarget = !isFacebook || Boolean(profile.facebook_role || profile?.fanpage_ready);
  return (
    <button type="button" onClick={() => hasTarget && onToggle(profile.id)} disabled={!hasTarget}
      className={`relative flex flex-col gap-2 rounded-xl border p-3 text-left text-xs transition-all ${
        !hasTarget ? "cursor-not-allowed border-dashed border-border opacity-50"
          : selected ? "border-primary bg-primary/10 shadow-sm"
            : "border-border bg-surface hover:border-primary/40 hover:shadow-sm"}`}>
      {selected && <span className="absolute right-2 top-2 text-primary"><CheckSquare weight="fill" className="h-3.5 w-3.5"/></span>}
      <div className="flex items-center gap-1.5">
        <PlatformIcon platform={profile.platform ?? ''} size="sm" />
        <span className="font-semibold text-content">{profile.name || profile.id}</span>
      </div>
      {profile.facebook_role && <span className="text-[10px] text-content-muted">{profile.facebook_role}</span>}
      {profile.fanpage_ready && <span className="text-[10px] text-emerald-600">Fanpage ready</span>}
      {!hasTarget && <span className="text-[10px] text-amber-600">No target</span>}
    </button>
  );
}

function JobListPage() {
  const navigate = useNavigate();
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [activeFilter, setActiveFilter] = useState("");
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(true);
  const pageSize = 20;

  /* ── Quick add job ── */
  const [showAdd, setShowAdd] = useState(false);
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [addUrl, setAddUrl] = useState("");
  const [addType, setAddType] = useState<"video" | "playlist" | "short_film">("video");
  const [addProfileId, setAddProfileId] = useState("");
  const [addVoiceId, setAddVoiceId] = useState("");
  const [addTargets, setAddTargets] = useState<string[]>([]);
  const [addUploadNow, setAddUploadNow] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [addSuccess, setAddSuccess] = useState<string | null>(null);

  const loadAddFormData = useCallback(async () => {
    const [rp, v, up] = await Promise.all([getRenderProfiles(), getVoices(), getUploadProfiles()]).catch((err) => { console.warn("Failed to load add form data:", err); return [[], [], []]; });
    setRenderProfiles(rp as RenderProfile[]);
    setVoices(v as VoiceItem[]);
    setUploadProfiles(up as UploadProfile[]);
  }, []);

  const fetchJobs = useCallback(async (reset = false) => {
    try {
      setError(null);
      if (reset) setLoading(true);
      // Always read current state inside callback to avoid stale closure.
      // reset=true → page=1; otherwise use the latest page.
      const currentPage = reset ? 1 : page;
      const result = await getJobs({ status: activeFilter || undefined, page: currentPage, page_size: pageSize } as any);
      const data = result as Job[];
      if (reset) { setJobs(data); } else { setJobs((prev) => [...prev, ...data]); }
      setHasMore(data.length >= pageSize);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load jobs");
    } finally {
      setLoading(false);
    }
  }, [activeFilter, page]);

  useEffect(() => {
    setPage(1);
    setHasMore(true);
    // Use a timeout to let setPage(1) flush before fetchJobs resolves page=1
    const id = setTimeout(() => fetchJobs(true), 0);
    return () => clearTimeout(id);
  }, [activeFilter, fetchJobs]);

  useEffect(() => { if (page > 1) fetchJobs(false); }, [page, fetchJobs]);

  const toggleTarget = useCallback((id: string) => {
    setAddTargets((prev) => prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id]);
  }, []);

  const nav = useNavigate();

  const handleCreateJob = useCallback(async () => {
    if (!addUrl.trim()) return;
    setSubmitting(true); setError(null); setAddSuccess(null);
    try {
      // Redirect to Playlists page when type is playlist
      if (addType === "playlist") {
        const { createPlaylist } = await import("../../lib/api");
        await createPlaylist({ url: addUrl.trim(), name: "", source_type: "playlist", active: true });
        nav("/playlists");
        return;
      }
      const payload = {
        source_url: addUrl.trim(), download_type: addType,
        render_profile_id: addProfileId || undefined, voice_id: addVoiceId || undefined,
        target_channels: addTargets.length > 0 ? addTargets : undefined,
        upload_immediately: addUploadNow,
      };
      const result = await createJob(payload);
      setAddSuccess(`Job created: ${(result as any)?.job_id ?? "OK"}`);
      setAddUrl(""); setAddTargets([]); setShowAdd(false);
      setPage(1); setHasMore(true); fetchJobs(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to create job");
    } finally { setSubmitting(false); }
  }, [addUrl, addType, addProfileId, addVoiceId, addTargets, addUploadNow, fetchJobs]);

  const handleDelete = useCallback(async (jobId: string) => {
    try { await deleteJob(jobId); setJobs((prev) => prev.filter((j) => j.job_id !== jobId)); }
    catch (e) { setError(e instanceof Error ? e.message : "Delete failed"); }
  }, []);

  const handleCancel = useCallback(async (jobId: string) => {
    try { await cancelJob(jobId); setJobs((prev) => prev.map((j) => j.job_id === jobId ? { ...j, status: "cancelled" } : j)); }
    catch (e) { setError(e instanceof Error ? e.message : "Cancel failed"); }
  }, []);

  const loadMore = useCallback(() => { setPage((prev) => prev + 1); }, []);
  const counts = countByStatus(jobs);
  const filteredForDisplay = search ? jobs.filter((j) =>
    (j.job_id && j.job_id.toLowerCase().includes(search.toLowerCase())) ||
    (j.title && j.title.toLowerCase().includes(search.toLowerCase())) ||
    (j.source_url && j.source_url.toLowerCase().includes(search.toLowerCase()))) : jobs;

  if (loading && jobs.length === 0 && !showAdd) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-40 animate-pulse rounded bg-surface-muted" />
        <div className="flex gap-2">{Array.from({ length: 4 }).map((_, i) => <div key={i} className="h-7 w-20 rounded-full bg-surface-muted animate-pulse" />)}</div>
        <SkeletonTable rows={8} cols={5} />
      </motion.div>
    );
  }

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} className="space-y-5">
      {/* Header */}
      <PageHeader
        title="Jobs"
        description={`${jobs.length} jobs loaded. Tạo nhanh job mới hoặc lọc theo trạng thái xử lý.`}
        actions={(
        <>
          <Button size="sm" variant="primary" onClick={() => { loadAddFormData(); setShowAdd(!showAdd); }}>
            <Plus weight="bold" className="h-3.5 w-3.5" />
            {showAdd ? "Close" : "Add Job"}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => fetchJobs(true)}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </>
        )}
      />

      {/* Quick Add Job Form */}
      {showAdd && (
        <Card inset className="space-y-4 border-primary/20">
          <div className="flex items-center gap-2">
            <Plus weight="bold" className="h-4 w-4 text-primary" />
            <h2 className="text-sm font-semibold text-content">Create New Pipeline Job</h2>
          </div>

          {addSuccess && (
            <div className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
              <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
              {addSuccess}
              <button className="ml-auto" onClick={() => setAddSuccess(null)}><X className="h-4 w-4" /></button>
            </div>
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_160px]">
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">Source URL</label>
              <input type="text" value={addUrl} onChange={(e) => {
                setAddUrl(e.target.value);
                // Auto-detect Bilibili series/playlist URL → switch to Playlist
                const val = e.target.value.trim();
                if (/https?:\/\/(www\.)?bilibili\.com\/(video\/)?BV[\w]+.*[?&](p=(\d+|series)|series_id=|season_id=)/i.test(val) || /\/video\/BV[\w]+\/[^?]*\?p=\d+/i.test(val)) {
                  setAddType("playlist");
                }
              }}
                placeholder="https://www.bilibili.com/video/BV1..."
                className="w-full rounded-xl border border-border bg-surface px-4 py-2 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">Type</label>
              <select value={addType} onChange={(e) => setAddType(e.target.value as any)}
                className="w-full rounded-xl border border-border bg-surface px-4 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                <option value="video">Video</option>
                <option value="playlist">Playlist</option>
                <option value="short_film">Short Film</option>
              </select>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">Render Profile</label>
              <select value={addProfileId} onChange={(e) => setAddProfileId(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-4 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                <option value="">Default</option>
                {renderProfiles.map((p) => <option key={p.id ?? p.name} value={String(p.id ?? "")}>{p.name ?? p.id}</option>)}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">Voice</label>
              <select value={addVoiceId} onChange={(e) => setAddVoiceId(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-4 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                <option value="">Auto</option>
                {voices.map((v) => <option key={v.id ?? v.voice_id} value={v.voice_id ?? String(v.id)}>{v.name ?? v.voice_id}</option>)}
              </select>
            </div>
          </div>

          <label className="flex items-center gap-2 text-sm text-content-muted">
            <input type="checkbox" checked={addUploadNow} onChange={(e) => setAddUploadNow(e.target.checked)}
              className="rounded border-border text-primary focus:ring-primary/30" />
            Upload immediately
          </label>

          {uploadProfiles.length > 0 && (
            <div>
              <label className="mb-1.5 block text-xs font-medium text-content-muted">Upload targets</label>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3">
                {uploadProfiles.map((p) => <TargetCard key={p.id} profile={p} selected={addTargets.includes(p.id)} onToggle={toggleTarget} />)}
              </div>
            </div>
          )}

          <div className="flex justify-end gap-2 pt-2 border-t border-border">
            <Button variant="ghost" size="sm" onClick={() => { setAddUrl(""); setAddTargets([]); }}>Reset</Button>
            <Button variant="primary" size="md" onClick={handleCreateJob} disabled={submitting || !addUrl.trim()}>
              {submitting ? <LoaderCircle weight="bold" className="h-4 w-4 animate-spin" /> : <Plus weight="bold" className="h-4 w-4" />}
              {submitting ? "Creating..." : "Create Job"}
            </Button>
          </div>
        </Card>
      )}

      {/* Error */}
      {error && (<div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">{error}</div>)}

      {/* Status filter pills */}
      <div className="flex flex-wrap gap-2">
        {STATUS_OPTIONS.filter((s) => s.value !== "").map((s) => (
          <button key={s.value} onClick={() => setActiveFilter(activeFilter === s.value ? "" : s.value)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium shadow-sm transition-all ${
              activeFilter === s.value ? "border-primary bg-primary/10 text-primary" : "border-border bg-surface text-content-muted hover:border-primary/30 hover:text-content"}`}>
            {s.label} <span className="opacity-70">({counts[s.value] ?? 0})</span>
          </button>
        ))}
      </div>

      {/* Search */}
      <div className="relative">
        <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
        <input type="text" value={search} onChange={(e) => setSearch(e.target.value)}
          placeholder="Search by job ID, title, or URL..."
          className="w-full rounded-xl border border-border bg-surface py-2.5 pl-10 pr-4 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
      </div>

      {/* Table or empty */}
      {filteredForDisplay.length === 0 ? (
        <EmptyState icon={ListVideo} title="No jobs found"
          description={search ? "Try a different search term." : "No pipeline jobs yet."}
          action={<Button variant="primary" size="sm" onClick={() => { loadAddFormData(); setShowAdd(true); }}><Plus weight="bold" className="h-3.5 w-3.5" />Create Job</Button>} />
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
                  <tr key={job.job_id}
                    className="border-b border-border transition-colors hover:bg-primary/5 last:border-0 cursor-pointer"
                    onClick={() => navigate(`/jobs/${job.job_id}`)}>
                    <td className="px-4 py-3">
                      <div className="flex flex-col">
                        <span className="font-mono text-[11px] text-sky-600 dark:text-sky-400">{job.job_id?.slice(0, 12)}...</span>
                        <span className="mt-0.5 max-w-[240px] truncate text-xs text-content-muted">{job.title || "Untitled"}</span>
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      {job.source_url ? (
                        <span className="max-w-[200px] truncate text-xs text-content-muted block" title={job.source_url}>
                          {job.source_url.length > 40 ? job.source_url.slice(0, 40) + "..." : job.source_url}
                        </span>
                      ) : <span className="text-xs text-content-subtle">-</span>}
                    </td>
                    <td className="px-4 py-3"><Badge status={job.status} /></td>
                    <td className="px-4 py-3 text-xs text-content-muted">{job.created_at ? toVietnamTime(job.created_at) : "-"}</td>
                    <td className="px-4 py-3" onClick={(e) => e.stopPropagation()}>
                      <div className="flex items-center gap-1.5">
                        {["pending", "queued", "running"].includes(job.status) && (
                          <Button variant="ghost" size="sm" onClick={() => handleCancel(job.job_id)} title="Cancel">Cancel</Button>)}
                        <Button variant="ghost" size="sm" onClick={() => handleDelete(job.job_id)} className="text-rose-500 hover:text-rose-600" aria-label="Delete job">
                          <Trash2 weight="bold" className="h-3.5 w-3.5" /></Button>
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
