import { useState, useEffect, useCallback } from "react";
import { Card, Button, Badge, SkeletonPanel, StatusIndicator } from "../../components/ui";
import {
  Save,
  Plus,
  RefreshCcw,
  Power,
  Activity,
  Trash2,
  Settings2,
  XCircle,
  CheckCircle2 as CheckCircle,
} from "../../lib/icons";
import {
  getSettings,
  getWorkers,
  getUploadProfiles,
  startWorker,
  stopWorker,
  restartWorker,
  mutateAllWorkers,
  saveSettings,
} from "../../lib/api";
import type { WorkerInfo, TranslationTierConfig, AIProviderConfig } from "../../lib/types";
import { TTSSection, RenderStudioSection, BrowserIdentitiesSection, DefaultConfigSection, AIProvidersSection } from "./SettingsSections";
import { openRealtimeChannel } from "../../lib/realtime";

/* ── Tab definitions ── */
const TABS = [
  { key: "workers", label: "Workers" },
  { key: "tiers", label: "Tiers" },
  { key: "providers", label: "AI Providers" },
  { key: "defaults", label: "Defaults" },
  { key: "tts", label: "TTS Voices" },
  { key: "render", label: "Render Studio" },
  { key: "browser", label: "Browser Identities" },
] as const;

type TabKey = (typeof TABS)[number]["key"];

