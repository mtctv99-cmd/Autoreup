import { useState, useEffect, useCallback } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { motion } from "framer-motion";
import { stageLabel } from "./outputs";
import { Card, Button, Badge, SkeletonTable, EmptyState } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Search,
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
  getUploadProfiles,
  toVietnamTime,
} from "../../lib/api";
import type { Job, UploadProfile } from "../../lib/types";

/* ── Target channel card ── */
function TargetCard({ profile, selected, onToggle }: {
  profile: UploadProfile; selected: boolean; onToggle: (id: string) => void;
}) {
  const isFacebook = (profile.platform || "").toLowerCase() === "facebook";
  const hasTarget = !isFacebook || Boolean(profile.facebook_role || profile?.fanpage_ready);
  return (
    <button
      type="button"
      onClick={() => hasTarget && onToggle(profile.id)}
      aria-pressed={selected}
      disabled={!hasTarget}
      className={`relative flex min-h-12 items-center gap-2 rounded-lg border px-2.5 text-left text-xs transition-colors ${
        !hasTarget
          ? "cursor-not-allowed border-dashed border-border opacity-40"
          : selected
            ? "border-primary bg-primary/10 text-primary font-semibold"
            : "border-border bg-surface text-content hover:border-primary/40 hover:bg-surface-muted/50"
      }`}
    >
      <PlatformIcon platform={profile.platform ?? ""} size="sm" />
      <span className="min-w-0 flex-1 font-medium">
        <span className="block truncate">{profile.name || profile.id}</span>
        <span className="block truncate text-[10px] text-content-muted">
          {profile.language?.toUpperCase() || "Tự động"} · {profile.separate_vocals ? "Tách giọng gốc" : "Giữ âm gốc"}
        </span>
      </span>
      {selected && <CheckSquare weight="fill" className="h-3.5 w-3.5 shrink-0 text-primary" />}
    </button>
  );
}

