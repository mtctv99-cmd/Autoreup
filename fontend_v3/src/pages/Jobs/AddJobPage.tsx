import { useState, useEffect, useCallback } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { Card, Button } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Plus, CheckSquare, LoaderCircle, X, Globe, ListVideo,
} from "../../lib/icons";
import {
  getUploadProfiles, createJob, getApiKey,
} from "../../lib/api";
import type { UploadProfile } from "../../lib/types";

type SourcePreview = {
  source: string;
  source_name: string;
  title?: string;
  episodes: { episode: number; title: string; identity: string }[];
};

function detectSourceName(value: string): string | null {
  try {
    const host = new URL(value.trim()).hostname.toLowerCase();
    if (host === "iqiyi.com" || host.endsWith(".iqiyi.com") || host === "qy.net" || host.endsWith(".qy.net")) return "iQIYI";
    if (host === "bilibili.com" || host.endsWith(".bilibili.com") || host === "b23.tv") return "Bilibili";
    return null;
  } catch { return null; }
}

/* ── Toggle ── */
function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="flex cursor-pointer items-center gap-2 text-xs text-content-muted hover:text-content" onClick={() => onChange(!checked)}>
      <div className={`relative h-4 w-7 rounded-full transition-colors ${checked ? "bg-primary" : "bg-border-strong"}`} role="switch" aria-checked={checked} tabIndex={0} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onChange(!checked); } }}>
        <div className={`absolute left-0.5 top-0.5 h-3 w-3 rounded-full bg-white shadow-sm transition-transform ${checked ? "translate-x-3.5" : ""}`} />
      </div>
      {label}
    </label>
  );
}

/* ── Target channel card ── */
function TargetCard({ profile, selected, onToggle }: { profile: UploadProfile; selected: boolean; onToggle: (id: string) => void }) {
  const hasTarget =
    profile.platform?.toLowerCase() !== "facebook" ||
    profile.facebook_role === "page" ||
    profile.fanpage_ready === true;
  return (
    <button
      type="button"
      onClick={() => hasTarget && onToggle(profile.id)}
      disabled={!hasTarget}
      className={`relative flex h-10 items-center gap-2 rounded-lg border px-2.5 text-left text-xs transition-all ${
        !hasTarget
          ? "cursor-not-allowed border-dashed border-border opacity-40"
          : selected
            ? "border-primary bg-primary/10 text-primary shadow-xs font-semibold"
            : "border-border bg-surface text-content hover:border-primary/40 hover:bg-surface-muted/50"
      }`}
    >
      <PlatformIcon platform={profile.platform ?? ""} size="sm" />
      <span className="truncate flex-1 font-medium">{profile.name || profile.id}</span>
      {selected && <CheckSquare weight="fill" className="h-3.5 w-3.5 shrink-0 text-primary" />}
    </button>
  );
}

