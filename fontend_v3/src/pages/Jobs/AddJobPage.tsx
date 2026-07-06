import { useState, useEffect, useCallback } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { Card, Button } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Plus,
  CheckSquare,
  LoaderCircle,
  Settings,
  ListVideo,
  X,
  Globe,
  Microphone,
  FilmSlate,
} from "../../lib/icons";
import {
  getRenderProfiles,
  getVoices,
  getUploadProfiles,
  createJob,
} from "../../lib/api";
import type { RenderProfile, VoiceItem, UploadProfile } from "../../lib/types";

/* ── Toggle switch ── */
function Toggle({ label, checked, onChange }: {
  label: string;
  checked: boolean;
  onChange: (v: boolean) => void;
}) {
  return (
    <label className="flex cursor-pointer items-center gap-3" onClick={() => onChange(!checked)}>
      <div className={`relative h-5 w-9 rounded-full transition-colors duration-200 ${checked ? "bg-primary" : "bg-border-strong"}`} role="switch" aria-checked={checked} tabIndex={0} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onChange(!checked); } }}>
        <div className={`absolute left-0.5 top-0.5 h-4 w-4 rounded-full bg-white shadow-sm transition-transform duration-200 ${checked ? "translate-x-4" : ""}`} />
      </div>
      <span className="text-sm text-content-muted">{label}</span>
    </label>
  );
}

/* ── Platform badge from URL ── */
function detectPlatform(url: string): string | null {
  if (!url) return null;
  if (/bilibili/i.test(url) || /bilibili\.com/i.test(url)) return "bilibili";
  if (/youtube/i.test(url) || /youtu\.be/i.test(url)) return "youtube";
  if (/tiktok/i.test(url) || /douyin/i.test(url)) return "tiktok";
  if (/facebook/i.test(url) || /fb\.com/i.test(url) || /fb\.watch/i.test(url)) return "facebook";
  if (/instagram/i.test(url)) return "instagram";
  return null;
}

/* ── Target channel card ── */
function TargetCard({
  profile,
  selected,
  onToggle,
}: {
  profile: UploadProfile;
  selected: boolean;
  onToggle: (id: string) => void;
}) {
  const isFb = (profile.platform || "").toLowerCase() === "facebook";
  const hasTarget = !isFb || Boolean(profile.facebook_role || profile?.fanpage_ready);

  return (
    <button
      type="button"
      onClick={() => hasTarget && onToggle(profile.id)}
      disabled={!hasTarget}
      className={`relative flex flex-col gap-2 rounded-xl border p-4 text-left text-sm transition-all duration-200 ${
        !hasTarget
          ? "cursor-not-allowed border-dashed border-border opacity-50"
          : selected
          ? "border-primary bg-primary/10 shadow-sm"
          : "border-border bg-surface hover:border-primary/40 hover:shadow-sm"
      }`}
    >
      {selected && (
        <span className="absolute right-2 top-2 text-primary">
          <CheckSquare weight="fill" className="h-4 w-4" />
        </span>
      )}
      <div className="flex items-center gap-2">
        <PlatformIcon platform={profile.platform ?? ""} size="sm" />
        <span className="font-semibold text-content">{profile.name || profile.id}</span>
      </div>
      {profile.facebook_role && (
        <span className="text-xs text-content-muted">Role: {profile.facebook_role}</span>
      )}
      {profile.fanpage_ready && (
        <span className="text-xs text-emerald-600 dark:text-emerald-400">Fanpage ready</span>
      )}
      {profile.language && (
        <span className="text-xs text-content-muted">
          Language: {profile.language.toUpperCase()}
        </span>
      )}
      {profile.schedule && (
        <span className="text-xs text-content-subtle">
          Schedule: {(profile.schedule.times ?? []).join(", ") || "unscheduled"}
        </span>
      )}
      {!hasTarget && (
        <span className="text-xs text-amber-600 dark:text-amber-400">Missing page target</span>
      )}
    </button>
  );
}