function JobListPage() {
  const navigate = useNavigate();
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [searchParams] = useSearchParams();
  const statusFilter = searchParams.get("status");

  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(true);
  const pageSize = 20;

  /* ── Quick add job ── */
  const [showAdd, setShowAdd] = useState(false);
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [addUrl, setAddUrl] = useState("");
  const [addType, setAddType] = useState<"video" | "playlist" | "short_film">("video");
  const [addTargets, setAddTargets] = useState<string[]>([]);
  const [addUploadNow, setAddUploadNow] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [addSuccess, setAddSuccess] = useState<string | null>(null);

  const loadAddFormData = useCallback(async () => {
    const up = await getUploadProfiles().catch((err) => { console.warn("Failed to load upload profiles:", err); return []; });
    setUploadProfiles(up as UploadProfile[]);
  }, []);

  const fetchJobs = useCallback(async (reset = false) => {
    try {
      setError(null);
      if (reset) setLoading(true);
      // Always read current state inside callback to avoid stale closure.
      // reset=true → page=1; otherwise use the latest page.
      const currentPage = reset ? 1 : page;
      const result = await getJobs({ page: currentPage, page_size: pageSize, status: statusFilter || undefined });
      const data = result as Job[];
      if (reset) { setJobs(data); } else { setJobs((prev) => [...prev, ...data]); }
      setHasMore(data.length >= pageSize);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load jobs");
    } finally {
      setLoading(false);
    }
  }, [page, statusFilter]);

  useEffect(() => {
    setPage(1);
    setHasMore(true);
    const id = setTimeout(() => fetchJobs(true), 0);
    return () => clearTimeout(id);
  }, [fetchJobs]);

  useEffect(() => { if (page > 1) fetchJobs(false); }, [page, fetchJobs]);

  const toggleTarget = useCallback((id: string) => {
    setAddTargets((prev) => prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id]);
  }, []);

  const nav = useNavigate();

  const handleCreateJob = useCallback(async () => {
    if (!addUrl.trim()) return;
    setSubmitting(true); setError(null); setAddSuccess(null);
    try {
      const payload = {
        source_url: addUrl.trim(),
        download_type: addType,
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
  }, [addUrl, addType, addTargets, addUploadNow, fetchJobs]);

  const handleDelete = useCallback(async (jobId: string) => {
    try { await deleteJob(jobId); setJobs((prev) => prev.filter((j) => j.job_id !== jobId)); }
    catch (e) { setError(e instanceof Error ? e.message : "Delete failed"); }
  }, []);

  const handleCancel = useCallback(async (jobId: string) => {
    try { await cancelJob(jobId); setJobs((prev) => prev.map((j) => j.job_id === jobId ? { ...j, status: "cancelled" } : j)); }
    catch (e) { setError(e instanceof Error ? e.message : "Cancel failed"); }
  }, []);

  const loadMore = useCallback(() => { setPage((prev) => prev + 1); }, []);
  const filteredForDisplay = jobs.filter((j) => {
    if (statusFilter && (j.status || "").toLowerCase() !== statusFilter.toLowerCase()) {
      return false;
    }
    if (search) {
      const q = search.toLowerCase();
      return Boolean(
        (j.job_id && j.job_id.toLowerCase().includes(q)) ||
        (j.title && j.title.toLowerCase().includes(q)) ||
        (j.source_url && j.source_url.toLowerCase().includes(q))
      );
    }
    return true;
  });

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
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} className="space-y-4">
      {/* ── Header Toolbar (Add Job + Search) ── */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-bento border border-border/80 bg-surface p-3">
        <div className="relative flex-1 min-w-[200px] max-w-md">
          <Search weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
          <input type="text" value={search} onChange={(e) => setSearch(e.target.value)}
            placeholder="Search by job ID, title, or URL..."
            className="w-full rounded-xl border border-border bg-surface py-1.5 pl-9 pr-4 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
        </div>
        <Button size="sm" variant="primary" onClick={() => { loadAddFormData(); setShowAdd(!showAdd); }}>
          <Plus weight="bold" className="h-3.5 w-3.5" />
          {showAdd ? "Close" : "Add Job"}
        </Button>
      </div>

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
              <div className="mb-1 flex items-center justify-between">
                <label className="block text-xs font-medium text-content-muted">Source URL</label>
                <label className="flex cursor-pointer items-center gap-1.5 text-xs text-content-muted hover:text-content">
                  <input type="checkbox" checked={addUploadNow} onChange={(e) => setAddUploadNow(e.target.checked)}
                    className="h-3.5 w-3.5 rounded border-border text-primary focus:ring-primary/30" />
                  Upload immediately
                </label>
              </div>
              <input type="text" value={addUrl} onChange={(e) => setAddUrl(e.target.value)}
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

          {uploadProfiles.length > 0 && (
            <div>
              <label className="mb-1.5 block text-xs font-medium text-content-muted">Kênh xuất video</label>
              {addTargets.length > 1 && <p className="mb-2 text-xs text-content-muted">{addTargets.length} bản xuất riêng. Các kênh dùng chung video đã làm sạch khi có cùng thiết lập xóa.</p>}
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3">
                {[...uploadProfiles]
                  .sort((a, b) => (a.platform || "").localeCompare(b.platform || "") || (a.name || a.id).localeCompare(b.name || b.id))
                  .map((p) => <TargetCard key={p.id} profile={p} selected={addTargets.includes(p.id)} onToggle={toggleTarget} />)}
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
                <tr className="border-b border-border text-[10px] font-semibold uppercase text-content-subtle">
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
                        <span className="mt-0.5 max-w-[240px] truncate text-xs font-medium text-content" title={job.title || job.translated_title || job.original_title || "Untitled"}>
                          {job.title || job.translated_title || job.original_title || "Untitled"}
                        </span>
                        {job.original_title && job.translated_title && job.original_title !== job.translated_title && (
                          <span className="max-w-[240px] truncate text-[10px] text-content-muted" title={job.original_title}>
                            {job.original_title}
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="px-4 py-3">
                      {job.source_url ? (
                        <span className="max-w-[200px] truncate text-xs text-content-muted block" title={job.source_url}>
                          {job.source_url.length > 40 ? job.source_url.slice(0, 40) + "..." : job.source_url}
                        </span>
                      ) : <span className="text-xs text-content-subtle">-</span>}
                    </td>
                    <td className="px-4 py-3">
                      <Badge status={job.status} />
                      {!!job.outputs?.length && <div className="mt-1 text-xs text-content-muted">{job.outputs.length} bản xuất</div>}
                      {job.current_stage && <div className="mt-1 text-xs text-content-muted">{stageLabel(job.current_stage)}</div>}
                    </td>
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