function AddJobPage() {
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [success, setSuccess] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [url, setUrl] = useState("");
  const [detectedSource, setDetectedSource] = useState<string | null>(null);
  const [sourcePreview, setSourcePreview] = useState<SourcePreview | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [seriesMode, setSeriesMode] = useState(false);
  const [downloadType, setDownloadType] = useState<"video" | "playlist" | "short_film">("video");
  const [targetChannels, setTargetChannels] = useState<string[]>([]);
  const [uploadImmediately, setUploadImmediately] = useState(false);
  const [seriesTitleReuse, setSeriesTitleReuse] = useState(false);
  const [introTrimSeconds, setIntroTrimSeconds] = useState<number>(0);

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const up = await getUploadProfiles();
      setUploadProfiles(up as UploadProfile[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load form data");
    } finally { setLoading(false); }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  const fetchPreview = useCallback(async (value: string, signal: AbortSignal) => {
    const apiKey = getApiKey();
    const res = await fetch(`${import.meta.env.VITE_API_BASE_URL ?? ""}/api/v2/sources/preview`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(apiKey ? { "X-API-Key": apiKey } : {}) },
      body: JSON.stringify({ source_url: value }),
      signal,
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body?.detail ?? `HTTP ${res.status}`);
    setSourcePreview(body?.data ?? body);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const value = url.trim();
    const name = detectSourceName(value);
    setDetectedSource(name);
    setSourcePreview(null);
    setPreviewError(null);
    if (!name) return;
    const timer = setTimeout(() => {
      fetchPreview(value, controller.signal).catch((e: unknown) => {
        if (e instanceof DOMException && e.name === "AbortError") return;
        setPreviewError(e instanceof Error ? e.message : "Không tải được danh sách tập");
      });
    }, 500);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [url, fetchPreview]);

  const toggleTarget = useCallback((id: string) => {
    setTargetChannels((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id],
    );
  }, []);

  const resetForm = useCallback(() => {
    setUrl(""); setDownloadType("video"); setSeriesMode(false);
    setSourcePreview(null); setDetectedSource(null); setPreviewError(null);
    setTargetChannels([]); setUploadImmediately(false); setSeriesTitleReuse(false);
    setIntroTrimSeconds(0); setSuccess(null); setError(null);
  }, []);

  const handleSubmit = useCallback(async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!url.trim()) { setError("URL is required"); return; }
    try {
      const parsed = new URL(url.trim());
      if (!["http:", "https:"].includes(parsed.protocol)) { setError("URL must start with http:// or https://"); return; }
    } catch { setError("Invalid URL format"); return; }
    if (downloadType === "video" && targetChannels.length === 0) {
      setError("Vui lòng chọn ít nhất 1 Target Channel (kênh đăng) trước khi tạo job");
      return;
    }
    setError(null); setSuccess(null); setSubmitting(true);
    try {
      const result = await createJob({
        source_url: url.trim(), download_type: downloadType,
        target_channels: targetChannels.length > 0 ? targetChannels : undefined,
        upload_immediately: uploadImmediately, series_title_reuse: seriesTitleReuse,
        intro_trim_seconds: introTrimSeconds > 0 ? introTrimSeconds : undefined,
        series_mode: detectedSource === "iQIYI" && seriesMode ? "merge" : undefined,
      });
      setSuccess(`Job created: ${(result as any)?.job_id ?? "OK"}`);
      resetForm();
    } catch (e) { setError(e instanceof Error ? e.message : "Failed to create job"); }
    finally { setSubmitting(false); }
  }, [url, downloadType, targetChannels, uploadImmediately, seriesTitleReuse, introTrimSeconds, detectedSource, seriesMode, resetForm]);

  if (loading) return (
    <div className="space-y-4">
      <div className="h-7 w-40 animate-pulse rounded bg-surface-muted" />
      <div className="h-64 animate-pulse rounded-card bg-surface-muted" />
    </div>
  );

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} className="mx-auto max-w-4xl space-y-4">
      <AnimatePresence>
        {success && (
          <motion.div initial={{ opacity: 0, y: -8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }}
            className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300" role="status">
            <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
            <span className="flex-1">{success}</span>
            <button onClick={() => setSuccess(null)}><X className="h-4 w-4" /></button>
          </motion.div>
        )}
      </AnimatePresence>
      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-2.5 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <span className="flex-1">{error}</span>
          <button onClick={() => setError(null)}><X className="h-4 w-4" /></button>
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-4">
        <Card inset className="space-y-4">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Globe weight="fill" className="h-4 w-4 text-content-subtle" />
              <h2 className="text-sm font-semibold text-content">Source</h2>
            </div>
            <div className="flex items-center gap-4">
              {detectedSource === "iQIYI" && (
                <Toggle label="Gộp toàn bộ tập" checked={seriesMode} onChange={setSeriesMode} />
              )}
              <Toggle label="Upload immediately" checked={uploadImmediately} onChange={setUploadImmediately} />
              <Toggle label="Use series title" checked={seriesTitleReuse} onChange={setSeriesTitleReuse} />
            </div>
          </div>

          <div className="space-y-3">
            <input type="text" value={url} onChange={(e) => setUrl(e.target.value)}
              placeholder="https://www.iqiyi.com/album/... hoặc Bilibili" autoFocus
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none" />
            {detectedSource && (
              <div className="flex flex-wrap items-center gap-2 text-xs text-content-muted">
                <span className="rounded-full bg-primary/10 px-2 py-0.5 font-medium text-primary">Nguồn: {sourcePreview?.source_name ?? detectedSource}</span>
                {sourcePreview?.title && <span className="truncate">{sourcePreview.title}</span>}
                {previewError && <span className="text-rose-500">{previewError}</span>}
              </div>
            )}
            {(sourcePreview?.episodes?.length ?? 0) > 0 && (
              <div className="rounded-lg border border-border bg-surface-muted/30 p-2">
                <div className="mb-1 text-[10px] font-medium uppercase tracking-wider text-content-subtle">
                  Danh sách tập ({sourcePreview!.episodes.length})
                </div>
                <div className="max-h-28 space-y-0.5 overflow-y-auto text-xs text-content">
                  {sourcePreview!.episodes.slice(0, 20).map((ep) => (
                    <div key={ep.identity} className="flex gap-2 py-0.5">
                      <span className="w-8 shrink-0 text-content-subtle">{ep.episode}</span>
                      <span className="truncate">{ep.title || `Tập ${ep.episode}`}</span>
                    </div>
                  ))}
                  {sourcePreview!.episodes.length > 20 && (
                    <div className="text-content-subtle">… và {sourcePreview!.episodes.length - 20} tập khác</div>
                  )}
                </div>
              </div>
            )}
          </div>

          <div className="flex gap-4 pt-1">
            <div className="w-48">
              <label className="mb-1 block text-[10px] font-medium uppercase tracking-wider text-content-subtle">Type</label>
              <select value={downloadType} onChange={(e) => setDownloadType(e.target.value as any)}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none">
                <option value="video">Video</option>
                <option value="playlist">Playlist</option>
                <option value="short_film">Short Film</option>
              </select>
            </div>
            <div className="w-48">
              <label className="mb-1 block text-[10px] font-medium uppercase tracking-wider text-content-subtle">Trim intro (seconds)</label>
              <input
                type="number"
                min="0"
                step="0.5"
                value={introTrimSeconds || ""}
                onChange={(e) => setIntroTrimSeconds(Math.max(0, parseFloat(e.target.value) || 0))}
                placeholder="0"
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none"
              />
            </div>
          </div>
        </Card>

        <Card inset className="space-y-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <ListVideo weight="fill" className="h-4 w-4 text-content-subtle" />
              <h2 className="text-sm font-semibold text-content">Upload Targets</h2>
              {targetChannels.length > 0 && (
                <span className="rounded-full bg-surface-muted px-2 py-0.5 text-[10px] font-medium">{targetChannels.length}</span>
              )}
            </div>
          </div>
          {uploadProfiles.length === 0 ? (
            <p className="text-xs text-content-muted">No upload profiles configured.</p>
          ) : (
            <div className="grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-3">
              {[...uploadProfiles]
                .sort((a, b) => (a.platform || "").localeCompare(b.platform || "") || (a.name || a.id).localeCompare(b.name || b.id))
                .map((p) => (
                  <TargetCard key={p.id} profile={p} selected={targetChannels.includes(p.id)} onToggle={toggleTarget} />
                ))}
            </div>
          )}
        </Card>

        <div className="flex items-center justify-end gap-3">
          <Button variant="ghost" size="sm" type="button" onClick={resetForm} disabled={submitting}>Reset</Button>
          <Button variant="primary" type="submit" disabled={submitting}>
            {submitting ? <LoaderCircle weight="bold" className="h-4 w-4 animate-spin" /> : <Plus weight="bold" className="h-4 w-4" />}
            {submitting ? "Creating..." : "Create Job"}
          </Button>
        </div>
      </form>
    </motion.div>
  );
}

export { AddJobPage };
