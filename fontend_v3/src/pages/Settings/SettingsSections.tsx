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
  Palette,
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
  getRenderProfiles,
  getSettings,
  saveSettings,
  unwrapSettingsResponse,
} from "../../lib/api";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import { BilibiliLoginCard } from "../../components/BilibiliLoginCard";
import { showToast } from "../../components/Toast";

// TODO: Section line ranges — TTSSection (153-617), RenderStudioSection (699-1575),
// BrowserIdentitiesSection (1597-1810), DefaultConfigSection (1828-1977),
// AIProvidersSection (1999-2233)

/* ───────────────────────────────────────────
   Types
   ─────────────────────────────────────────── */

interface Voice {
  voice_id: string;
  name: string;
  language?: string;
  provider: string;
}

/* ───────────────────────────────────────────
   Render-profile types
   ─────────────────────────────────────────── */

interface RenderProfileConfig {
  video: {
    output_scale: number;
    orientation: "horizontal" | "vertical";
    zoom: number;
    crop_w: number;
    crop_h: number;
    crop_x: number;
    crop_y: number;
    flip: boolean;
    crop_offset_x: number;
    crop_offset_y: number;
    background_blur: boolean;
    blur_regions: Array<{ x: number; y: number; w: number; h: number; sigma: number }>;
  };
  subtitle: {
    enabled: boolean;
    font_family: string;
    font_size: number;
    font_color: string;
    outline_width: number;
    outline_color: string;
    back_color: string;
    shadow: number;
    position: "bottom" | "manual";
    margin_v: number;
    margin_l: number;
    margin_r: number;
    bold: boolean;
    italic: boolean;
    alignment: string;
    x: number;
    y: number;
  };
  logo: {
    enabled: boolean;
    path: string;
    scale: number;
    opacity: number;
    position: "top-right" | "top-left" | "bottom-right" | "bottom-left";
    x: number;
    y: number;
    margin_h: number;
    margin_v: number;
  };
  lip_sync: {
    enabled: boolean;
    model: "wav2lip_gan" | "wav2lip";
    resize_factor: number;
  };
  tts: {
    voice_id: string;
    engine: string;
    rate: string;
    volume: string;
  };
  sync: {
    pre_slow_ratio: number;
    silence_threshold_db: number;
    safe_margin_seconds: number;
    max_additional_speed: number;
    min_additional_speed: number;
  };
  workflow: {
    mode: "tts_dubbed" | "subtitle_only";
  };
  final_speed: number;
}

interface RenderProfile {
  id: string;
  name: string;
  config: RenderProfileConfig;
  enabled: boolean;
}

interface BrowserProfile {
  id: string;
  name: string;
  platform: string;
  type: string;
  status: string;
}

// ===== TTSSection =====================================

/* ───────────────────────────────────────────
   TTSSection
   ─────────────────────────────────────────── */

const ENGINE_OPTIONS = [
  { value: "f5", label: "F5 TTS" },
  { value: "tiktok", label: "TikTok" },
  { value: "gtts", label: "Google TTS" },
  { value: "remote_tts", label: "Remote TTS" },
] as const;

