import { useState, useEffect, useCallback } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { Card, Button, PageHeader } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Plus, CheckSquare, LoaderCircle, X, Globe, ListVideo,
} from "../../lib/icons";
import {
  getRenderProfiles, getVoices, getUploadProfiles, createJob,
} from "../../lib/api";
import type { RenderProfile, VoiceItem, UploadProfile } from "../../lib/types";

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
    <button type="button" onClick={() => hasTarget && onToggle(profile.id)} disabled={!hasTarget}
      className={`relative flex items-center gap-3 rounded-xl border p-3 text-left transition-all ${
        selected ? "border-primary bg-primary/10" : "border-border bg-surface hover:border-primary/40"
      } ${!hasTarget ? "opacity-40 cursor-not-allowed border-dashed" : ""}`}>
      {selected && <CheckSquare weight="fill" className="absolute right-2 top-2 h-3.5 w-3.5 text-primary" />}
      <PlatformIcon platform={profile.platform ?? ""} size="sm" />
      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium text-content truncate">{profile.name || profile.id}</p>
        <div className="flex gap-2 text-[10px] text-content-muted">
          {profile.language && <span>{profile.language.toUpperCase()}</span>}
          {profile.platform && <span>{profile.platform}</span>}
        </div>
      </div>
    </button>
  );
}

function AddJobPage() {
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [success, setSuccess] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [url, setUrl] = useState("");
  const [jobTitle, setJobTitle] = useState("");
  const [downloadType, setDownloadType] = useState<"video" | "playlist" | "short_film">("video");
  const [renderProfileId, setRenderProfileId] = useState("");
  const [voiceId, setVoiceId] = useState("");
  const [targetChannels, setTargetChannels] = useState<string[]>([]);
  const [uploadImmediately, setUploadImmediately] = useState(false);
  const [seriesTitleReuse, setSeriesTitleReuse] = useState(false);

  const selectedLangs = targetChannels.map((id) => uploadProfiles.find((p) => p.id === id)?.language).filter(Boolean) as string[];
  const isRemoteOnly = targetChannels.length > 0 && selectedLangs.some((l) => l !== "vi");

  const filteredVoices = isRemoteOnly
    ? voices.filter((v) => (v.provider || "").toLowerCase().startsWith("remote"))
    : voices;

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const [rp, v, up] = await Promise.all([getRenderProfiles(), getVoices(), getUploadProfiles()]);
      setRenderProfiles(rp as RenderProfile[]);
      setVoices(v as VoiceItem[]);
      setUploadProfiles(up as UploadProfile[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load form data");
    } finally { setLoading(false); }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  const toggleTarget = useCallback((id: string) => {
    setTargetChannels((prev) => {
      const next = prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id];
      // Auto-fill render_profile_id + voice_id from first selected channel
      const channel = next.length > 0 ? uploadProfiles.find((p) => p.id === next[0]) : undefined;
      if (channel) {
        if (channel.render_profile_id) setRenderProfileId(channel.render_profile_id);
        if (channel.voice_id) setVoiceId(channel.voice_id);
      }
      return next;
    });
  }, [uploadProfiles]);

  const resetForm = useCallback(() => {
    setUrl(""); setJobTitle(""); setDownloadType("video"); setRenderProfileId(""); setVoiceId("");
    setTargetChannels([]); setUploadImmediately(false); setSeriesTitleReuse(false); setSuccess(null); setError(null);
  }, []);

  const handleSubmit = useCallback(async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!url.trim()) { setError("URL is required"); return; }
    try {
      const parsed = new URL(url.trim());
      if (!["http:", "https:"].includes(parsed.protocol)) { setError("URL must start with http:// or https://"); return; }
    } catch { setError("Invalid URL format"); return; }
    setError(null); setSuccess(null); setSubmitting(true);
    try {
      const result = await createJob({
        source_url: url.trim(), title: jobTitle.trim() || undefined, download_type: downloadType,
        render_profile_id: renderProfileId || undefined, voice_id: voiceId || undefined,
        target_channels: targetChannels.length > 0 ? targetChannels : undefined,
        upload_immediately: uploadImmediately, series_title_reuse: seriesTitleReuse,
      });
      setSuccess(`Job created: ${(result as any)?.job_id ?? "OK"}`);
      resetForm();
    } catch (e) { setError(e instanceof Error ? e.message : "Failed to create job"); }
    finally { setSubmitting(false); }
  }, [url, downloadType, renderProfileId, voiceId, targetChannels, uploadImmediately, seriesTitleReuse, resetForm]);

  if (loading) return (
    <div className="space-y-4">
      <div className="h-7 w-40 animate-pulse rounded bg-surface-muted" />
      <div className="h-64 animate-pulse rounded-card bg-surface-muted" />
    </div>
  );

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} className="mx-auto max-w-4xl space-y-5">
      <PageHeader title="New pipeline job" description="Nhập nguồn, chọn render profile, voice và kênh upload cho một job mới." />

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
          <div className="flex items-center gap-2">
            <Globe weight="fill" className="h-4 w-4 text-content-subtle" />
            <h2 className="text-sm font-semibold text-content">Source</h2>
          </div>

          <div className="space-y-3">
            <input type="text" value={url} onChange={(e) => {
              setUrl(e.target.value);
              const val = e.target.value.trim();
              if (/https?:\/\/(www\.)?bilibili\.com\/(video\/)?BV[\w]+.*[?&](p=(\d+|series)|series_id=|season_id=)/i.test(val) || /\/video\/BV[\w]+\/[^?]*\?p=\d+/i.test(val)) {
                setDownloadType("playlist");
              }
            }}
              placeholder="https://www.bilibili.com/video/BV1..." autoFocus
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none" />
            <input type="text" value={jobTitle} onChange={(e) => setJobTitle(e.target.value)}
              placeholder="Job title (auto-detected if empty)"
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none" />
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-4">
            <div>
              <label className="mb-1 block text-[10px] font-medium uppercase tracking-wider text-content-subtle">Type</label>
              <select value={downloadType} onChange={(e) => setDownloadType(e.target.value as any)}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none">
                <option value="video">Video</option>
                <option value="playlist">Playlist</option>
                <option value="short_film">Short Film</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-medium uppercase tracking-wider text-content-subtle">Render Profile</label>
              <select value={renderProfileId} onChange={(e) => setRenderProfileId(e.target.value)}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none">
                <option value="">{targetChannels.length > 0 ? "From channel" : "Default"}</option>
                {renderProfiles.map((rp) => (
                  <option key={rp.id ?? rp.name} value={String(rp.id ?? rp.name)}>{rp.name ?? rp.id}</option>
                ))}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-medium uppercase tracking-wider text-content-subtle">Voice</label>
              <select value={voiceId} onChange={(e) => setVoiceId(e.target.value)}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none">
                <option value="">{targetChannels.length > 0 ? "From channel" : "Default"}</option>
                {filteredVoices.map((v) => (
                  <option key={v.id ?? v.voice_id} value={v.voice_id ?? String(v.id)}>
                    {v.name ?? v.voice_id ?? v.id}{v.provider ? ` (${v.provider})` : ""}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-2 justify-end pb-1">
              <Toggle label="Upload immediately" checked={uploadImmediately} onChange={setUploadImmediately} />
              <Toggle label="Use series title" checked={seriesTitleReuse} onChange={setSeriesTitleReuse} />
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
              {uploadProfiles.map((p) => (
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
