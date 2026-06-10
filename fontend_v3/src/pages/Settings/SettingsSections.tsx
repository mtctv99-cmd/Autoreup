import { useState, useEffect, useRef, type FormEvent } from "react";
import {
  Card,
  CardTitle,
  CardHeader,
  Button,
  Badge,
  SkeletonPanel,
  EmptyState,
  Field,
  inputClass,
} from "../../components/ui";
import {
  Microphone,
  Palette,
  QrCode,
  Save,
  Plus,
  Trash2,
  ExternalLink,
  RefreshCw,
} from "../../lib/icons";
import {
  apiRequest,
  getBrowserProfiles,
  openBrowserProfile,
  getVoices,
  getRenderProfiles,
} from "../../lib/api";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import { BilibiliLoginCard } from "../../components/BilibiliLoginCard";

/* ───────────────────────────────────────────
   Types
   ─────────────────────────────────────────── */

interface Voice {
  voice_id: string;
  name: string;
  language?: string;
  provider: string;
}

interface CreateVoiceResponse {
  voice_id: string;
  name: string;
  provider: string;
}

interface RenderProfile {
  id: string;
  name: string;
  resolution_w: number;
  resolution_h: number;
  fps: number;
  orientation: string;
  voice_id?: string;
  subtitle_enabled: boolean;
  logo_enabled: boolean;
}

interface BrowserProfile {
  id: string;
  name: string;
  platform: string;
  type: string;
  status: string;
}

/* ───────────────────────────────────────────
   TTSSection
   ─────────────────────────────────────────── */

const ENGINE_OPTIONS = [
  { value: "f5", label: "F5 TTS" },
  { value: "omnivoice", label: "OmniVoice" },
  { value: "tiktok", label: "TikTok" },
  { value: "edge", label: "Edge TTS" },
  { value: "gtts", label: "Google TTS" },
] as const;