function TTSSection() {
  const mountedRef = useRef(true);
  const [voices, setVoices] = useState<Voice[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [name, setName] = useState("");
  const [engine, setEngine] = useState<string>("f5");
  const [language, setLanguage] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [transcript, setTranscript] = useState("");
  const [previewing, setPreviewing] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const blobUrlRef = useRef<string | null>(null);
  const audioTestRef = useRef<HTMLAudioElement | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  // Cleanup audio on unmount
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (audioRef.current) { audioRef.current.pause(); audioRef.current = null; }
      if (audioTestRef.current) { audioTestRef.current.pause(); audioTestRef.current = null; }
      if (blobUrlRef.current) { URL.revokeObjectURL(blobUrlRef.current); }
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

  const handleCreate = async (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) { showToast("error", "Voice name is required"); return; }
    setSaving(true);
    const fd = new FormData();
    fd.append("name", name.trim());
    fd.append("engine", engine);
    if (language) fd.append("language", language);
    if (file) fd.append("audio", file);
    if (transcript.trim()) fd.append("text", transcript.trim());

    try {
      await apiRequest("/api/v2/voices/create", {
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
    } catch (e) {
      console.error("Voice creation failed:", e);
      showToast("error", "Failed to create voice clone");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (voiceId: string) => {
    try {
      await apiRequest(`/api/v2/voices/${voiceId}`, { method: "DELETE" });
      setVoices((prev) => prev.filter((v) => v.voice_id !== voiceId));
    } catch (e) {
      console.error("Voice deletion failed:", e);
      showToast("error", "Failed to delete voice");
    }
  };

  const [testingVoiceId, setTestingVoiceId] = useState<string | null>(null);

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

  const handlePreview = async () => {
    if (!transcript.trim()) return;
    setPreviewing("loading");
    try {
      // Wait for Blob directly from response
      const response = await fetch(`${window.location.origin}/api/v2/tts/preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: transcript.trim(),
          voice_config: { engine }
        }),
      });

      if (!response.ok) throw new Error("TTS failed");
      const blob = await response.blob();

      // Revoke previous blob URL to avoid leak
      if (blobUrlRef.current) URL.revokeObjectURL(blobUrlRef.current);
      const url = URL.createObjectURL(blob);
      blobUrlRef.current = url;

      // Clean up old event listeners by replacing the audio element
      const oldAudio = audioRef.current;
      if (oldAudio) { oldAudio.pause(); oldAudio.src = ""; }

      const audio = new Audio(url);
      audioRef.current = audio;
      const unsetPreview = () => { if (mountedRef.current) setPreviewing(null); };
      audio.addEventListener("ended", unsetPreview, { once: true });
      audio.addEventListener("error", unsetPreview, { once: true });
      await audio.play();
      setPreviewing("playing");
    } catch (e) {
      console.error(e);
      setPreviewing(null);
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

      {/* ── Create voice clone form ── */}
      <form onSubmit={handleCreate} className="mt-6 space-y-4 border-t border-border pt-6">
        <p className="text-sm font-semibold text-content">Create voice clone</p>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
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
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <Field label="Language (optional)">
            <input
              className={inputClass}
              placeholder="e.g. vi, en, zh"
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
            />
          </Field>

          <Field label="Audio file (optional)">
            <input
              ref={fileRef}
              type="file"
              accept="audio/*"
              onChange={(e) => setFile(e.target.files?.[0] ?? null)}
              className="text-sm text-content file:mr-3 file:rounded-xl file:border-0 file:bg-primary file:px-3 file:py-1.5 file:text-xs file:font-medium file:text-primary-contrast"
            />
          </Field>
        </div>

        <Field label="Transcript (optional)">
          <div className="flex flex-col gap-2">
            <textarea
              className={`${inputClass} min-h-[72px] resize-y`}
              placeholder="Transcription of the audio file or text to preview..."
              value={transcript}
              onChange={(e) => setTranscript(e.target.value)}
            />
            <div className="flex justify-start">
              <Button 
                type="button" 
                variant="secondary" 
                size="sm" 
                onClick={handlePreview}
                disabled={!transcript.trim() || previewing === "loading"}
              >
                {previewing === "loading" ? (
                  <RefreshCw size={14} className="animate-spin" />
                ) : (
                  <Play size={14} />
                )}
                {previewing === "loading" ? "Generating..." : "Preview"}
              </Button>
            </div>
          </div>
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
  const [name, setName] = useState("Default Remote TTS");
  const [baseUrl, setBaseUrl] = useState("http://0.0.0.0:8090");
  const [apiKey, setApiKey] = useState(import.meta.env.VITE_DEFAULT_TTS_API_KEY ?? "");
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
    const checkAndAddDefault = async () => {
      try {
        await apiRequest("/api/providers/", {
          method: "POST",
          body: JSON.stringify({
            name: "Default Remote TTS",
            provider_type: "remote_tts",
            base_url: "http://0.0.0.0:8090",
            api_key: import.meta.env.VITE_DEFAULT_TTS_API_KEY ?? "",
          }),
        });
        setName("Default Remote TTS");
        setBaseUrl("http://0.0.0.0:8090");
        setApiKey(import.meta.env.VITE_DEFAULT_TTS_API_KEY ?? "");
        fetchProviders();
        onVoicesChangedRef.current();
      } catch (e) {
        console.warn("Remote TTS default provider setup: already exists or error:", e);
      }
      // Always fetch existing providers, even if default create failed (already exists)
      fetchProviders();
    };
    checkAndAddDefault();
  }, []); // mount-only: onVoicesChanged accessed via ref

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

// ===== RenderStudioSection ============================

/* ───────────────────────────────────────────
   RenderStudioSection — nested config
   ─────────────────────────────────────────── */

function defaultConfig(): RenderProfileConfig {
  return {
    video: {
      output_scale: 1080,
      orientation: "horizontal",
      zoom: 1,
      crop_w: 0,
      crop_h: 0,
      crop_x: 0,
      crop_y: 0,
      flip: false,
      crop_offset_x: 0,
      crop_offset_y: 0,
      background_blur: false,
      blur_regions: [],
    },
    subtitle: {
      enabled: true,
      font_family: "",
      font_size: 24,
      font_color: "#FFFFFF",
      outline_width: 1,
      outline_color: "#000000",
      back_color: "#00000000",
      shadow: 1,
      position: "bottom",
      margin_v: 10,
      margin_l: 10,
      margin_r: 10,
      bold: false,
      italic: false,
      alignment: "center",
      x: 0,
      y: 0,
    },
    logo: {
      enabled: false,
      path: "",
      scale: 0.5,
      opacity: 1,
      position: "top-right",
      x: 0,
      y: 0,
      margin_h: 10,
      margin_v: 10,
    },
    lip_sync: {
      enabled: false,
      model: "wav2lip_gan",
      resize_factor: 1,
    },
    tts: {
      voice_id: "",
      engine: "",
      rate: "+0%",
      volume: "+0%",
    },
    sync: {
      pre_slow_ratio: 0.8,
      silence_threshold_db: -30,
      safe_margin_seconds: 0.5,
      max_additional_speed: 1.5,
      min_additional_speed: 0.75,
    },
    workflow: {
      mode: "tts_dubbed",
    },
    final_speed: 1,
  };
}

function RenderStudioSection() {
  const [profiles, setProfiles] = useState<RenderProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [cloneSaving, setCloneSaving] = useState(false);
  const [showAddForm, setShowAddForm] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [profileName, setProfileName] = useState("");
  const [profileEnabled, setProfileEnabled] = useState(true);
  const [config, setConfig] = useState<RenderProfileConfig>(defaultConfig);
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  const [voices, setVoices] = useState<Voice[]>([]);

  useEffect(() => {
    getVoices()
      .then((r) => setVoices(r as Voice[]))
      .catch((err) => { console.error("Failed to fetch voices:", err); });
  }, []);

  /* ── nested-config setters ── */
  const setVideo = useCallback(
    (patch: Partial<RenderProfileConfig["video"]>) =>
      setConfig((c) => ({ ...c, video: { ...c.video, ...patch } })),
    [],
  );
  const setSubtitle = useCallback(
    (patch: Partial<RenderProfileConfig["subtitle"]>) =>
      setConfig((c) => ({ ...c, subtitle: { ...c.subtitle, ...patch } })),
    [],
  );
  const setLogo = useCallback(
    (patch: Partial<RenderProfileConfig["logo"]>) =>
      setConfig((c) => ({ ...c, logo: { ...c.logo, ...patch } })),
    [],
  );
  const setLipSync = useCallback(
    (patch: Partial<RenderProfileConfig["lip_sync"]>) =>
      setConfig((c) => ({ ...c, lip_sync: { ...c.lip_sync, ...patch } })),
    [],
  );
  const setTts = useCallback(
    (patch: Partial<RenderProfileConfig["tts"]>) =>
      setConfig((c) => ({ ...c, tts: { ...c.tts, ...patch } })),
    [],
  );
  const setSync = useCallback(
    (patch: Partial<RenderProfileConfig["sync"]>) =>
      setConfig((c) => ({ ...c, sync: { ...c.sync, ...patch } })),
    [],
  );
  const setWorkflow = useCallback(
    (patch: Partial<RenderProfileConfig["workflow"]>) =>
      setConfig((c) => ({ ...c, workflow: { ...c.workflow, ...patch } })),
    [],
  );

  const fetchProfiles = () => {
    setLoading(true);
    getRenderProfiles()
      .then((r) => setProfiles(r as RenderProfile[]))
      .catch((err) => { console.error("Failed to fetch voices:", err); })
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    fetchProfiles();
  }, []);

  const resetForm = useCallback(() => {
    setProfileName("");
    setProfileEnabled(true);
    setConfig(defaultConfig());
    setEditingId(null);
    setShowAddForm(false);
    setDeleteConfirm(null);
  }, []);

  const openEdit = useCallback((p: RenderProfile) => {
    setProfileName(p.name);
    setProfileEnabled(p.enabled);
    setConfig(p.config);
    setEditingId(p.id);
    setShowAddForm(true);
  }, []);

  const handleClone = async (p: RenderProfile) => {
    const body = {
      name: `${p.name} (copy)`,
      enabled: p.enabled,
      config: p.config,
    };
    setCloneSaving(true);
    try {
      await apiRequest("/api/render-profiles/", {
        method: "POST",
        body: JSON.stringify(body),
      }) as { id?: string };
      fetchProfiles();
    } catch (e) {
      console.error("Render profile clone failed:", e);
    } finally {
      setCloneSaving(false);
    }
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!profileName.trim()) return;
    setSaving(true);

    const body = { name: profileName.trim(), enabled: profileEnabled, config };

    try {
      if (editingId) {
        await apiRequest(`/api/render-profiles/${editingId}`, {
          method: "PATCH",
          body: JSON.stringify(body),
        });
      } else {
        await apiRequest("/api/render-profiles", {
          method: "POST",
          body: JSON.stringify(body),
        });
      }
      resetForm();
      await fetchProfiles();
    } catch (e) {
      console.error("Render profile save failed:", e);
      showToast("error", "Failed to save render profile");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await apiRequest(`/api/render-profiles/${id}`, { method: "DELETE" });
      setProfiles((prev) => prev.filter((p) => p.id !== id));
      setDeleteConfirm(null);
    } catch (e) {
      console.error("Render profile deletion failed:", e);
    }
  };

  /* ── blur region helpers ── */
  const addBlurRegion = () => {
    setVideo({
      blur_regions: [
        ...config.video.blur_regions,
        { x: 0, y: 0, w: 100, h: 100, sigma: 15 },
      ],
    });
  };
  const updateBlurRegion = (
    i: number,
    patch: Partial<{ x: number; y: number; w: number; h: number; sigma: number }>,
  ) => {
    const regions = config.video.blur_regions.map((r, j) =>
      j === i ? { ...r, ...patch } : r,
    );
    setVideo({ blur_regions: regions });
  };
  const removeBlurRegion = (i: number) => {
    setVideo({
      blur_regions: config.video.blur_regions.filter((_, j) => j !== i),
    });
  };

  /* ── display helpers ── */
  const resolutionLabel = (c: RenderProfileConfig): string => {
    const scale = c.video.output_scale;
    const orient = c.video.orientation === "vertical" ? "Vertical" : "Horizontal";
    return `${scale}p ${orient}`;
  };
  const workflowLabel = (mode: string): string =>
    mode === "subtitle_only" ? "Subtitle Only" : "TTS Dubbed";

  if (loading) return <SkeletonPanel lines={6} />;

  return (
    <Card inset>
      <CardHeader>
        <CardTitle>Render Studio</CardTitle>
        <div className="flex gap-2">
          <Button variant="ghost" size="sm" onClick={fetchProfiles}>
            <RefreshCw size={14} />
            Refresh
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={() => {
              if (showAddForm && !editingId) {
                resetForm();
                return;
              }
              resetForm();
              setShowAddForm(true);
            }}
          >
            <Plus size={14} />
            {showAddForm && !editingId ? "Close" : "Add Profile"}
          </Button>
        </div>
      </CardHeader>

      {/* ── Add / Edit form ── */}
      {showAddForm && (
        <form onSubmit={handleSubmit} className="mb-6 space-y-5">
          <p className="text-sm font-semibold text-content">
            {editingId ? "Edit Profile" : "New Profile"}
          </p>

          {/* General */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <p className="text-xs font-semibold text-content uppercase tracking-wider">
              General
            </p>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <Field label="Name" required>
                <input
                  className={inputClass}
                  placeholder="My profile"
                  value={profileName}
                  onChange={(e) => setProfileName(e.target.value)}
                />
              </Field>
              <label className="flex items-center gap-2 text-sm text-content self-end pb-2">
                <input
                  type="checkbox"
                  checked={profileEnabled}
                  onChange={(e) => setProfileEnabled(e.target.checked)}
                  className="rounded border-border"
                />
                Enabled
              </label>
            </div>
            <div className="grid grid-cols-2 gap-4">
              <Field label="Workflow mode">
                <select
                  className={inputClass}
                  value={config.workflow.mode}
                  onChange={(e) =>
                    setWorkflow({
                      mode: e.target.value as "tts_dubbed" | "subtitle_only",
                    })
                  }
                >
                  <option value="tts_dubbed">TTS Dubbed</option>
                  <option value="subtitle_only">Subtitle Only</option>
                </select>
              </Field>
              <Field label="Final speed">
                <input
                  className={inputClass}
                  type="number"
                  min={0.5}
                  max={2}
                  step={0.1}
                  value={config.final_speed}
                  onChange={(e) =>
                    setConfig((c) => ({ ...c, final_speed: Number(e.target.value) }))
                  }
                />
              </Field>
            </div>
          </div>

          {/* Video & Output */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <p className="text-xs font-semibold text-content uppercase tracking-wider">
              Video &amp; Output
            </p>
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
              <Field label="Output scale (px)">
                <input
                  className={inputClass}
                  type="number"
                  min={1}
                  value={config.video.output_scale}
                  onChange={(e) => setVideo({ output_scale: Number(e.target.value) })}
                />
              </Field>
              <Field label="Orientation">
                <select
                  className={inputClass}
                  value={config.video.orientation}
                  onChange={(e) =>
                    setVideo({
                      orientation: e.target.value as "horizontal" | "vertical",
                    })
                  }
                >
                  <option value="horizontal">Horizontal</option>
                  <option value="vertical">Vertical</option>
                </select>
              </Field>
              <Field label="Zoom">
                <input
                  className={inputClass}
                  type="number"
                  min={0.5}
                  max={3}
                  step={0.1}
                  value={config.video.zoom}
                  onChange={(e) => setVideo({ zoom: Number(e.target.value) })}
                />
              </Field>
            </div>
            <div className="flex flex-wrap gap-6">
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.video.flip}
                  onChange={(e) => setVideo({ flip: e.target.checked })}
                  className="rounded border-border"
                />
                Flip
              </label>
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.video.background_blur}
                  onChange={(e) => setVideo({ background_blur: e.target.checked })}
                  className="rounded border-border"
                />
                Background blur
              </label>
            </div>
            {/* Blur regions */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-content">Blur regions</span>
                <Button type="button" variant="ghost" size="sm" onClick={addBlurRegion}>
                  <Plus size={12} />
                  Add region
                </Button>
              </div>
              {config.video.blur_regions.map((r, i) => (
                <div
                  key={i}
                  className="flex flex-wrap items-end gap-2 rounded-lg border border-border bg-surface p-2"
                >
                  <Field label="X">
                    <input
                      className={`${inputClass} w-20`}
                      type="number"
                      value={r.x}
                      onChange={(e) => updateBlurRegion(i, { x: Number(e.target.value) })}
                    />
                  </Field>
                  <Field label="Y">
                    <input
                      className={`${inputClass} w-20`}
                      type="number"
                      value={r.y}
                      onChange={(e) => updateBlurRegion(i, { y: Number(e.target.value) })}
                    />
                  </Field>
                  <Field label="W">
                    <input
                      className={`${inputClass} w-20`}
                      type="number"
                      value={r.w}
                      onChange={(e) => updateBlurRegion(i, { w: Number(e.target.value) })}
                    />
                  </Field>
                  <Field label="H">
                    <input
                      className={`${inputClass} w-20`}
                      type="number"
                      value={r.h}
                      onChange={(e) => updateBlurRegion(i, { h: Number(e.target.value) })}
                    />
                  </Field>
                  <Field label="Sigma">
                    <input
                      className={`${inputClass} w-20`}
                      type="number"
                      value={r.sigma}
                      onChange={(e) => updateBlurRegion(i, { sigma: Number(e.target.value) })}
                    />
                  </Field>
                  <Button
                    type="button"
                    variant="danger"
                    size="sm"
                    onClick={() => removeBlurRegion(i)}
                    aria-label="Remove blur region"
                  >
                    <Trash2 size={12} />
                  </Button>
                </div>
              ))}
            </div>
          </div>

          {/* Subtitle */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <div className="flex items-center justify-between">
              <p className="text-xs font-semibold text-content uppercase tracking-wider">
                Subtitle
              </p>
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.subtitle.enabled}
                  onChange={(e) => setSubtitle({ enabled: e.target.checked })}
                  className="rounded border-border"
                />
                Enabled
              </label>
            </div>
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
              <Field label="Font family">
                <input
                  className={inputClass}
                  value={config.subtitle.font_family}
                  onChange={(e) => setSubtitle({ font_family: e.target.value })}
                />
              </Field>
              <Field label="Font size">
                <input
                  className={inputClass}
                  type="number"
                  value={config.subtitle.font_size}
                  onChange={(e) => setSubtitle({ font_size: Number(e.target.value) })}
                />
              </Field>
              <Field label="Font color">
                <div className="flex items-center gap-2">
                  <input type="color" value={config.subtitle.font_color} onChange={(e) => setSubtitle({ font_color: e.target.value })} className="h-8 w-8 rounded border border-border cursor-pointer" />
                  <input className={inputClass} value={config.subtitle.font_color} onChange={(e) => setSubtitle({ font_color: e.target.value })} placeholder="#ffffff" />
                </div>
              </Field>
              <Field label="Outline width">
                <input
                  className={inputClass}
                  type="number"
                  value={config.subtitle.outline_width}
                  onChange={(e) =>
                    setSubtitle({ outline_width: Number(e.target.value) })
                  }
                />
              </Field>
              <Field label="Outline color">
                <div className="flex items-center gap-2">
                  <input type="color" value={config.subtitle.outline_color} onChange={(e) => setSubtitle({ outline_color: e.target.value })} className="h-8 w-8 rounded border border-border cursor-pointer" />
                  <input className={inputClass} value={config.subtitle.outline_color} onChange={(e) => setSubtitle({ outline_color: e.target.value })} placeholder="#000000" />
                </div>
              </Field>
              <Field label="Shadow">
                <input
                  className={inputClass}
                  type="number"
                  value={config.subtitle.shadow}
                  onChange={(e) => setSubtitle({ shadow: Number(e.target.value) })}
                />
              </Field>
            </div>
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
              <Field label="Position">
                <select
                  className={inputClass}
                  value={config.subtitle.position}
                  onChange={(e) =>
                    setSubtitle({
                      position: e.target.value as "bottom" | "manual",
                    })
                  }
                >
                  <option value="bottom">Bottom</option>
                  <option value="manual">Manual</option>
                </select>
              </Field>
              <Field label="Alignment">
                <select
                  className={inputClass}
                  value={config.subtitle.alignment}
                  onChange={(e) => setSubtitle({ alignment: e.target.value })}
                >
                  <option value="center">Center</option>
                  <option value="left">Left</option>
                  <option value="right">Right</option>
                </select>
              </Field>
              <Field label="Margin V">
                <input
                  className={inputClass}
                  type="number"
                  value={config.subtitle.margin_v}
                  onChange={(e) => setSubtitle({ margin_v: Number(e.target.value) })}
                />
              </Field>
              <Field label="Margin L">
                <input
                  className={inputClass}
                  type="number"
                  value={config.subtitle.margin_l}
                  onChange={(e) => setSubtitle({ margin_l: Number(e.target.value) })}
                />
              </Field>
              <Field label="Margin R">
                <input
                  className={inputClass}
                  type="number"
                  value={config.subtitle.margin_r}
                  onChange={(e) => setSubtitle({ margin_r: Number(e.target.value) })}
                />
              </Field>
            </div>
            <div className="flex flex-wrap gap-6">
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.subtitle.bold}
                  onChange={(e) => setSubtitle({ bold: e.target.checked })}
                  className="rounded border-border"
                />
                Bold
              </label>
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.subtitle.italic}
                  onChange={(e) => setSubtitle({ italic: e.target.checked })}
                  className="rounded border-border"
                />
                Italic
              </label>
            </div>
          </div>

          {/* Logo */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <div className="flex items-center justify-between">
              <p className="text-xs font-semibold text-content uppercase tracking-wider">
                Logo
              </p>
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.logo.enabled}
                  onChange={(e) => setLogo({ enabled: e.target.checked })}
                  className="rounded border-border"
                />
                Enabled
              </label>
            </div>
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
              <Field label="Path">
                <input
                  className={inputClass}
                  value={config.logo.path}
                  onChange={(e) => setLogo({ path: e.target.value })}
                />
              </Field>
              <Field label="Scale">
                <input
                  className={inputClass}
                  type="number"
                  min={0}
                  max={1}
                  step={0.1}
                  value={config.logo.scale}
                  onChange={(e) => setLogo({ scale: Number(e.target.value) })}
                />
              </Field>
              <Field label="Opacity">
                <input
                  className={inputClass}
                  type="number"
                  min={0}
                  max={1}
                  step={0.1}
                  value={config.logo.opacity}
                  onChange={(e) => setLogo({ opacity: Number(e.target.value) })}
                />
              </Field>
              <Field label="Position">
                <select
                  className={inputClass}
                  value={config.logo.position}
                  onChange={(e) =>
                    setLogo({
                      position: e.target.value as
                        | "top-right"
                        | "top-left"
                        | "bottom-right"
                        | "bottom-left",
                    })
                  }
                >
                  <option value="top-right">Top Right</option>
                  <option value="top-left">Top Left</option>
                  <option value="bottom-right">Bottom Right</option>
                  <option value="bottom-left">Bottom Left</option>
                </select>
              </Field>
            </div>
          </div>

          {/* Audio & Sync */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <p className="text-xs font-semibold text-content uppercase tracking-wider">
              Audio &amp; Sync
            </p>
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
              <Field label="Pre-slow ratio">
                <input
                  className={inputClass}
                  type="number"
                  min={0.5}
                  max={1}
                  step={0.05}
                  value={config.sync.pre_slow_ratio}
                  onChange={(e) =>
                    setSync({ pre_slow_ratio: Number(e.target.value) })
                  }
                />
              </Field>
              <Field label="Silence threshold (dB)">
                <input
                  className={inputClass}
                  type="number"
                  min={-60}
                  max={0}
                  value={config.sync.silence_threshold_db}
                  onChange={(e) =>
                    setSync({ silence_threshold_db: Number(e.target.value) })
                  }
                />
              </Field>
              <Field label="Safe margin (s)">
                <input
                  className={inputClass}
                  type="number"
                  min={0}
                  step={0.1}
                  value={config.sync.safe_margin_seconds}
                  onChange={(e) =>
                    setSync({ safe_margin_seconds: Number(e.target.value) })
                  }
                />
              </Field>
              <Field label="Max additional speed">
                <input
                  className={inputClass}
                  type="number"
                  min={1}
                  max={2}
                  step={0.05}
                  value={config.sync.max_additional_speed}
                  onChange={(e) =>
                    setSync({ max_additional_speed: Number(e.target.value) })
                  }
                />
              </Field>
              <Field label="Min additional speed">
                <input
                  className={inputClass}
                  type="number"
                  min={0.5}
                  max={1}
                  step={0.05}
                  value={config.sync.min_additional_speed}
                  onChange={(e) =>
                    setSync({ min_additional_speed: Number(e.target.value) })
                  }
                />
              </Field>
            </div>
          </div>

          {/* TTS & Voice */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <p className="text-xs font-semibold text-content uppercase tracking-wider">
              TTS &amp; Voice
            </p>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <Field label="TTS Voice">
                <select
                  className={inputClass}
                  value={config.tts.voice_id}
                  onChange={(e) => {
                    const voiceId = e.target.value;
                    // Auto-derive engine from selected voice
                    const picked = voices.find((vv) => vv.voice_id === voiceId);
                    setTts({ voice_id: voiceId, engine: picked?.provider || "tiktok" });
                  }}
                >
                  <option value="">Auto</option>
                  {voices.map((vv) => (
                    <option key={vv.voice_id} value={vv.voice_id}>
                      {vv.name} ({vv.provider})
                    </option>
                  ))}
                </select>
              </Field>
            </div>
          </div>

          {/* Lip Sync */}
          <div className="rounded-xl border border-border bg-surface-muted p-4 space-y-4">
            <div className="flex items-center justify-between">
              <p className="text-xs font-semibold text-content uppercase tracking-wider">
                Lip Sync
              </p>
              <label className="flex items-center gap-2 text-sm text-content">
                <input
                  type="checkbox"
                  checked={config.lip_sync.enabled}
                  onChange={(e) => setLipSync({ enabled: e.target.checked })}
                  className="rounded border-border"
                />
                Enabled
              </label>
            </div>
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
              <Field label="Model">
                <select
                  className={inputClass}
                  value={config.lip_sync.model}
                  onChange={(e) =>
                    setLipSync({
                      model: e.target.value as "wav2lip_gan" | "wav2lip",
                    })
                  }
                >
                  <option value="wav2lip_gan">Wav2Lip GAN</option>
                  <option value="wav2lip">Wav2Lip</option>
                </select>
              </Field>
              <Field label="Resize factor">
                <input
                  className={inputClass}
                  type="number"
                  min={1}
                  max={4}
                  value={config.lip_sync.resize_factor}
                  onChange={(e) =>
                    setLipSync({ resize_factor: Number(e.target.value) })
                  }
                />
              </Field>
            </div>
          </div>

          {/* Form actions */}
          <div className="flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={resetForm} type="button">
              Cancel
            </Button>
            <Button
              type="submit"
              size="sm"
              disabled={saving || cloneSaving || !profileName.trim()}
            >
              {saving ? (
                <>
                  <RefreshCw size={14} className="animate-spin" />
                  Saving...
                </>
              ) : (
                <>
                  <Save size={14} />
                  {editingId ? "Update" : "Save"}
                </>
              )}
            </Button>
          </div>
        </form>
      )}

      {/* ── Profile cards ── */}
      {profiles.length === 0 && !showAddForm ? (
        <EmptyState
          icon={Palette}
          title="No render profiles"
          description="Add a profile to define render settings for your videos."
          action={
            <Button
              size="sm"
              onClick={() => {
                resetForm();
                setShowAddForm(true);
              }}
            >
              <Plus size={14} />
              Add Profile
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
                    {resolutionLabel(p.config)}
                  </p>
                </div>
                {!p.enabled && <Badge status="disabled" />}
              </div>
              <div className="flex flex-wrap gap-1.5 text-xs text-content-muted">
                <span className="rounded-md bg-surface-muted px-2 py-0.5">
                  {workflowLabel(p.config.workflow.mode)}
                </span>
                {p.config.subtitle.enabled && (
                  <span className="rounded-md bg-surface-muted px-2 py-0.5">
                    Subtitles
                  </span>
                )}
                {p.config.logo.enabled && (
                  <span className="rounded-md bg-surface-muted px-2 py-0.5">
                    Logo
                  </span>
                )}
              </div>
              <div className="flex flex-wrap gap-2 text-[11px] text-content-subtle">
                <span>Zoom: {p.config.video.zoom}x</span>
                <span>Speed: {p.config.final_speed}x</span>
              </div>
              <div className="flex gap-2 pt-1">
                <Button variant="ghost" size="sm" onClick={() => openEdit(p)}>
                  <Settings2 size={14} />
                  Edit
                </Button>
                <Button variant="ghost" size="sm" onClick={() => handleClone(p)} disabled={cloneSaving}>
                  <Plus size={14} />
                  Clone
                </Button>
                {deleteConfirm === p.id ? (
                  <div className="flex gap-1 items-center">
                    <Button
                      variant="danger"
                      size="sm"
                      onClick={() => handleDelete(p.id)}
                    >
                      Confirm
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setDeleteConfirm(null)}
                    >
                      Cancel
                    </Button>
                  </div>
                ) : (
                  <Button
                    variant="danger"
                    size="sm"
                    onClick={() => setDeleteConfirm(p.id)}
                  >
                    <Trash2 size={14} />
                    Delete
                  </Button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </Card>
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

interface DefaultsData {
  render_profile_id: string;
  voice_id: string;
  upload_immediately: boolean;
}

const DEFAULTS_EMPTY: DefaultsData = {
  render_profile_id: "",
  voice_id: "",
  upload_immediately: false,
};

function DefaultConfigSection() {
  const [profiles, setProfiles] = useState<RenderProfile[]>([]);
  const [voices, setVoices] = useState<Voice[]>([]);
  const [defaults, setDefaults] = useState<DefaultsData>(DEFAULTS_EMPTY);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const fetchAll = useCallback(async () => {
    setError(null);
    try {
      const [p, v, s] = await Promise.all([
        getRenderProfiles(),
        getVoices(),
        getSettings(),
      ]);
      setProfiles(p as RenderProfile[]);
      setVoices(v as Voice[]);

      // Extract defaults from settings response
      const sData = unwrapSettingsResponse(s);
      const raw = sData?.defaults ?? {};
      setDefaults({
        render_profile_id: (raw.render_profile_id ?? "") as string,
        voice_id: (raw.voice_id ?? "") as string,
        upload_immediately: Boolean(raw.upload_immediately),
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
        {/* Default Render Profile */}
        <Field label="Default Render Profile">
          <select
            className={inputClass}
            value={defaults.render_profile_id}
            onChange={(e) =>
              setDefaults((d) => ({ ...d, render_profile_id: e.target.value }))
            }
          >
            <option value="">None (use built-in default)</option>
            {profiles.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </Field>

        {/* Default Voice */}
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

        {/* Upload Immediately toggle */}
        <label className="flex items-center gap-2 text-sm text-content">
          <input
            type="checkbox"
            checked={defaults.upload_immediately}
            onChange={(e) =>
              setDefaults((d) => ({ ...d, upload_immediately: e.target.checked }))
            }
            className="rounded border-border"
          />
          Upload Immediately
        </label>

        <div className="flex justify-end">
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
  models?: string[];
}

const PROVIDER_TYPE_OPTIONS = [
  { value: "openai_compatible", label: "OpenAI compatible" },
  { value: "ollama", label: "Ollama" },
  { value: "copilot", label: "Copilot" },
  { value: "remote_tts", label: "Remote TTS" },
] as const;

function AIProvidersSection() {
  const [providers, setProviders] = useState<AIProvider[]>([]);
  const [loading, setLoading] = useState(true);
  const [testingId, setTestingId] = useState<number | null>(null);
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
        const arr = Array.isArray(r) ? r : (r as any).providers ?? (r as any).items ?? [];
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
      await apiRequest("/api/providers/", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          provider_type: providerType,
          base_url: baseUrl.trim() || undefined,
          api_key: apiKey.trim() || undefined,
        }),
      });
      setName("");
      setProviderType("openai_compatible");
      setBaseUrl("");
      setApiKey("");
      await fetchProviders();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to add provider");
    } finally {
      setSaving(false);
    }
  };

  /* ── Test connection ── */
  const handleTest = async (id: number) => {
    if (testingId !== null) return;
    setTestingId(id);
    setError(null);
    try {
      await apiRequest(
        `/api/providers/${id}/connect`,
        { method: "POST" },
      );
      showToast("success", "Connection successful");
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
                  <th className="py-2 pr-4">API Key</th>
                  <th className="py-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {providers.map((p) => (
                  <tr key={p.id} className="border-b border-border/50">
                    <td className="py-2 pr-4 font-medium text-content">{p.name}</td>
                    <td className="py-2 pr-4 text-content-muted">{p.provider_type}</td>
                    <td className="py-2 pr-4 text-content-subtle font-mono text-xs">
                      {p.base_url ? (
                        <span className="truncate max-w-[200px] inline-block align-middle">
                          {p.base_url}
                        </span>
                      ) : (
                        <span className="italic text-content-muted">default</span>
                      )}
                    </td>
                    <td className="py-2 pr-4">
                      <Badge status={p.api_key_set ? "active" : "disabled"} />
                    </td>
                    <td className="py-2 text-right">
                      <div className="flex items-center justify-end gap-2">
                        <Button
                          variant="ghost"
                          size="sm"
                          disabled={testingId !== null}
                          onClick={() => handleTest(p.id)}
                        >
                          <Activity size={14} />
                          {testingId === p.id ? "Testing..." : "Test Connection"}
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
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Card>
  );
}

export { TTSSection, RenderStudioSection, BrowserIdentitiesSection, DefaultConfigSection, AIProvidersSection };
