import { useState, useEffect, useRef, useCallback, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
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
  QrCode,
  Save,
  Plus,
  Trash2,
  ExternalLink,
  RefreshCw,
  Play,
  Settings2,
  Activity,
} from "../../lib/icons";
import {
  apiRequest,
  getBrowserProfiles,
  openBrowserProfile,
  getVoices,
  getSettings,
  saveSettings,
  unwrapSettingsResponse,
} from "../../lib/api";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import { BilibiliLoginCard } from "../../components/BilibiliLoginCard";
import { showToast } from "../../components/Toast";
import type { BrowserProfile as CanonicalBrowserProfile } from "../../lib/types";

// TODO: Section line ranges — TTSSection (153-617),
// BrowserIdentitiesSection, DefaultConfigSection,
// AIProvidersSection

/* ───────────────────────────────────────────
   Types
   ─────────────────────────────────────────── */

interface Voice {
  voice_id: string;
  name: string;
  language?: string;
  provider: string;
}

// ===== TTSSection =====================================

/* ───────────────────────────────────────────
   TTSSection
   ─────────────────────────────────────────── */


function TTSSection() {
  const mountedRef = useRef(true);
  const [voices, setVoices] = useState<Voice[]>([]);
  const [loading, setLoading] = useState(true);
  const audioTestRef = useRef<HTMLAudioElement | null>(null);

  // Cleanup audio on unmount
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (audioTestRef.current) { audioTestRef.current.pause(); audioTestRef.current = null; }
    };
  }, []);

  const voicesLoadedRef = useRef(false);

  const fetchVoices = useCallback(() => {
    if (voicesLoadedRef.current) {
      // Refresh silently — keep existing data visible, no skeleton
      getVoices()
        .then(r => setVoices(r as Voice[]))
        .catch((err) => { console.error("Failed to fetch voices:", err); showToast("error", "Failed to fetch voices"); });
    } else {
      setLoading(true);
      getVoices()
        .then(r => { setVoices(r as Voice[]); voicesLoadedRef.current = true; })
        .catch((err) => { console.error("Failed to fetch voices:", err); showToast("error", "Failed to fetch voices"); })
        .finally(() => setLoading(false));
    }
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    fetchVoices();
  }, []);

  const [testingVoiceId, setTestingVoiceId] = useState<string | null>(null);

  const handleDelete = async (voiceId: string) => {
    try {
      await apiRequest(`/api/v2/voices/${voiceId}`, { method: "DELETE" });
      setVoices((prev) => prev.filter((v) => v.voice_id !== voiceId));
    } catch (e) {
      console.error("Voice deletion failed:", e);
      showToast("error", "Failed to delete voice");
    }
  };

  const handleTest = async (voiceId: string) => {
    if (testingVoiceId) return; // already testing something
    setTestingVoiceId(voiceId);
    try {
      const res = await apiRequest("/api/v2/voices/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ voice_id: voiceId }),
      }) as { url: string };
      // Cleanup previous audio
      if (audioTestRef.current) {
        audioTestRef.current.pause();
        audioTestRef.current.src = "";
      }
      const audio = new Audio(res.url);
      audioTestRef.current = audio;
      const cleanup = () => setTestingVoiceId(null);
      audio.addEventListener("ended", cleanup);
      audio.addEventListener("error", cleanup);
      await audio.play();
    } catch (e) {
      console.error("Voice test failed:", e);
      showToast("error", "Failed to test voice");
      setTestingVoiceId(null);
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
                  <td className="py-2 pr-4 font-mono text-xs text-content-subtle" title={v.voice_id}>
                    {v.voice_id.length > 12 ? `${v.voice_id.slice(0, 12)}...` : v.voice_id}
                  </td>
                  <td className="py-2 pr-4 font-medium text-content">
                    {v.name}
                  </td>
                  <td className="py-2 pr-4 text-content-muted">
                    {v.language ?? "-"}
                  </td>
                  <td className="py-2 pr-4">
                    <span className="inline-flex items-center rounded-full bg-surface-muted px-2.5 py-0.5 text-xs font-medium text-content border border-border">
                      {v.provider}
                    </span>
                  </td>
                  <td className="py-2 text-right flex items-center justify-end gap-2">
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={testingVoiceId !== null}
                      onClick={() => handleTest(v.voice_id)}
                    >
                      <Play size={14} />
                      {testingVoiceId === v.voice_id ? "Playing..." : "Test"}
                    </Button>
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


      {/* ── Remote TTS / Cloud Provider ── */}
      <div className="mt-6 border-t border-border pt-6">
        <p className="text-sm font-semibold text-content">Cloud TTS Provider</p>
        <p className="mt-1 mb-4 text-xs text-content-subtle">
          Connect to a remote TTS server (OpenAI-compatible API) to fetch its voices.
        </p>
        <div className="rounded-lg border border-border bg-surface-muted p-4">
          <p className="text-sm font-medium mb-2">Default Remote Server</p>
          <p className="text-xs text-content-subtle mb-4">
            Endpoint: <code className="bg-surface px-1 py-0.5 rounded">http://0.0.0.0:8090</code>
          </p>
          <RemoteTTSForm onVoicesChanged={fetchVoices} />
        </div>
      </div>
    </Card>
  );
}