/* ── AddJobPage ── */
function AddJobPage() {
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [uploadProfiles, setUploadProfiles] = useState<UploadProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [success, setSuccess] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  /* ── Form state ── */
  const [url, setUrl] = useState("");
  const [jobTitle, setJobTitle] = useState("");
  const [downloadType, setDownloadType] = useState<"video" | "playlist" | "short_film">("video");
  const [renderProfileId, setRenderProfileId] = useState("");
  const [voiceId, setVoiceId] = useState("");
  const [targetChannels, setTargetChannels] = useState<string[]>([]);
  const [uploadImmediately, setUploadImmediately] = useState(false);
  const [removeVocals, setRemoveVocals] = useState(true);

  const platform = detectPlatform(url);

  const selectedLangs = targetChannels
    .map((id) => uploadProfiles.find((p) => p.id === id)?.language)
    .filter(Boolean) as string[];
  const isRemoteOnly = targetChannels.length > 0 && selectedLangs.some((l) => l !== 'vi');

  const filteredVoices = isRemoteOnly
    ? voices.filter((v) => (v.provider || '').toLowerCase().startsWith('remote'))
    : voices;

  const filteredRenderProfiles = isRemoteOnly
    ? renderProfiles.filter((rp) => {
        const tts = rp.config?.tts;
        if (!tts?.voice_id || !tts?.engine) return false;
        const voice = voices.find((v) => v.voice_id === tts.voice_id);
        if (!voice) return false;
        return (voice.provider || '').toLowerCase().startsWith('remote');
      })
    : renderProfiles;

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const [rp, v, up] = await Promise.all([
        getRenderProfiles(),
        getVoices(),
        getUploadProfiles(),
      ]);
      setRenderProfiles(rp as RenderProfile[]);
      setVoices(v as VoiceItem[]);
      setUploadProfiles(up as UploadProfile[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load form data");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { fetchData(); }, [fetchData]);

  const toggleTarget = useCallback((id: string) => {
    setTargetChannels((prev) => {
      const next = prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id];
      const langs = next.map((c) => uploadProfiles.find((p) => p.id === c)?.language).filter(Boolean) as string[];
      if (langs.some((l) => l !== 'vi')) {
        const match = voices.find((v) => (v.provider || '').toLowerCase() === 'remote_tts');
        setVoiceId(match ? (match.voice_id ?? '') : '');
        const compat = renderProfiles.find((rp) => {
          const t = rp.config?.tts;
          if (!t?.voice_id || !t?.engine) return false;
          const v = voices.find((vv) => vv.voice_id === t.voice_id);
          return v && (v.provider || '').toLowerCase() === 'remote_tts';
        });
        setRenderProfileId(compat ? String(compat.id ?? compat.name ?? '') : '');
      }
      return next;
    });
  }, [uploadProfiles, voices, renderProfiles]);

  const resetForm = useCallback(() => {
    setUrl("");
    setJobTitle("");
    setDownloadType("video");
    setRenderProfileId("");
    setVoiceId("");
    setTargetChannels([]);
    setUploadImmediately(false);
    setRemoveVocals(true);
    setSuccess(null);
    setError(null);
  }, []);

  const handleSubmit = useCallback(async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!url.trim()) {
      setError("URL is required");
      return;
    }
    let parsed: URL;
    try {
      parsed = new URL(url.trim());
    } catch (e) {
      console.warn("Invalid URL format:", e);
      setError("Invalid URL format");
      return;
    }
    if (!["http:", "https:"].includes(parsed.protocol)) {
      setError("URL must start with http:// or https://");
      return;
    }
    setError(null);
    setSuccess(null);
    setSubmitting(true);
    try {
      const payload = {
        source_url: url.trim(),
        title: jobTitle.trim() || undefined,
        download_type: downloadType,
        render_profile_id: renderProfileId || undefined,
        voice_id: voiceId || undefined,
        target_channels: targetChannels.length > 0 ? targetChannels : undefined,
        upload_immediately: uploadImmediately,
        remove_vocals: removeVocals,
      };
      const result = await createJob(payload);
      setSuccess(`Job created: ${(result as any)?.job_id ?? "OK"}`);
      resetForm();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to create job");
    } finally {
      setSubmitting(false);
    }
  }, [url, downloadType, renderProfileId, voiceId, targetChannels, uploadImmediately, removeVocals, resetForm]);

  if (loading) {
    return (
      <div className="space-y-6">
        <div className="flex items-center gap-2">
          <div className="h-5 w-5 rounded bg-surface-muted animate-pulse" />
          <div className="h-7 w-48 rounded bg-surface-muted animate-pulse" />
        </div>
        <div className="h-72 animate-pulse rounded-card bg-surface-muted" />
        <div className="h-48 animate-pulse rounded-card bg-surface-muted" />
      </div>
    );
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="mx-auto max-w-3xl space-y-6"
    >
      {/* Header */}
      <div className="flex items-center gap-2">
        <Plus weight="bold" className="h-5 w-5 text-primary" />
        <h1 className="text-lg font-semibold text-content">New Pipeline Job</h1>
      </div>

      {/* Messages */}
      <AnimatePresence>
        {success && (
          <motion.div
            initial={{ opacity: 0, y: -8 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -8 }}
            className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300"
            role="status" aria-live="polite"
          >
            <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
            {success}
            <button className="ml-auto" onClick={() => setSuccess(null)} aria-label="Dismiss success message"><X className="h-4 w-4" /></button>
          </motion.div>
        )}
      </AnimatePresence>
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300" role="alert">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        {/* Section 1 — Source */}
        <Card inset className="space-y-5 mb-6">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Globe weight="fill" className="h-4 w-4 text-content-subtle" />
              <h2 className="text-sm font-semibold text-content">Source</h2>
            </div>
            {platform && (
              <PlatformIcon platform={platform} size="sm" showLabel />
            )}
          </div>

          {/* URL + quick presets */}
          <div>
            <label className="mb-1 block text-xs font-medium text-content-muted">Source URL</label>
            <div className="relative">
              <Globe weight="bold" className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-content-subtle" />
              <input
                type="text"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://www.bilibili.com/video/BV1..."
                autoFocus
                className="w-full rounded-xl border border-border bg-surface pl-10 pr-4 py-2.5 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
          </div>
          <div>
            <label className="mb-1 block text-xs font-medium text-content-muted">Job Title (optional)</label>
            <input
              type="text"
              value={jobTitle}
              onChange={(e) => setJobTitle(e.target.value)}
              placeholder="Auto-detected from URL metadata if empty"
              className="w-full rounded-xl border border-border bg-surface px-3 py-2.5 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            />
          </div>

          {/* Row: download type + render profile + voice */}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">
                <span className="flex items-center gap-1">
                  <FilmSlate className="h-3 w-3" /> Download Type
                </span>
              </label>
              <select
                value={downloadType}
                onChange={(e) => setDownloadType(e.target.value as any)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="video">Video</option>
                <option value="playlist">Playlist / Series</option>
                <option value="short_film">Short Film</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">
                <span className="flex items-center gap-1">
                  <Settings className="h-3 w-3" /> Render Profile
                </span>
              </label>
              <select
                value={renderProfileId}
                onChange={(e) => setRenderProfileId(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">{isRemoteOnly ? 'Auto (remote TTS)' : 'Default'}</option>
                {filteredRenderProfiles.map((rp) => (
                  <option key={rp.id ?? rp.name} value={String(rp.id ?? rp.name)}>
                    {rp.name ?? rp.id}
                  </option>
                ))}
                {isRemoteOnly && renderProfiles.length > filteredRenderProfiles.length && (
                  <option value="" disabled className="text-content-subtle">
                    — {renderProfiles.length - filteredRenderProfiles.length} profiles filtered (need remote TTS) —
                  </option>
                )}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content-muted">
                <span className="flex items-center gap-1">
                  <Microphone className="h-3 w-3" /> Voice
                </span>
              </label>
              <select
                value={voiceId}
                onChange={(e) => setVoiceId(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Default</option>
                {filteredVoices.map((v) => (
                  <option key={v.id ?? v.voice_id} value={v.voice_id ?? String(v.id)}>
                    {v.name ?? v.voice_id ?? v.id}{v.provider ? ` (${v.provider})` : ''}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {/* Toggles */}
          <div className="flex flex-wrap gap-6 border-t border-border pt-4">
            <Toggle label="Upload immediately" checked={uploadImmediately} onChange={setUploadImmediately} />
            <div>
              {!isRemoteOnly && <Toggle label="Remove original vocals" checked={removeVocals} onChange={setRemoveVocals} />}
              <p className="text-xs text-content-subtle mt-1">Removes original speech audio before TTS dubbing.</p>
            </div>
          </div>
        </Card>

        {/* Section 2 — Upload Targets */}
        <Card inset className="space-y-4 mb-6">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <ListVideo weight="fill" className="h-4 w-4 text-content-subtle" />
              <h2 className="text-sm font-semibold text-content">Upload Targets</h2>
              {targetChannels.length > 0 && (
                <span className="inline-flex items-center rounded-full bg-surface-muted px-2.5 py-0.5 text-xs font-medium">
                  {targetChannels.length} selected
                </span>
              )}
            </div>
            {isRemoteOnly && (
              <p className="text-xs text-amber-600">Note: Non-Vietnamese targets may require different TTS settings.</p>
            )}
          </div>

          {uploadProfiles.length === 0 ? (
            <p className="text-sm text-content-muted">No upload profiles configured.</p>
          ) : (
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
              {uploadProfiles.map((p) => (
                <TargetCard
                  key={p.id}
                  profile={p}
                  selected={targetChannels.includes(p.id)}
                  onToggle={toggleTarget}
                />
              ))}
            </div>
          )}
        </Card>

        {/* Section 3 — Footer */}
        <div className="flex items-center justify-between gap-4">
          <Button variant="ghost" size="sm" type="button" onClick={resetForm} disabled={submitting}>
            Reset
          </Button>
          <div className="flex items-center gap-3">
            <span className="text-xs text-content-subtle">Click Create Job to submit</span>
            <Button variant="primary" size="lg" type="submit" disabled={submitting}>
              {submitting ? (
                <LoaderCircle weight="bold" className="h-4 w-4 animate-spin" />
              ) : (
                <Plus weight="bold" className="h-4 w-4" />
              )}
              {submitting ? "Creating..." : "Create Job"}
            </Button>
          </div>
        </div>
      </form>
    </motion.div>
  );
}

export { AddJobPage };
