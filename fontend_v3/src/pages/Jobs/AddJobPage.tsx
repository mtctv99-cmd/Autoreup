import { useState, useEffect, useCallback } from "react";
import { Card, Button, Badge } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Plus,
  CheckSquare,
  LoaderCircle,
  Settings,
  ListVideo,
  X,
} from "../../lib/icons";
import {
  getRenderProfiles,
  getVoices,
  getUploadProfiles,
  createJob,
} from "../../lib/api";
import type { RenderProfile, VoiceItem, UploadProfile } from "../../lib/types";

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
  const hasTarget = Boolean(profile.facebook_role || profile?.fanpage_ready);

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
        <div className="flex items-center gap-2"><PlatformIcon platform={profile.platform ?? ''} size="sm" /> <span className="font-semibold text-content">{profile.name || profile.id}</span></div>
        {profile.platform && (
          <PlatformIcon platform={profile.platform} showLabel size="sm" />
        )}
      </div>
      {profile.facebook_role && (
        <span className="text-xs text-content-muted">Role: {profile.facebook_role}</span>
      )}
      {profile.fanpage_ready && (
        <span className="text-xs text-emerald-600 dark:text-emerald-400">Fanpage ready</span>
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
  const [downloadType, setDownloadType] = useState<"video" | "playlist" | "short_film">("video");
  const [renderProfileId, setRenderProfileId] = useState("");
  const [voiceId, setVoiceId] = useState("");
  const [targetChannels, setTargetChannels] = useState<string[]>([]);
  const [uploadImmediately, setUploadImmediately] = useState(false);
  const [removeVocals, setRemoveVocals] = useState(true);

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
    setTargetChannels((prev) =>
      prev.includes(id) ? prev.filter((c) => c !== id) : [...prev, id],
    );
  }, []);

  const resetForm = useCallback(() => {
    setUrl("");
    setDownloadType("video");
    setRenderProfileId("");
    setVoiceId("");
    setTargetChannels([]);
    setUploadImmediately(false);
    setRemoveVocals(false);
    setSuccess(null);
    setError(null);
  }, []);

  const handleSubmit = useCallback(async () => {
    if (!url.trim()) {
      setError("URL is required");
      return;
    }
    setError(null);
    setSuccess(null);
    setSubmitting(true);
    try {
      const payload = {
        source_url: url.trim(),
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
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <div className="h-64 animate-pulse rounded-card bg-surface-muted" />
        <div className="h-48 animate-pulse rounded-card bg-surface-muted" />
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold text-content">Add Pipeline Job</h1>
      </div>

      {success && (
        <div className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
          {success}
          <button className="ml-auto" onClick={() => setSuccess(null)}><X className="h-4 w-4" /></button>
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}

      {/* Section 1 — Source */}
      <Card inset className="space-y-4">
        <div className="flex items-center gap-2">
          <Settings weight="fill" className="h-4 w-4 text-content-subtle" />
          <h2 className="text-sm font-semibold text-content">Source</h2>
        </div>

        <div className="space-y-3">
          {/* URL */}
          <div>
            <label className="mb-1 block text-xs font-medium text-content-muted">Source URL</label>
            <input
              type="text"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://www.bilibili.com/video/BV1..."
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            />
          </div>

          {/* Download type */}
          <div>
            <label className="mb-1 block text-xs font-medium text-content-muted">Download Type</label>
            <select
              value={downloadType}
              onChange={(e) => setDownloadType(e.target.value as any)}
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            >
              <option value="video">Video</option>
              <option value="playlist">Playlist / Series</option>
              <option value="short_film">Short Film</option>
            </select>
          </div>

          {/* Render profile */}
          <div>
            <label className="mb-1 block text-xs font-medium text-content-muted">Render Profile</label>
            <select
              value={renderProfileId}
              onChange={(e) => setRenderProfileId(e.target.value)}
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            >
              <option value="">Default</option>
              {renderProfiles.map((rp) => (
                <option key={rp.id ?? rp.name} value={String(rp.id ?? rp.name)}>
                  {rp.name ?? rp.id}
                </option>
              ))}
            </select>
          </div>

          {/* Voice */}
          <div>
            <label className="mb-1 block text-xs font-medium text-content-muted">Voice</label>
            <select
              value={voiceId}
              onChange={(e) => setVoiceId(e.target.value)}
              className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            >
              <option value="">Default</option>
              {voices.map((v) => (
                <option key={v.id ?? v.voice_id} value={v.voice_id ?? String(v.id)}>
                  {v.name ?? v.voice_id ?? v.id}
                </option>
              ))}
            </select>
          </div>

          {/* Checkboxes */}
          <div className="flex flex-wrap gap-4">
            <label className="flex items-center gap-2 text-sm text-content-muted">
              <input
                type="checkbox"
                checked={uploadImmediately}
                onChange={(e) => setUploadImmediately(e.target.checked)}
                className="rounded border-border text-primary focus:ring-primary/30"
              />
              Upload immediately
            </label>
            <label className="flex items-center gap-2 text-sm text-content-muted">
              <input
                type="checkbox"
                checked={removeVocals}
                onChange={(e) => setRemoveVocals(e.target.checked)}
                className="rounded border-border text-primary focus:ring-primary/30"
              />
              Remove vocals
            </label>
          </div>
        </div>
      </Card>

      {/* Section 2 — Upload Targets */}
      <Card inset className="space-y-4">
        <div className="flex items-center gap-2">
          <ListVideo weight="fill" className="h-4 w-4 text-content-subtle" />
          <h2 className="text-sm font-semibold text-content">Upload Targets</h2>
          {targetChannels.length > 0 && (
            <Badge status={`${targetChannels.length} selected`} />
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
        <Button variant="ghost" size="sm" onClick={resetForm} disabled={submitting}>
          Reset form
        </Button>
        <Button variant="primary" size="lg" onClick={handleSubmit} disabled={submitting}>
          {submitting ? (
            <LoaderCircle weight="bold" className="h-4 w-4 animate-spin" />
          ) : (
            <Plus weight="bold" className="h-4 w-4" />
          )}
          {submitting ? "Creating..." : "Create Job"}
        </Button>
      </div>
    </div>
  );
}

export { AddJobPage };