/* ── SettingsPage ── */
function SettingsPage() {
  const [activeTab, setActiveTab] = useState<TabKey>("workers");
  const [workers, setWorkers] = useState<WorkerInfo[]>([]);
  const [uploadProfiles, setUploadProfiles] = useState<any[]>([]);
  const [settings, setSettings] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  /* ── Tiers form state ── */
  const [tiers, setTiers] = useState<TranslationTierConfig[]>([]);
  const [providers, setProviders] = useState<AIProviderConfig[]>([]);

  /* ── Confirm state ── */
  const [confirmMsg, setConfirmMsg] = useState<string | null>(null);
  const [confirmAction, setConfirmAction] = useState<(() => void) | null>(null);

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const [w, up, s] = await Promise.all([
        getWorkers(),
        getUploadProfiles(),
        getSettings(),
      ]);
      setWorkers(w as WorkerInfo[]);
      setUploadProfiles(up as any[]);
      setSettings(s as any);

      // Extract tiers & providers from nested envelope
      const sRaw = s as any;
      const sData = sRaw?.data?.settings ?? sRaw?.settings ?? sRaw;
      if (sData?.shared_tier_configs) setTiers(sData.shared_tier_configs as TranslationTierConfig[]);
      if (sData?.ai_providers) setProviders(sData.ai_providers as AIProviderConfig[]);
      else if (sData?.providers) setProviders(sData.providers as AIProviderConfig[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load settings");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
    const interval = setInterval(() => {
      getWorkers()
        .then((w) => setWorkers(w as WorkerInfo[]))
        .catch(() => {});
    }, 8000);
    const ws = openRealtimeChannel("/ws/status");
    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        if (Array.isArray(data.workers)) {
          setWorkers(data.workers as WorkerInfo[]);
        }
      } catch {
        // ignore malformed messages
      }
    };
    return () => {
      clearInterval(interval);
      ws.close();
    };
  }, [fetchData]);

  /* ── Worker actions with confirm ── */
  const confirmThen = useCallback((msg: string, fn: () => Promise<unknown>) => {
    setConfirmMsg(msg);
    setConfirmAction(() => async () => {
      setConfirmMsg(null);
      setError(null);
      try {
        await fn();
        setWorkers((await getWorkers()) as WorkerInfo[]);
      } catch (e) {
        setError(e instanceof Error ? e.message : "Action failed");
      }
    });
  }, []);

  const handleAllWorkers = useCallback(
    (action: "start" | "stop" | "restart") => {
      confirmThen(
        `${action === "start" ? "Start" : action === "stop" ? "Stop" : "Restart"} all workers?`,
        () => mutateAllWorkers(action),
      );
    },
    [confirmThen],
  );

  const handleSingleWorker = useCallback(
    (name: string, action: "start" | "stop" | "restart") => {
      const fn =
        action === "start"
          ? () => startWorker(name)
          : action === "stop"
          ? () => stopWorker(name)
          : () => restartWorker(name);
      confirmThen(`${action} worker "${name}"?`, fn);
    },
    [confirmThen],
  );

  /* ── Tiers handlers ── */
  const addTier = useCallback(() => {
    setTiers((prev) => [
      ...prev,
      { provider: "", model: "", enabled: true, provider_id: undefined, batch_size: undefined },
    ]);
  }, []);

  const updateTier = useCallback((index: number, field: string, value: any) => {
    setTiers((prev) => {
      const next = [...prev];
      (next[index] as any)[field] = value;
      return next;
    });
  }, []);

  const removeTier = useCallback((index: number) => {
    setTiers((prev) => prev.filter((_, i) => i !== index));
  }, []);

  const moveTier = useCallback((index: number, dir: -1 | 1) => {
    setTiers((prev) => {
      const next = [...prev];
      const target = index + dir;
      if (target < 0 || target >= next.length) return next;
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  }, []);

  const saveTiers = useCallback(async () => {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      await saveSettings({ translation_tiers: tiers }, "Update translation tiers");
      setSuccess("Tiers saved successfully");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save tiers");
    } finally {
      setSaving(false);
    }
  }, [tiers]);

  /* ── Stats ── */
  const runningCount = workers.filter((w) => w.status === "running").length;
  const stoppedCount = workers.filter((w) => w.status !== "running").length;
  const totalInstances = workers.reduce((sum, w) => sum + (w.running || 0), 0);
  const totalQueue = workers.reduce((sum, w) => sum + (w.queue_size || 0), 0);

  if (loading) {
    return (
      <div className="space-y-4">
        <div className="flex gap-2 border-b border-border pb-2">
          {TABS.map((t) => (
            <div key={t.key} className="h-9 w-24 animate-pulse rounded-lg bg-surface-muted" />
          ))}
        </div>
        <SkeletonPanel lines={8} />
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-2">
        <Settings2 weight="bold" className="h-5 w-5 text-content-subtle" />
        <h1 className="text-lg font-semibold text-content">Settings</h1>
      </div>

      {/* Confirm dialog */}
      {confirmMsg && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40">
          <div className="w-full max-w-sm rounded-2xl border border-border bg-surface p-6 shadow-lg">
            <p className="mb-4 text-sm text-content">{confirmMsg}</p>
            <div className="flex justify-end gap-3">
              <Button variant="secondary" size="sm" onClick={() => { setConfirmMsg(null); setConfirmAction(null); }}>
                Cancel
              </Button>
              <Button variant="danger" size="sm" onClick={() => confirmAction?.()}>
                Confirm
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Messages */}
      {success && (
        <div className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          <CheckCircle weight="fill" className="h-4 w-4 shrink-0" />
          {success}
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
        </div>
      )}

      {/* Tab bar */}
      <div className="flex gap-1 border-b border-border pb-px">
        {TABS.map((tab) => (
          <button
            key={tab.key}
            onClick={() => setActiveTab(tab.key)}
            className={`rounded-t-lg px-4 py-2.5 text-sm font-medium transition-all ${
              activeTab === tab.key
                ? "bg-surface text-content shadow-sm ring-1 ring-border"
                : "text-content-muted hover:text-content"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* ── Workers tab ── */}
      {activeTab === "workers" && (
        <div className="space-y-5">
          {/* Summary pills */}
          <div className="flex flex-wrap gap-2">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-surface px-3 py-1.5 text-xs font-medium shadow-sm">
              <Activity weight="fill" className="h-3 w-3 text-content-subtle" />
              Workers: {workers.length}
            </span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-xs font-medium text-emerald-700 shadow-sm dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300">
              <CheckCircle weight="fill" className="h-3 w-3" />
              Running: {runningCount}
            </span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-rose-200 bg-rose-50 px-3 py-1.5 text-xs font-medium text-rose-700 shadow-sm dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300">
              <XCircle weight="fill" className="h-3 w-3" />
              Stopped: {stoppedCount}
            </span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700 shadow-sm dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300">
              <Activity weight="fill" className="h-3 w-3" />
              Instances: {totalInstances}
            </span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-200 bg-amber-50 px-3 py-1.5 text-xs font-medium text-amber-700 shadow-sm dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
              <Settings2 weight="fill" className="h-3 w-3" />
              Queue: {totalQueue}
            </span>
          </div>

          {/* Global actions */}
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="primary" onClick={() => handleAllWorkers("start")}>
              <Power weight="bold" className="h-3.5 w-3.5" />
              Start All
            </Button>
            <Button size="sm" variant="secondary" onClick={() => handleAllWorkers("restart")}>
              <RefreshCcw weight="bold" className="h-3.5 w-3.5" />
              Restart All
            </Button>
            <Button size="sm" variant="danger" onClick={() => handleAllWorkers("stop")}>
              <XCircle weight="bold" className="h-3.5 w-3.5" />
              Stop All
            </Button>
          </div>

          {/* Worker cards */}
          {workers.length === 0 ? (
            <p className="text-sm text-content-muted">No workers registered.</p>
          ) : (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
              {workers.map((w) => {
                const isRunning = w.status === "running";
                return (
                  <div
                    key={w.name}
                    className="rounded-card border border-border bg-surface p-4 shadow-sm"
                  >
                    <div className="mb-3 flex items-center justify-between">
                      <div className="flex items-center gap-2">
                        <Settings2 weight="fill" className="h-4 w-4 text-content-subtle" />
                        <span className="text-sm font-semibold text-content">{w.name}</span>
                        <StatusIndicator tone={isRunning ? "live" : "idle"} pulse={isRunning} size={6} />
                      </div>
                      <Badge status={w.status} />
                    </div>
                    <div className="mb-3 grid grid-cols-2 gap-1.5 text-xs">
                      <div className="rounded bg-surface-muted px-2 py-1">
                        <span className="text-content-subtle">Running: </span>
                        <span className="font-semibold text-content">{w.running}</span>
                      </div>
                      <div className="rounded bg-surface-muted px-2 py-1">
                        <span className="text-content-subtle">Expected: </span>
                        <span className="font-semibold text-content">{w.expected ?? "-"}</span>
                      </div>
                      <div className="rounded bg-surface-muted px-2 py-1">
                        <span className="text-content-subtle">Queue: </span>
                        <span className="font-semibold text-content">{w.queue_size ?? 0}</span>
                      </div>
                      <div className="rounded bg-surface-muted px-2 py-1">
                        <span className="text-content-subtle">Processed: </span>
                        <span className="font-semibold text-content">{w.processed ?? 0}</span>
                      </div>
                    </div>
                    <div className="flex gap-1.5">
                      <Button size="sm" variant="primary" onClick={() => handleSingleWorker(w.name, "start")} disabled={isRunning}>
                        Start
                      </Button>
                      <Button size="sm" variant="secondary" onClick={() => handleSingleWorker(w.name, "restart")}>
                        Restart
                      </Button>
                      <Button size="sm" variant="danger" onClick={() => handleSingleWorker(w.name, "stop")} disabled={!isRunning}>
                        Stop
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* Bilibili profile overrides */}
          {settings && (
            <Card inset className="space-y-3">
              <h3 className="text-sm font-semibold text-content">Bilibili Profile Overrides</h3>
              <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-content-muted">Cookie</label>
                  <select className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none">
                    <option value="">Default</option>
                    {uploadProfiles.map((p: any) => (
                      <option key={p.id} value={p.id}>{p.name || p.id}</option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-content-muted">Render Profile</label>
                  <select className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none">
                    <option value="">Default</option>
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-content-muted">Voice</label>
                  <select className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none">
                    <option value="">Default</option>
                  </select>
                </div>
              </div>
            </Card>
          )}
        </div>
      )}

      {/* ── Tiers tab ── */}
      {activeTab === "tiers" && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-content">Translation Tiers</h2>
            <div className="flex gap-2">
              <Button size="sm" variant="secondary" onClick={addTier}>
                <Plus weight="bold" className="h-3.5 w-3.5" />
                Add Tier
              </Button>
              <Button size="sm" variant="primary" onClick={saveTiers} disabled={saving}>
                <Save weight="bold" className="h-3.5 w-3.5" />
                {saving ? "Saving..." : "Save Tiers"}
              </Button>
            </div>
          </div>

          {tiers.length === 0 ? (
            <p className="text-sm text-content-muted">No translation tiers configured. Add one to get started.</p>
          ) : (
            <div className="space-y-3">
              {tiers.map((tier, i) => (
                <div
                  key={i}
                  className="flex flex-wrap items-end gap-3 rounded-card border border-border bg-surface p-4"
                >
                  {/* Provider */}
                  <div className="min-w-[140px] flex-1">
                    <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">Provider</label>
                    <select
                      value={tier.provider}
                      onChange={(e) => updateTier(i, "provider", e.target.value)}
                      className="w-full rounded-lg border border-border bg-surface px-3 py-1.5 text-xs text-content focus:border-primary focus:outline-none"
                    >
                      <option value="">Select provider</option>
                      {providers.map((p) => (
                        <option key={p.id} value={p.name || p.provider_type}>{p.name || p.provider_type}</option>
                      ))}
                    </select>
                  </div>

                  {/* Model */}
                  <div className="min-w-[120px] flex-1">
                    <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">Model</label>
                    {(() => {
                      const selectedProvider = providers.find((p) => (p.name || p.provider_type) === tier.provider);
                      const models = selectedProvider?.cached_models || [];
                      if (models.length > 0) {
                        return (
                          <select
                            value={tier.model ?? ""}
                            onChange={(e) => updateTier(i, "model", e.target.value)}
                            className="w-full rounded-lg border border-border bg-surface px-3 py-1.5 text-xs text-content focus:border-primary focus:outline-none"
                          >
                            <option value="">Select model</option>
                            {models.map((m) => (
                              <option key={m} value={m}>{m}</option>
                            ))}
                          </select>
                        );
                      }
                      return (
                        <input
                          type="text"
                          value={tier.model ?? ""}
                          onChange={(e) => updateTier(i, "model", e.target.value)}
                          placeholder="model name"
                          className="w-full rounded-lg border border-border bg-surface px-3 py-1.5 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
                        />
                      );
                    })()}
                  </div>

                  {/* Enabled toggle */}
                  <div className="flex items-center gap-2">
                    <label className="flex items-center gap-1.5 text-xs text-content-muted">
                      <input
                        type="checkbox"
                        checked={tier.enabled}
                        onChange={(e) => updateTier(i, "enabled", e.target.checked)}
                        className="rounded border-border text-primary focus:ring-primary/30"
                      />
                      Enabled
                    </label>
                  </div>

                  {/* Actions */}
                  <div className="flex items-center gap-1">
                    <Button size="sm" variant="ghost" onClick={() => moveTier(i, -1)} disabled={i === 0} title="Move up">
                      <RefreshCcw weight="bold" className="h-3 w-3" />
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => moveTier(i, 1)} disabled={i === tiers.length - 1} title="Move down">
                      <RefreshCcw weight="bold" className="h-3 w-3 scale-y-[-1]" />
                    </Button>
                    <Button size="sm" variant="ghost" onClick={() => removeTier(i)} className="text-rose-500">
                      <Trash2 weight="bold" className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* ── TTS tab ── */}
      {activeTab === "tts" && <TTSSection />}

      {/* ── AI Providers tab ── */}
      {activeTab === "providers" && <AIProvidersSection />}

      {/* ── Defaults tab ── */}
      {activeTab === "defaults" && <DefaultConfigSection />}

      {/* ── Render tab ── */}
      {activeTab === "render" && <RenderStudioSection />}

      {/* ── Browser tab ── */}
      {activeTab === "browser" && <BrowserIdentitiesSection />}
    </div>
  );
}

export { SettingsPage };