/* ───────────────────────────────────────────
   RemoteTTSForm
   ─────────────────────────────────────────── */

function RemoteTTSForm({ onVoicesChanged }: { onVoicesChanged: () => void }) {
  const onVoicesChangedRef = useRef(onVoicesChanged);
  onVoicesChangedRef.current = onVoicesChanged;
  const [providers, setProviders] = useState<Array<{ id: number; name: string; provider_type: string; base_url: string }>>([]);
  const [saving, setSaving] = useState(false);
  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [connectId, setConnectId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fetchProviders = () => {
    apiRequest("/api/providers/")
      .then(r => {
        const data = r as any;
        const list = Array.isArray(data) ? data : Array.isArray(data?.data) ? data.data : Array.isArray(data?.providers) ? data.providers : [];
        setProviders(list.filter((p: any) => p.provider_type === "remote_tts"));
      })
      .catch((err) => { console.error("Failed to fetch voices:", err); });
  };

  useEffect(() => {
    // Fetch existing providers on mount (don't auto-create defaults)
    fetchProviders();
  }, []); // mount-only

  const handleAdd = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !baseUrl.trim()) return;
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      await apiRequest("/api/providers/", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          provider_type: "remote_tts",
          base_url: baseUrl.trim(),
          api_key: apiKey.trim() || undefined,
        }),
      });
      setName("");
      setBaseUrl("");
      setApiKey("");
      fetchProviders();
      onVoicesChangedRef.current();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to add provider");
    } finally {
      setSaving(false);
    }
  };

  const handleConnect = async (id: number) => {
    setConnectId(id);
    setError(null);
    setMessage(null);
    try {
      const res = await apiRequest(`/api/providers/${id}/connect`, { method: "POST" }) as { message?: string };
      setMessage(res?.message ?? "Connected — voices imported");
      onVoicesChangedRef.current();
      fetchProviders();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Connection failed");
    } finally {
      setConnectId(null);
    }
  };

  const handleDelete = async (id: number) => {
    try {
      await apiRequest(`/api/providers/${id}`, { method: "DELETE" });
      fetchProviders();
      onVoicesChangedRef.current();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed");
    }
  };

  return (
    <div className="space-y-4">
      {message && (
        <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-2 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          {message}
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-2 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}

      {/* Existing providers */}
      {providers.length > 0 && (
        <div className="space-y-2">
          {providers.map((p) => (
            <div key={p.id} className="flex items-center justify-between rounded-lg border border-border bg-surface-muted px-4 py-3">
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium text-content">{p.name}</p>
                <p className="text-xs text-content-subtle truncate">{p.base_url}</p>
              </div>
              <div className="flex items-center gap-2 ml-3">
                <Button size="sm" variant="secondary" onClick={() => handleConnect(p.id)} disabled={connectId === p.id}>
                  {connectId === p.id ? "Connecting..." : "Sync voices"}
                </Button>
                <Button size="sm" variant="danger" onClick={() => handleDelete(p.id)} aria-label="Delete provider">
                  <Trash2 size={14} />
                </Button>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Add form */}
      <form onSubmit={handleAdd} className="grid grid-cols-1 gap-3 sm:grid-cols-[1fr_1fr_auto]">
        <Field label="Name">
          <input className={inputClass} placeholder="My TTS cloud" value={name} onChange={(e) => setName(e.target.value)} />
        </Field>
        <Field label="Base URL">
          <input className={inputClass} placeholder="https://tts.example.com/v1" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} />
        </Field>
        <Field label="API Key">
          <input className={inputClass} placeholder="sk-..." value={apiKey} onChange={(e) => setApiKey(e.target.value)} />
        </Field>
        <div className="sm:col-span-3 flex justify-end">
          <Button type="submit" disabled={saving || !name.trim() || !baseUrl.trim()}>
            {saving ? "Adding..." : "Add Provider"}
          </Button>
        </div>
      </form>
    </div>
  );
}

// ===== BrowserIdentitiesSection ========================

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
  const navigate = useNavigate();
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
      .catch((err) => { console.error("Failed to fetch voices:", err); })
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
        openBrowserProfile(target.id).catch((err) => console.warn("Failed to open initial browser profile:", err));
      }
    }
  }, [initialProfileId, profiles]);

  const handleCreate = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);
    try {
      await apiRequest("/api/profiles/browser", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          platform,
          type,
          language: "",
          voice_id: "",
        }),
      });
      setName("");
      setPlatform("youtube");
      setType("upload");
      await fetchProfiles();
    } catch (e) {
      console.error("Browser identity creation failed:", e);
      showToast("error", "Failed to create browser identity");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: string) => {
    if (!window.confirm('Delete this browser identity? This cannot be undone.')) return;
    try {
      await apiRequest(`/api/profiles/browser/${id}`, { method: "DELETE" });
      setProfiles((prev) => prev.filter((p) => p.id !== id));
    } catch (e) {
      console.error("Browser identity deletion failed:", e);
    }
  };

  const handleOpen = async (id: string) => {
    try {
      await openBrowserProfile(id);
    } catch (e) {
      console.warn("Browser profile open failed:", e);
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
                    onClick={() => navigate(`/browser-identities/${p.id}`)}
                  >
                    <Settings2 size={14} />
                    Edit
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => handleOpen(p.id)}
                  >
                    <ExternalLink size={14} />
                    Open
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

// ===== DefaultConfigSection ============================

/* ───────────────────────────────────────────
   DefaultConfigSection — defaults tab
   ─────────────────────────────────────────── */

interface RenderSubtitle {
  font_family: string;
  font_size: number;
  font_color: string;
  secondary_color: string;
  outline_color: string;
  back_color: string;
  outline_width: number;
  shadow: number;
  position: string;
  alignment: string;
  margin_v: number;
  margin_l: number;
  margin_r: number;
  bold: boolean;
  italic: boolean;
}

interface RenderEncoder {
  use_gpu: boolean;
  preset: string;
  crf: number;
  audio_bitrate: string;
  fps: number;
}

interface RenderBackgroundAudio {
  enabled: boolean;
  volume: string;
  duck_db: number;
  duck_pad_ms: number;
  duck_fade_ms: number;
}

interface RenderLogo {
  enabled: boolean;
  path: string;
  scale: number;
  opacity: number;
  position: string;
  margin_h: number;
  margin_v: number;
}

interface RenderSync {
  pre_slow_ratio: number;
  max_additional_speed: number;
  min_additional_speed: number;
}

interface RenderOverlay {
  max_atempo: number;
  min_gap_keep_ms: number;
  mute_original_in_speech: boolean;
}

interface RenderConfig {
  output_scale: number;
  zoom: number;
  flip: boolean;
  remove_sub: boolean;
  remove_watermark: boolean;
  background_blur: boolean;
  final_speed: number;
  render_engine: string;
  workflow: { mode: string };
  lip_sync: { enabled: boolean };
  subtitle: RenderSubtitle;
  encoder: RenderEncoder;
  background_audio: RenderBackgroundAudio;
  logo: RenderLogo;
  sync: RenderSync;
  overlay: RenderOverlay;
}

// Mirrors _DEFAULT_RENDER_CONFIG in sever/config/runtime_settings.py for the
// fields editable here. Untouched keys are always re-merged on the backend.
const RENDER_CONFIG_DEFAULTS: RenderConfig = {
  output_scale: 480,
  zoom: 1.0,
  flip: false,
  remove_sub: true,
  remove_watermark: true,
  background_blur: true,
  final_speed: 1.0,
  render_engine: "legacy_concat",
  workflow: { mode: "tts_dubbed" },
  lip_sync: { enabled: false },
  subtitle: {
    font_family: "Arial",
    font_size: 32,
    font_color: "#FFFFFF",
    secondary_color: "#000000",
    outline_color: "#000000",
    back_color: "#80000000",
    outline_width: 2,
    shadow: 2,
    position: "bottom",
    alignment: "center",
    margin_v: 50,
    margin_l: 20,
    margin_r: 20,
    bold: true,
    italic: false,
  },
  encoder: {
    use_gpu: false,
    preset: "p4",
    crf: 26,
    audio_bitrate: "160k",
    fps: 30,
  },
  background_audio: {
    enabled: true,
    volume: "-20dB",
    duck_db: -20.0,
    duck_pad_ms: 300.0,
    duck_fade_ms: 150.0,
  },
  logo: {
    enabled: true,
    path: "data/assets/logo.png",
    scale: 0.4,
    opacity: 0.3,
    position: "top-right",
    margin_h: 10,
    margin_v: 10,
  },
  sync: {
    pre_slow_ratio: 0.95,
    max_additional_speed: 2.0,
    min_additional_speed: 0.5,
  },
  overlay: {
    max_atempo: 1.15,
    min_gap_keep_ms: 200,
    mute_original_in_speech: true,
  },
};

function deepMerge<T>(base: T, override: Partial<T>): T {
  if (typeof base !== "object" || base === null) {
    return (override !== undefined ? override : base) as T;
  }
  const out: Record<string, unknown> = Array.isArray(base)
    ? [...(base as unknown[])]
    : { ...(base as Record<string, unknown>) };
  for (const key of Object.keys(override ?? {})) {
    const bv = (base as Record<string, unknown>)[key];
    const ov = (override as Record<string, unknown>)?.[key];
    out[key] =
      typeof bv === "object" && bv !== null && typeof ov === "object" && ov !== null
        ? deepMerge(bv, ov as typeof bv)
        : (ov ?? bv);
  }
  return out as T;
}

interface DefaultsData {
  voice_id: string;
  upload_immediately: boolean;
  render_config: RenderConfig;
}

const DEFAULTS_EMPTY: DefaultsData = {
  voice_id: "",
  upload_immediately: false,
  render_config: RENDER_CONFIG_DEFAULTS,
};

/* ---------- Small field helpers ---------- */

interface RcFieldProps {
  label: string;
  children: React.ReactNode;
  className?: string;
}

function RcField({ label, children, className }: RcFieldProps) {
  return (
    <Field label={label} className={className}>
      {children}
    </Field>
  );
}

function RcNumber(props: {
  label: string;
  value: number;
  step?: number;
  onChange: (v: number) => void;
}) {
  return (
    <RcField label={props.label}>
      <input
        type="number"
        step={props.step ?? 1}
        className={inputClass}
        value={Number.isFinite(props.value) ? props.value : 0}
        onChange={(e) => props.onChange(Number(e.target.value))}
      />
    </RcField>
  );
}

function RcText(props: {
  label: string;
  value: string;
  placeholder?: string;
  onChange: (v: string) => void;
}) {
  return (
    <RcField label={props.label}>
      <input
        type="text"
        className={inputClass}
        value={props.value}
        placeholder={props.placeholder}
        onChange={(e) => props.onChange(e.target.value)}
      />
    </RcField>
  );
}

function RcSelect(props: {
  label: string;
  value: string;
  options: string[];
  onChange: (v: string) => void;
}) {
  return (
    <RcField label={props.label}>
      <select
        className={inputClass}
        value={props.value}
        onChange={(e) => props.onChange(e.target.value)}
      >
        {props.options.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </select>
    </RcField>
  );
}

function RcBool(props: {
  label: string;
  checked: boolean;
  onChange: (v: boolean) => void;
}) {
  return (
    <label className="flex items-center gap-2 text-sm text-content">
      <input
        type="checkbox"
        className="rounded border-border"
        checked={props.checked}
        onChange={(e) => props.onChange(e.target.checked)}
      />
      {props.label}
    </label>
  );
}

function RcSectionHeader({ title }: { title: string }) {
  return (
    <h3 className="border-t border-border pt-4 text-sm font-semibold text-content first:border-t-0 first:pt-0">
      {title}
    </h3>
  );
}

function RcGrid(props: { children: React.ReactNode }) {
  return (
    <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
      {props.children}
    </div>
  );
}

function RcBools(props: { children: React.ReactNode }) {
  return <div className="flex flex-wrap items-center gap-5">{props.children}</div>;
}

/* ── DefaultConfigSection ── */

function DefaultConfigSection() {
  const [voices, setVoices] = useState<Voice[]>([]);
  const [defaults, setDefaults] = useState<DefaultsData>(DEFAULTS_EMPTY);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const rc = defaults.render_config;

  const patchTop = <K extends keyof Omit<RenderConfig, "workflow" | "lip_sync" | "subtitle" | "encoder" | "background_audio" | "logo" | "sync" | "overlay">>(
    key: K,
    value: RenderConfig[K],
  ) =>
    setDefaults((d) => ({ ...d, render_config: { ...d.render_config, [key]: value } }));

  const patchNested = <S extends "workflow" | "lip_sync" | "subtitle" | "encoder" | "background_audio" | "logo" | "sync" | "overlay">(
    section: S,
    field: keyof RenderConfig[S],
    value: RenderConfig[S][keyof RenderConfig[S]],
  ) =>
    setDefaults((d) => ({
      ...d,
      render_config: {
        ...d.render_config,
        [section]: { ...(d.render_config[section] as object), [field]: value },
      },
    }));

  const fetchAll = useCallback(async () => {
    setError(null);
    try {
      const [v, s] = await Promise.all([
        getVoices(),
        getSettings(),
      ]);
      setVoices(v as Voice[]);

      const sData = unwrapSettingsResponse(s);
      const raw = sData?.defaults ?? {};
      setDefaults({
        voice_id: (raw.voice_id ?? "") as string,
        upload_immediately: Boolean(raw.upload_immediately),
        render_config: deepMerge(
          RENDER_CONFIG_DEFAULTS,
          ((raw.render_config ?? {}) as Partial<RenderConfig>) ?? {},
        ),
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load defaults");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  const handleSave = async () => {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      await saveSettings(
        { defaults },
        "Update default config",
      );
      setSuccess("Defaults saved successfully");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save defaults");
    } finally {
      setSaving(false);
    }
  };

  if (loading) return <SkeletonPanel lines={4} />;

  return (
    <Card inset>
      <CardHeader>
        <CardTitle>Default Configuration</CardTitle>
      </CardHeader>

      {success && (
        <div className="mb-4 flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          {success}
        </div>
      )}
      {error && (
        <div className="mb-4 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}

      <div className="space-y-5">
        {/* General job defaults */}
        <RcGrid>
          <Field label="Default Voice">
            <select
              className={inputClass}
              value={defaults.voice_id}
              onChange={(e) =>
                setDefaults((d) => ({ ...d, voice_id: e.target.value }))
              }
            >
              <option value="">None (use built-in default)</option>
              {voices.map((v) => (
                <option key={v.voice_id} value={v.voice_id}>
                  {v.name}{v.provider ? ` (${v.provider})` : ''}
                </option>
              ))}
            </select>
          </Field>
          <div className="flex items-end">
            <RcBool
              label="Upload Immediately"
              checked={defaults.upload_immediately}
              onChange={(v) =>
                setDefaults((d) => ({ ...d, upload_immediately: v }))
              }
            />
          </div>
        </RcGrid>

        {/* Video */}
        <RcSectionHeader title="Video" />
        <RcGrid>
          <RcNumber label="Output Scale (px)" value={rc.output_scale} step={10} onChange={(v) => patchTop("output_scale", v)} />
          <RcNumber label="Zoom" value={rc.zoom} step={0.05} onChange={(v) => patchTop("zoom", v)} />
          <RcNumber label="Final Speed" value={rc.final_speed} step={0.05} onChange={(v) => patchTop("final_speed", v)} />
          <RcSelect label="Render Engine" value={rc.render_engine} options={["legacy_concat"]} onChange={(v) => patchTop("render_engine", v)} />
        </RcGrid>
        <RcBools>
          <RcBool label="Flip Video" checked={rc.flip} onChange={(v) => patchTop("flip", v)} />
          <RcBool label="Remove Original Subtitle" checked={rc.remove_sub} onChange={(v) => patchTop("remove_sub", v)} />
          <RcBool label="Remove Watermark / Logo" checked={rc.remove_watermark} onChange={(v) => patchTop("remove_watermark", v)} />
          <RcBool label="Background Blur" checked={rc.background_blur} onChange={(v) => patchTop("background_blur", v)} />
        </RcBools>

        {/* Workflow */}
        <RcSectionHeader title="Workflow / TTS" />
        <RcGrid>
          <RcSelect
            label="Workflow Mode"
            value={rc.workflow.mode}
            options={["tts_dubbed", "subtitle_only"]}
            onChange={(v) => patchNested("workflow", "mode", v)}
          />
          <RcBool
            label="Lip Sync"
            checked={rc.lip_sync.enabled}
            onChange={(v) => patchNested("lip_sync", "enabled", v)}
          />
        </RcGrid>

        {/* Subtitle */}
        <RcSectionHeader title="Subtitle" />
        <RcGrid>
          <RcText label="Font Family" value={rc.subtitle.font_family} onChange={(v) => patchNested("subtitle", "font_family", v)} />
          <RcNumber label="Font Size" value={rc.subtitle.font_size} onChange={(v) => patchNested("subtitle", "font_size", v)} />
          <RcText label="Font Color" value={rc.subtitle.font_color} onChange={(v) => patchNested("subtitle", "font_color", v)} />
          <RcText label="Secondary Color" value={rc.subtitle.secondary_color} onChange={(v) => patchNested("subtitle", "secondary_color", v)} />
          <RcText label="Outline Color" value={rc.subtitle.outline_color} onChange={(v) => patchNested("subtitle", "outline_color", v)} />
          <RcText label="Back Color" value={rc.subtitle.back_color} onChange={(v) => patchNested("subtitle", "back_color", v)} />
          <RcNumber label="Outline Width" value={rc.subtitle.outline_width} onChange={(v) => patchNested("subtitle", "outline_width", v)} />
          <RcNumber label="Shadow" value={rc.subtitle.shadow} onChange={(v) => patchNested("subtitle", "shadow", v)} />
          <RcSelect label="Position" value={rc.subtitle.position} options={["bottom", "top"]} onChange={(v) => patchNested("subtitle", "position", v)} />
          <RcSelect label="Alignment" value={rc.subtitle.alignment} options={["center", "left", "right"]} onChange={(v) => patchNested("subtitle", "alignment", v)} />
          <RcNumber label="Margin V" value={rc.subtitle.margin_v} onChange={(v) => patchNested("subtitle", "margin_v", v)} />
          <RcNumber label="Margin L" value={rc.subtitle.margin_l} onChange={(v) => patchNested("subtitle", "margin_l", v)} />
          <RcNumber label="Margin R" value={rc.subtitle.margin_r} onChange={(v) => patchNested("subtitle", "margin_r", v)} />
        </RcGrid>
        <RcBools>
          <RcBool label="Bold" checked={rc.subtitle.bold} onChange={(v) => patchNested("subtitle", "bold", v)} />
          <RcBool label="Italic" checked={rc.subtitle.italic} onChange={(v) => patchNested("subtitle", "italic", v)} />
        </RcBools>

        {/* Audio */}
        <RcSectionHeader title="Background Audio" />
        <RcGrid>
          <RcText label="Volume" value={rc.background_audio.volume} onChange={(v) => patchNested("background_audio", "volume", v)} />
          <RcNumber label="Duck DB" value={rc.background_audio.duck_db} step={0.5} onChange={(v) => patchNested("background_audio", "duck_db", v)} />
          <RcNumber label="Duck Pad (ms)" value={rc.background_audio.duck_pad_ms} onChange={(v) => patchNested("background_audio", "duck_pad_ms", v)} />
          <RcNumber label="Duck Fade (ms)" value={rc.background_audio.duck_fade_ms} onChange={(v) => patchNested("background_audio", "duck_fade_ms", v)} />
        </RcGrid>
        <RcBools>
          <RcBool label="Background Audio Enabled" checked={rc.background_audio.enabled} onChange={(v) => patchNested("background_audio", "enabled", v)} />
        </RcBools>

        {/* Encoder */}
        <RcSectionHeader title="Encoder" />
        <RcGrid>
          <RcText label="Preset" value={rc.encoder.preset} onChange={(v) => patchNested("encoder", "preset", v)} />
          <RcNumber label="CRF" value={rc.encoder.crf} onChange={(v) => patchNested("encoder", "crf", v)} />
          <RcText label="Audio Bitrate" value={rc.encoder.audio_bitrate} onChange={(v) => patchNested("encoder", "audio_bitrate", v)} />
          <RcNumber label="FPS" value={rc.encoder.fps} onChange={(v) => patchNested("encoder", "fps", v)} />
        </RcGrid>
        <RcBools>
          <RcBool label="Use GPU" checked={rc.encoder.use_gpu} onChange={(v) => patchNested("encoder", "use_gpu", v)} />
        </RcBools>

        {/* Logo */}
        <RcSectionHeader title="Logo Watermark" />
        <RcGrid>
          <RcText label="Path" value={rc.logo.path} onChange={(v) => patchNested("logo", "path", v)} />
          <RcNumber label="Scale" value={rc.logo.scale} step={0.05} onChange={(v) => patchNested("logo", "scale", v)} />
          <RcNumber label="Opacity" value={rc.logo.opacity} step={0.05} onChange={(v) => patchNested("logo", "opacity", v)} />
          <RcSelect label="Position" value={rc.logo.position} options={["top-right", "top-left", "bottom-right", "bottom-left"]} onChange={(v) => patchNested("logo", "position", v)} />
          <RcNumber label="Margin H" value={rc.logo.margin_h} onChange={(v) => patchNested("logo", "margin_h", v)} />
          <RcNumber label="Margin V" value={rc.logo.margin_v} onChange={(v) => patchNested("logo", "margin_v", v)} />
        </RcGrid>
        <RcBools>
          <RcBool label="Logo Enabled" checked={rc.logo.enabled} onChange={(v) => patchNested("logo", "enabled", v)} />
        </RcBools>

        {/* Sync / Speed limits */}
        <RcSectionHeader title="Speed Sync Limits" />
        <RcGrid>
          <RcNumber label="Pre-slow Ratio" value={rc.sync.pre_slow_ratio} step={0.01} onChange={(v) => patchNested("sync", "pre_slow_ratio", v)} />
          <RcNumber label="Max Additional Speed" value={rc.sync.max_additional_speed} step={0.05} onChange={(v) => patchNested("sync", "max_additional_speed", v)} />
          <RcNumber label="Min Additional Speed" value={rc.sync.min_additional_speed} step={0.05} onChange={(v) => patchNested("sync", "min_additional_speed", v)} />
        </RcGrid>

        {/* Overlay */}
        <RcSectionHeader title="Overlay" />
        <RcGrid>
          <RcNumber label="Max Atempo" value={rc.overlay.max_atempo} step={0.01} onChange={(v) => patchNested("overlay", "max_atempo", v)} />
          <RcNumber label="Min Gap Keep (ms)" value={rc.overlay.min_gap_keep_ms} onChange={(v) => patchNested("overlay", "min_gap_keep_ms", v)} />
        </RcGrid>
        <RcBools>
          <RcBool label="Mute Original in Speech" checked={rc.overlay.mute_original_in_speech} onChange={(v) => patchNested("overlay", "mute_original_in_speech", v)} />
        </RcBools>

        <div className="flex justify-end pt-2">
          <Button
            size="sm"
            variant="primary"
            onClick={handleSave}
            disabled={saving}
          >
            {saving ? (
              <>
                <RefreshCw size={14} className="animate-spin" />
                Saving...
              </>
            ) : (
              <>
                <Save size={14} />
                Save Defaults
              </>
            )}
          </Button>
        </div>
      </div>
    </Card>
  );
}

// ===== AIProvidersSection ==============================

/* ───────────────────────────────────────────
   AIProvidersSection
   ─────────────────────────────────────────── */

interface AIProvider {
  id: number;
  name: string;
  provider_type: string;
  base_url?: string;
  api_key_set?: boolean;
  cached_models?: string[];
  models?: string[];
}

interface AIProvidersSectionProps {
  onProvidersChanged?: () => void;
}

const PROVIDER_TYPE_OPTIONS = [
  { value: "openai_compatible", label: "OpenAI compatible" },
  { value: "ollama", label: "Ollama" },
  { value: "copilot", label: "Copilot" },
  { value: "remote_tts", label: "Remote TTS" },
] as const;

function AIProvidersSection({ onProvidersChanged }: AIProvidersSectionProps = {}) {
  const [providers, setProviders] = useState<AIProvider[]>([]);
  const [loading, setLoading] = useState(true);
  const [testingId, setTestingId] = useState<number | null>(null);
  const [syncingId, setSyncingId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  /* ── Form state ── */
  const [name, setName] = useState("");
  const [providerType, setProviderType] = useState("openai_compatible");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [saving, setSaving] = useState(false);

  const fetchProviders = useCallback(() => {
    setLoading(true);
    setError(null);
    apiRequest("/api/providers/")
      .then((r) => {
        const obj = r as any;
        const arr = Array.isArray(obj) ? obj
          : Array.isArray(obj?.data) ? obj.data
          : Array.isArray(obj?.providers) ? obj.providers
          : Array.isArray(obj?.items) ? obj.items
          : [];
        setProviders(arr as AIProvider[]);
      })
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load providers"))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => { fetchProviders(); }, [fetchProviders]);

  /* ── Add provider ── */
  const handleAdd = async (e: FormEvent) => {
    e.preventDefault();
    const requiresApiKey = !["ollama", "copilot"].includes(providerType);
    if (!name.trim() || (requiresApiKey && !apiKey.trim())) return;
    setSaving(true);
    setError(null);
    try {
      const res = await apiRequest<{ success?: boolean; data?: { id?: number } }>("/api/providers/", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          provider_type: providerType,
          base_url: baseUrl.trim() || undefined,
          api_key: apiKey.trim() || undefined,
        }),
      });
      const newId = res?.data?.id;
      setName("");
      setProviderType("openai_compatible");
      setBaseUrl("");
      setApiKey("");
      await fetchProviders();
      onProvidersChanged?.();

      if (newId) {
        try {
          const connRes = await apiRequest<{ success?: boolean; data?: { count?: number; models?: string[]; voices?: any[] } }>(
            `/api/providers/${newId}/connect`,
            { method: "POST" }
          );
          const count = connRes?.data?.count ?? connRes?.data?.models?.length ?? connRes?.data?.voices?.length ?? 0;
          showToast("success", `Provider added and loaded ${count} models`);
          await fetchProviders();
          onProvidersChanged?.();
        } catch {
          showToast("success", "Provider added. Click 'Load Models' to fetch model list.");
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to add provider");
    } finally {
      setSaving(false);
    }
  };

  /* ── Load / Sync models ── */
  const handleLoadModels = async (id: number) => {
    if (syncingId !== null || testingId !== null) return;
    setSyncingId(id);
    setError(null);
    try {
      const res = await apiRequest<{ success?: boolean; data?: { models?: string[]; voices?: any[]; count?: number }; message?: string }>(
        `/api/providers/${id}/connect`,
        { method: "POST" },
      );
      const count = res?.data?.count ?? res?.data?.models?.length ?? res?.data?.voices?.length ?? 0;
      showToast("success", `Loaded ${count} model${count === 1 ? "" : "s"}`);
      await fetchProviders();
      onProvidersChanged?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load models");
    } finally {
      setSyncingId(null);
    }
  };

  /* ── Test connection ── */
  const handleTest = async (id: number) => {
    if (testingId !== null || syncingId !== null) return;
    setTestingId(id);
    setError(null);
    try {
      await apiRequest(
        `/api/providers/${id}/connect`,
        { method: "POST" },
      );
      showToast("success", "Connection successful");
      await fetchProviders();
      onProvidersChanged?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Connection test failed");
    } finally {
      setTestingId(null);
    }
  };

  /* ── Delete provider ── */
  const handleDelete = async (id: number) => {
    if (!window.confirm('Delete this AI provider? This cannot be undone.')) return;
    setError(null);
    try {
      await apiRequest(`/api/providers/${id}`, { method: "DELETE" });
      setProviders((prev) => prev.filter((p) => p.id !== id));
      onProvidersChanged?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to delete provider");
    }
  };

  const requiresApiKey = !["ollama", "copilot"].includes(providerType);

  if (loading) return <SkeletonPanel lines={4} />;

  return (
    <Card inset>
      <CardHeader>
        <CardTitle>AI Providers</CardTitle>
        <Button variant="ghost" size="sm" onClick={fetchProviders}>
          <RefreshCw size={14} />
          Refresh
        </Button>
      </CardHeader>

      {error && (
        <div className="mb-4 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}

      {/* ── Add form ── */}
      <form onSubmit={handleAdd} className="space-y-4">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <Field label="Name" required>
            <input
              className={inputClass}
              placeholder="My AI provider"
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </Field>

          <Field label="Provider type" required>
            <select
              className={inputClass}
              value={providerType}
              onChange={(e) => setProviderType(e.target.value)}
            >
              {PROVIDER_TYPE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </Field>

          <Field label="Base URL (optional)">
            <input
              className={inputClass}
              placeholder="https://api.openai.com/v1"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
            />
          </Field>

          <Field label={requiresApiKey ? "API Key" : "API Key (optional)"} required={requiresApiKey}>
            <input
              className={inputClass}
              type="password"
              placeholder="sk-..."
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
            />
          </Field>
        </div>

        <div className="flex justify-end">
          <Button type="submit" disabled={saving || !name.trim() || (requiresApiKey && !apiKey.trim())}>
            {saving ? (
              <>
                <RefreshCw size={14} className="animate-spin" />
                Saving...
              </>
            ) : (
              <>
                <Plus size={14} />
                Add Provider
              </>
            )}
          </Button>
        </div>
      </form>

      {/* ── Provider list ── */}
      <div className="mt-6">
        {providers.length === 0 ? (
          <EmptyState
            icon={Settings2}
            title="No AI providers"
            description="Add a provider above to connect AI services."
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-border text-xs font-semibold text-content-subtle uppercase tracking-wider">
                  <th className="py-2 pr-4">Name</th>
                  <th className="py-2 pr-4">Type</th>
                  <th className="py-2 pr-4">Base URL</th>
                  <th className="py-2 pr-4">Models</th>
                  <th className="py-2 pr-4">API Key</th>
                  <th className="py-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {providers.map((p) => {
                  const modelsCount = p.cached_models?.length ?? p.models?.length ?? 0;
                  return (
                    <tr key={p.id} className="border-b border-border/50">
                      <td className="py-2 pr-4 font-medium text-content">{p.name}</td>
                      <td className="py-2 pr-4 text-content-muted">{p.provider_type}</td>
                      <td className="py-2 pr-4 text-content-subtle font-mono text-xs">
                        {p.base_url ? (
                          <span className="truncate max-w-[180px] inline-block align-middle">
                            {p.base_url}
                          </span>
                        ) : (
                          <span className="italic text-content-muted">default</span>
                        )}
                      </td>
                      <td className="py-2 pr-4">
                        {modelsCount > 0 ? (
                          <span className="inline-flex items-center gap-1 rounded bg-surface-muted px-2 py-0.5 text-xs font-medium text-content">
                            {modelsCount} {p.provider_type === "remote_tts" ? "voices" : "models"}
                          </span>
                        ) : (
                          <span className="text-xs italic text-content-subtle">None synced</span>
                        )}
                      </td>
                      <td className="py-2 pr-4">
                        <Badge status={p.api_key_set ? "active" : "disabled"} />
                      </td>
                      <td className="py-2 text-right">
                        <div className="flex items-center justify-end gap-2">
                          <Button
                            variant="secondary"
                            size="sm"
                            disabled={syncingId !== null || testingId !== null}
                            onClick={() => handleLoadModels(p.id)}
                            title="Fetch models from provider and save to database"
                          >
                            <RefreshCw size={14} className={syncingId === p.id ? "animate-spin" : ""} />
                            {syncingId === p.id ? "Loading..." : "Load Models"}
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={testingId !== null || syncingId !== null}
                            onClick={() => handleTest(p.id)}
                          >
                            <Activity size={14} />
                            {testingId === p.id ? "Testing..." : "Test"}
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
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Card>
  );
}

export { TTSSection, BrowserIdentitiesSection, DefaultConfigSection, AIProvidersSection };