function TTSSection() {
  const [voices, setVoices] = useState<Voice[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [name, setName] = useState("");
  const [engine, setEngine] = useState<string>("f5");
  const [language, setLanguage] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [transcript, setTranscript] = useState("");

  const fileRef = useRef<HTMLInputElement>(null);

  const fetchVoices = () => {
    setLoading(true);
    getVoices()
      .then(r => setVoices(r as Voice[]))
      .catch(() => {})
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    fetchVoices();
  }, []);

  const handleCreate = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);
    const fd = new FormData();
    fd.append("name", name.trim());
    fd.append("engine", engine);
    if (engine === "omnivoice" && language) fd.append("language", language);
    if (file) fd.append("audio", file);
    if (transcript.trim()) fd.append("text", transcript.trim());

    try {
      await apiRequest<CreateVoiceResponse>("/api/v2/voices/create", {
        method: "POST",
        body: fd,
        headers: {},
      });
      setName("");
      setEngine("f5");
      setLanguage("");
      setFile(null);
      setTranscript("");
      if (fileRef.current) fileRef.current.value = "";
      await fetchVoices();
    } catch {
      /* keep form as-is */
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (voiceId: string) => {
    try {
      await apiRequest<void>(`/api/v2/voices/${voiceId}`, { method: "DELETE" });
      setVoices((prev) => prev.filter((v) => v.voice_id !== voiceId));
    } catch {
      /* ignore */
    }
  };

  if (loading) return <SkeletonPanel lines={6} />;

  return (
    <Card inset>
      <CardHeader>
        <CardTitle>TTS Voices</CardTitle>
        <Button variant="ghost" size="sm" onClick={fetchVoices}>
          <RefreshCw size={14} />
          Refresh
        </Button>
      </CardHeader>

      {/* ── Voice list ── */}
      {voices.length === 0 ? (
        <EmptyState
          icon={Microphone}
          title="No voices yet"
          description="Create a voice clone below to get started."
        />
      ) : (
        <div className="mt-4 overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-border text-xs font-semibold text-content-subtle uppercase tracking-wider">
                <th className="py-2 pr-4">Voice ID</th>
                <th className="py-2 pr-4">Name</th>
                <th className="py-2 pr-4">Language</th>
                <th className="py-2 pr-4">Provider</th>
                <th className="py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {voices.map((v) => (
                <tr key={v.voice_id} className="border-b border-border/50">
                  <td className="py-2 pr-4 font-mono text-xs text-content-subtle">
                    {v.voice_id.length > 12 ? `${v.voice_id.slice(0, 12)}...` : v.voice_id}
                  </td>
                  <td className="py-2 pr-4 font-medium text-content">
                    {v.name}
                  </td>
                  <td className="py-2 pr-4 text-content-muted">
                    {v.language ?? "-"}
                  </td>
                  <td className="py-2 pr-4">
                    <Badge status={v.provider} />
                  </td>
                  <td className="py-2 text-right">
                    <Button
                      variant="danger"
                      size="sm"
                      onClick={() => handleDelete(v.voice_id)}
                    >
                      <Trash2 size={14} />
                      Delete
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* ── Create voice clone form ── */}
      <form onSubmit={handleCreate} className="mt-6 space-y-4 border-t border-border pt-6">
        <p className="text-sm font-semibold text-content">Create voice clone</p>

        <Field label="Name" required>
          <input
            className={inputClass}
            placeholder="My custom voice"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </Field>

        <Field label="Engine" required>
          <select
            className={inputClass}
            value={engine}
            onChange={(e) => setEngine(e.target.value)}
          >
            {ENGINE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </Field>

        {engine === "omnivoice" && (
          <Field label="Language">
            <input
              className={inputClass}
              placeholder="e.g. vi, en, zh"
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
            />
          </Field>
        )}

        <Field label="Audio file (optional)">
          <input
            ref={fileRef}
            type="file"
            accept="audio/*"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            className="text-sm text-content file:mr-3 file:rounded-xl file:border-0 file:bg-primary file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-primary-contrast"
          />
        </Field>

        <Field label="Transcript (optional)">
          <textarea
            className={`${inputClass} min-h-[72px] resize-y`}
            placeholder="Transcription of the audio file..."
            value={transcript}
            onChange={(e) => setTranscript(e.target.value)}
          />
        </Field>

        <div className="flex justify-end">
          <Button type="submit" disabled={saving || !name.trim()}>
            {saving ? (
              <>
                <RefreshCw size={14} className="animate-spin" />
                Saving...
              </>
            ) : (
              <>
                <Plus size={14} />
                Create voice
              </>
            )}
          </Button>
        </div>
      </form>

      {/* ── Test voice (future) ── */}
      <div className="mt-6 border-t border-border pt-6">
        <p className="text-sm font-semibold text-content">Test voice</p>
        <p className="mt-1 text-xs text-content-subtle">
          Voice testing will be available in a future update.
        </p>
      </div>
    </Card>
  );
}

/* ───────────────────────────────────────────
   RenderStudioSection
   ─────────────────────────────────────────── */

function RenderStudioSection() {
  const [profiles, setProfiles] = useState<RenderProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [showAddForm, setShowAddForm] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);

  /* form fields */
  const [name, setName] = useState("");
  const [resolutionW, setResolutionW] = useState(1920);
  const [resolutionH, setResolutionH] = useState(1080);
  const [fps, setFps] = useState(30);
  const [orientation, setOrientation] = useState("landscape");
  const [voiceId, setVoiceId] = useState("");
  const [subtitleEnabled, setSubtitleEnabled] = useState(true);
  const [logoEnabled, setLogoEnabled] = useState(false);

  const fetchProfiles = () => {
    setLoading(true);
    getRenderProfiles()
      .then(r => setProfiles(r as RenderProfile[]))
      .catch(() => {})
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    fetchProfiles();
  }, []);

  const resetForm = () => {
    setName("");
    setResolutionW(1920);
    setResolutionH(1080);
    setFps(30);
    setOrientation("landscape");
    setVoiceId("");
    setSubtitleEnabled(true);
    setLogoEnabled(false);
    setShowAddForm(false);
    setEditingId(null);
  };

  const openEdit = (p: RenderProfile) => {
    setName(p.name);
    setResolutionW(p.resolution_w);
    setResolutionH(p.resolution_h);
    setFps(p.fps);
    setOrientation(p.orientation);
    setVoiceId(p.voice_id ?? "");
    setSubtitleEnabled(p.subtitle_enabled);
    setLogoEnabled(p.logo_enabled);
    setEditingId(p.id);
    setShowAddForm(true);
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);

    const body = {
      name: name.trim(),
      resolution_w: resolutionW,
      resolution_h: resolutionH,
      fps,
      orientation,
      voice_id: voiceId || null,
      subtitle_enabled: subtitleEnabled,
      logo_enabled: logoEnabled,
    };

    try {
      if (editingId) {
        await apiRequest<void>(`/api/render-profiles/${editingId}`, {
          method: "PATCH",
          body: JSON.stringify(body),
        });
      } else {
        await apiRequest<RenderProfile>("/api/render-profiles", {
          method: "POST",
          body: JSON.stringify(body),
        });
      }
      resetForm();
      await fetchProfiles();
    } catch {
      /* keep form */
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await apiRequest<void>(`/api/render-profiles/${id}`, { method: "DELETE" });
      setProfiles((prev) => prev.filter((p) => p.id !== id));
    } catch {
      /* ignore */
    }
  };

  if (loading) return <SkeletonPanel lines={6} />;

  return (
    <Card inset>
      <CardHeader>
        <CardTitle>Render Studio</CardTitle>
        <Button
          variant="secondary"
          size="sm"
          onClick={() => {
            resetForm();
            setShowAddForm(!showAddForm);
          }}
        >
          <Plus size={14} />
          {showAddForm ? "Close" : "Add profile"}
        </Button>
      </CardHeader>

      {/* ── Add / Edit form ── */}
      {showAddForm && (
        <form
          onSubmit={handleSubmit}
          className="mb-6 rounded-xl border border-border bg-surface-muted p-4 space-y-4"
        >
          <p className="text-sm font-semibold text-content">
            {editingId ? "Edit profile" : "New profile"}
          </p>

          <Field label="Name" required>
            <input
              className={inputClass}
              placeholder="1080p landscape"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </Field>

          <div className="grid grid-cols-2 gap-4">
            <Field label="Width (px)" required>
              <input
                className={inputClass}
                type="number"
                min={1}
                value={resolutionW}
                onChange={(e) => setResolutionW(Number(e.target.value))}
              />
            </Field>
            <Field label="Height (px)" required>
              <input
                className={inputClass}
                type="number"
                min={1}
                value={resolutionH}
                onChange={(e) => setResolutionH(Number(e.target.value))}
              />
            </Field>
          </div>

          <div className="grid grid-cols-2 gap-4">
            <Field label="FPS" required>
              <input
                className={inputClass}
                type="number"
                min={1}
                value={fps}
                onChange={(e) => setFps(Number(e.target.value))}
              />
            </Field>
            <Field label="Orientation" required>
              <select
                className={inputClass}
                value={orientation}
                onChange={(e) => setOrientation(e.target.value)}
              >
                <option value="landscape">Landscape</option>
                <option value="portrait">Portrait</option>
              </select>
            </Field>
          </div>

          <Field label="Voice ID (optional)">
            <input
              className={inputClass}
              placeholder="Leave blank for default"
              value={voiceId}
              onChange={(e) => setVoiceId(e.target.value)}
            />
          </Field>

          <div className="flex flex-wrap gap-6">
            <label className="flex items-center gap-2 text-sm text-content">
              <input
                type="checkbox"
                checked={subtitleEnabled}
                onChange={(e) => setSubtitleEnabled(e.target.checked)}
                className="rounded border-border"
              />
              Subtitles
            </label>
            <label className="flex items-center gap-2 text-sm text-content">
              <input
                type="checkbox"
                checked={logoEnabled}
                onChange={(e) => setLogoEnabled(e.target.checked)}
                className="rounded border-border"
              />
              Logo
            </label>
          </div>

          <div className="flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={resetForm}>
              Cancel
            </Button>
            <Button type="submit" size="sm" disabled={saving || !name.trim()}>
              {saving ? (
                <>
                  <RefreshCw size={14} className="animate-spin" />
                  Saving...
                </>
              ) : (
                <>
                  <Save size={14} />
                  {editingId ? "Update" : "Create"}
                </>
              )}
            </Button>
          </div>
        </form>
      )}

      {/* ── Profile cards ── */}
      {profiles.length === 0 ? (
        <EmptyState
          icon={Palette}
          title="No render profiles"
          description="Add a profile to define resolution, orientation, and overlay settings."
          action={
            <Button
              size="sm"
              onClick={() => {
                resetForm();
                setShowAddForm(true);
              }}
            >
              <Plus size={14} />
              Add profile
            </Button>
          }
        />
      ) : (
        <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {profiles.map((p) => (
            <div
              key={p.id}
              className="rounded-card border border-border bg-surface p-4 space-y-3"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="text-sm font-semibold text-content truncate">
                    {p.name}
                  </p>
                  <p className="text-xs text-content-subtle mt-0.5">
                    {p.resolution_w}&times;{p.resolution_h} @ {p.fps}fps
                  </p>
                </div>
                <Badge status={p.orientation} />
              </div>
              <div className="flex flex-wrap gap-1.5 text-xs text-content-muted">
                {p.subtitle_enabled && (
                  <span className="rounded-md bg-surface-muted px-2 py-0.5">
                    Subtitles
                  </span>
                )}
                {p.logo_enabled && (
                  <span className="rounded-md bg-surface-muted px-2 py-0.5">
                    Logo
                  </span>
                )}
                {p.voice_id && (
                  <span className="rounded-md bg-surface-muted px-2 py-0.5 font-mono">
                    Voice: {p.voice_id.length > 8
                      ? `${p.voice_id.slice(0, 8)}...`
                      : p.voice_id}
                  </span>
                )}
              </div>
              <div className="flex gap-2 pt-1">
                <Button variant="ghost" size="sm" onClick={() => openEdit(p)}>
                  Edit
                </Button>
                <Button
                  variant="danger"
                  size="sm"
                  onClick={() => handleDelete(p.id)}
                >
                  <Trash2 size={14} />
                  Delete
                </Button>
              </div>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

/* ───────────────────────────────────────────
   BrowserIdentitiesSection
   ─────────────────────────────────────────── */

const PLATFORM_OPTIONS = [
  { value: "youtube", label: "YouTube" },
  { value: "tiktok", label: "TikTok" },
  { value: "facebook", label: "Facebook" },
  { value: "bilibili", label: "Bilibili" },
] as const;

const TYPE_OPTIONS = [
  { value: "upload", label: "Upload" },
  { value: "system", label: "System" },
] as const;

interface BrowserIdentitiesSectionProps {
  initialProfileId?: string;
}

function BrowserIdentitiesSection({
  initialProfileId,
}: BrowserIdentitiesSectionProps) {
  const [profiles, setProfiles] = useState<BrowserProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [name, setName] = useState("");
  const [platform, setPlatform] = useState("youtube");
  const [type, setType] = useState("upload");

  const fetchProfiles = () => {
    setLoading(true);
    getBrowserProfiles()
      .then((data) => setProfiles(data as BrowserProfile[]))
      .catch(() => {})
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    fetchProfiles();
  }, []);

  /* open initial profile after load */
  useEffect(() => {
    if (initialProfileId && profiles.length > 0) {
      const target = profiles.find((p) => p.id === initialProfileId);
      if (target) {
        openBrowserProfile(target.id).catch(() => {});
      }
    }
  }, [initialProfileId, profiles]);

  const handleCreate = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);
    try {
      await apiRequest<BrowserProfile>("/api/profiles/browser", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          platform,
          type,
        }),
      });
      setName("");
      setPlatform("youtube");
      setType("upload");
      await fetchProfiles();
    } catch {
      /* keep form */
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await apiRequest<void>(`/api/profiles/browser/${id}`, { method: "DELETE" });
      setProfiles((prev) => prev.filter((p) => p.id !== id));
    } catch {
      /* ignore */
    }
  };

  const handleOpen = async (id: string) => {
    try {
      await openBrowserProfile(id);
    } catch {
      /* ignore */
    }
  };

  const bilibiliProfiles = profiles.filter((p) => p.platform === "bilibili");

  if (loading) return <SkeletonPanel lines={5} />;

  return (
    <Card inset>
      <CardHeader>
        <CardTitle>Browser Identities</CardTitle>
        <Button variant="ghost" size="sm" onClick={fetchProfiles}>
          <RefreshCw size={14} />
          Refresh
        </Button>
      </CardHeader>

      {/* ── Add form ── */}
      <form onSubmit={handleCreate} className="space-y-4">
        <Field label="Name" required>
          <input
            className={inputClass}
            placeholder="Chrome upload profile"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </Field>

        <Field label="Platform" required>
          <select
            className={inputClass}
            value={platform}
            onChange={(e) => setPlatform(e.target.value)}
          >
            {PLATFORM_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </Field>

        <Field label="Type" required>
          <select
            className={inputClass}
            value={type}
            onChange={(e) => setType(e.target.value)}
          >
            {TYPE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </Field>

        <div className="flex justify-end">
          <Button type="submit" disabled={saving || !name.trim()}>
            {saving ? (
              <>
                <RefreshCw size={14} className="animate-spin" />
                Saving...
              </>
            ) : (
              <>
                <Plus size={14} />
                Add identity
              </>
            )}
          </Button>
        </div>
      </form>

      {/* ── Profile list ── */}
      <div className="mt-6">
        {profiles.length === 0 ? (
          <EmptyState
            icon={QrCode}
            title="No browser identities"
            description="Create a browser fingerprint profile for automated uploads."
          />
        ) : (
          <div className="space-y-3">
            {profiles.map((p) => (
              <div
                key={p.id}
                className="flex items-center justify-between gap-4 rounded-xl border border-border bg-surface p-4"
              >
                <div className="min-w-0 flex-1">
                  <p className="text-sm font-semibold text-content truncate flex items-center gap-1.5">
                    <PlatformIcon platform={p.platform} size="sm" />
                    {p.name}
                  </p>
                  <div className="mt-1 flex flex-wrap items-center gap-2">
                    <PlatformIcon platform={p.platform} showLabel size="sm" />
                    <span className="text-xs text-content-subtle">{p.type}</span>
                    <span className="text-xs text-content-subtle">&middot;</span>
                    <span className="text-xs text-content-muted">
                      Status: {p.status}
                    </span>
                  </div>
                </div>
                <div className="flex shrink-0 gap-2">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => handleOpen(p.id)}
                  >
                    <ExternalLink size={14} />
                    Open Browser
                  </Button>
                  <Button
                    variant="danger"
                    size="sm"
                    onClick={() => handleDelete(p.id)}
                  >
                    <Trash2 size={14} />
                    Delete
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* ── Bilibili login ── */}
      {bilibiliProfiles.length > 0 && (
        <div className="mt-6 border-t border-border pt-6">
          <BilibiliLoginCard embedded compact />
        </div>
      )}
    </Card>
  );
}

export { TTSSection, RenderStudioSection, BrowserIdentitiesSection };
