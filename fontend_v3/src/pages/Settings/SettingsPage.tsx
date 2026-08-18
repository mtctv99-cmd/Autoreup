import { useState, useEffect, useCallback, useRef } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { Button, Badge, SkeletonPanel, StatusIndicator, PageHeader } from "../../components/ui";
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
  normalizeWorkerInfo,
  startWorker,
  stopWorker,
  restartWorker,
  scaleWorker,
  mutateAllWorkers,
  saveSettings,
  testTranslationTier,
} from "../../lib/api";
import type { WorkerInfo, TranslationTierConfig, AIProviderConfig } from "../../lib/types";
import { TTSSection, RenderStudioSection, DefaultConfigSection, AIProvidersSection } from "./SettingsSections";
import { openRealtimeChannel } from "../../lib/realtime";

/* ── Tab definitions ── */
const TABS = [
  { key: "workers", label: "Workers" },
  { key: "tiers", label: "Tiers" },
  { key: "providers", label: "AI Providers" },
  { key: "defaults", label: "Defaults" },
  { key: "tts", label: "TTS Voices" },
  { key: "render", label: "Render Studio" },
] as const;

type TabKey = (typeof TABS)[number]["key"];

type SettingsEnvelope = Record<string, unknown> | null | undefined;

const MASKED_VALUE = "********";

type TierTestState = { loading?: boolean; success?: boolean; message?: string; output?: string; test_kind?: string };

function unwrapSettings(settings: SettingsEnvelope): Record<string, unknown> {
  const s: Record<string, unknown> = settings ?? {};
  const data = s['data'];
  const inner = data && typeof data === 'object' ? (data as Record<string, unknown>)['settings'] : undefined;
  if (inner && typeof inner === 'object') return inner as Record<string, unknown>;
  const direct = s['settings'];
  if (direct && typeof direct === 'object') return direct as Record<string, unknown>;
  return s;
}

function normalizeTier(tier: any): TranslationTierConfig {
  return {
    provider_id: tier?.provider_id,
    provider: tier?.provider ?? "",
    model: tier?.model ?? "",
    enabled: typeof tier?.enabled === "boolean" ? tier.enabled : true,
    base_url: tier?.base_url,
    api_key: tier?.api_key,
    provider_name: tier?.provider_name,
    batch_size: tier?.batch_size,
  };
}

function resolveSharedTierConfigs(settings: SettingsEnvelope): TranslationTierConfig[] {
  const sData = unwrapSettings(settings);
  const workers = sData['workers'];
  const workersObj = workers && typeof workers === 'object' ? workers as Record<string, unknown> : undefined;
  const candidates: unknown[] = [
    sData['shared_tier_configs'],
    sData['translation_tiers'],
    sData['translate_tier_configs'],
    sData['metadata_tier_configs'],
    workersObj?.['SHARED_TIER_CONFIGS'],
    workersObj?.['TRANSLATE_TIER_CONFIGS'],
    workersObj?.['METADATA_TIER_CONFIGS'],
  ];
  const tiers = candidates.find(Array.isArray) ?? [];
  return tiers.map(normalizeTier);
}

function tierConfigsHash(tiers: TranslationTierConfig[]): string {
  return JSON.stringify(tiers.map(normalizeTier));
}

function sanitizeMasked(value: string | undefined): string | undefined {
  return value === MASKED_VALUE ? undefined : value;
}

function sanitizeTier(tier: TranslationTierConfig): TranslationTierConfig {
  const sanitized = normalizeTier(tier);
  sanitized.api_key = sanitizeMasked(sanitized.api_key);
  sanitized.base_url = sanitizeMasked(sanitized.base_url);
  return sanitized;
}


function providerTypeToTierProvider(providerType?: string): string {
  if (providerType === "ollama") return "ollama_cloud";
  if (providerType === "copilot") return "copilot";
  return "proxyapi";
}

function providerTypeToTestProvider(providerType?: string, tierProvider?: string): string {
  if (providerType === "ollama" || tierProvider === "ollama_cloud") return "ollama";
  if (providerType === "copilot" || tierProvider === "copilot") return "copilot";
  return tierProvider || "proxyapi";
}

function isCopilotProvider(provider?: AIProviderConfig): boolean {
  return provider?.provider_type === "copilot";
}

function providerLabel(provider?: AIProviderConfig, tier?: TranslationTierConfig): string {
  return provider?.name || tier?.provider_name || tier?.provider || "No provider";
}

function buildTierSettingsPayload(settings: SettingsEnvelope, tiers: TranslationTierConfig[]) {
  const sData = unwrapSettings(settings);
  const sanitizedTiers = tiers.map(sanitizeTier);
  return {
    ...sData,
    shared_tier_configs: sanitizedTiers,
  };
}

/* ── SettingsPage ── */
function SettingsPage() {
  const [activeTab, setActiveTab] = useState<TabKey>("workers");
  const [workers, setWorkers] = useState<WorkerInfo[]>([]);
  // upload profile state managed in SettingsSections
  const [settings, setSettings] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  /* ── WebSocket connection status ── */
  const [wsStatus, setWsStatus] = useState<"connected" | "disconnected" | "reconnecting">("connected");

  /* ── Tiers form state ── */
  const [tiers, setTiers] = useState<TranslationTierConfig[]>([]);
  const [providers, setProviders] = useState<AIProviderConfig[]>([]);
  const [tierDirty, setTierDirty] = useState(false);
  const [tierTests, setTierTests] = useState<Record<number, TierTestState>>({});
  const tierDirtyRef = useRef(false);
  const tierConfigsHashRef = useRef("[]");

  /* ── Confirm state ── */
  const [confirmMsg, setConfirmMsg] = useState<string | null>(null);
  const [confirmAction, setConfirmAction] = useState<(() => void) | null>(null);

  const fetchData = useCallback(async () => {
    try {
      setError(null);
      const [w, s] = await Promise.all([
        getWorkers(),
        getSettings(),
      ]);
      setWorkers(w as WorkerInfo[]);
      setSettings(s as any);

      // Extract tiers & providers from nested envelope
      const resolvedTiers = resolveSharedTierConfigs(s as SettingsEnvelope);
      const hashVal = tierConfigsHash(resolvedTiers);
      tierConfigsHashRef.current = hashVal;

      if (!tierDirtyRef.current) {
        setTiers(resolvedTiers);
        setTierDirty(false);
        tierDirtyRef.current = false;
      }

      const sRaw = s as any;
      const sData = sRaw?.data?.settings ?? sRaw?.settings ?? sRaw;
      const rawProviders = (sData?.ai_providers ?? sData?.providers ?? []) as AIProviderConfig[];
      // Only show LLM-capable providers for translation tiers (filter out remote_tts)
      setProviders(rawProviders.filter(p => p.provider_type !== 'remote_tts'));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load settings");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const currentDirty = tierConfigsHash(tiers) !== tierConfigsHashRef.current;
    setTierDirty(currentDirty);
    tierDirtyRef.current = currentDirty;
  }, [tiers]);

  useEffect(() => {
    fetchData();
    const interval = setInterval(() => {
      getWorkers()
        .then((w) => setWorkers(w as WorkerInfo[]))
        .catch((e) => console.warn("Worker poll failed:", e));
    }, 8000);
    const ws = openRealtimeChannel("/ws/status");
    setWsStatus("connected");
    ws.onopen = () => setWsStatus("connected");
    ws.onclose = () => setWsStatus((prev) => prev === "connected" ? "reconnecting" : "disconnected");
    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        if (Array.isArray(data.workers)) {
          setWorkers(data.workers.map(normalizeWorkerInfo));
        }
      } catch (e) {
        console.warn("Failed to parse WebSocket message:", e);
      }
    };
    return () => {
      clearInterval(interval);
      ws.close();
      setWsStatus("disconnected");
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
  const clearTierTest = useCallback((index: number) => {
    setTierTests((prev) => {
      const next = { ...prev };
      delete next[index];
      return next;
    });
  }, []);

  const addTier = useCallback(() => {
    const firstProvider = providers[0];
    setTiers((prev) => [
      ...prev,
      {
        provider: providerTypeToTierProvider(firstProvider?.provider_type),
        model: isCopilotProvider(firstProvider) ? "copilot" : "",
        enabled: true,
        provider_id: firstProvider?.id,
        batch_size: 100,
      },
    ]);
  }, [providers]);

  const updateTier = useCallback((index: number, field: string, value: any) => {
    setTiers((prev) => {
      const next = [...prev];
      (next[index] as any)[field] = value;
      return next;
    });
    clearTierTest(index);
  }, [clearTierTest]);

  const updateTierProvider = useCallback((index: number, providerId: string) => {
    const id = providerId ? Number(providerId) : undefined;
    const provider = providers.find((p) => p.id === id);
    setTiers((prev) => {
      const next = [...prev];
      next[index] = {
        ...next[index],
        provider_id: id,
        provider: providerTypeToTierProvider(provider?.provider_type),
        provider_name: provider?.name,
        model: isCopilotProvider(provider) ? "copilot" : "",
        base_url: undefined,
        api_key: undefined,
        enabled: next[index]?.enabled ?? true,
      };
      return next;
    });
    clearTierTest(index);
  }, [clearTierTest, providers]);

  const removeTier = useCallback((index: number) => {
    setTiers((prev) => prev.filter((_, i) => i !== index));
    setTierTests({});
  }, []);

  const moveTier = useCallback((index: number, dir: -1 | 1) => {
    setTiers((prev) => {
      const next = [...prev];
      const target = index + dir;
      if (target < 0 || target >= next.length) return next;
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
    setTierTests({});
  }, []);

  const testTier = useCallback(async (index: number) => {
    const tier = tiers[index];
    if (!tier) return;
    const provider = providers.find((p) => p.id === tier.provider_id);
    setTierTests((prev) => ({ ...prev, [index]: { loading: true } }));
    try {
      const result = await testTranslationTier({
        ...tier,
        provider: providerTypeToTestProvider(provider?.provider_type, tier.provider),
        base_url: provider?.base_url ?? tier.base_url,
        api_key: provider?.api_key ?? tier.api_key,
        model: isCopilotProvider(provider) ? "copilot" : tier.model,
      });
      setTierTests((prev) => ({
        ...prev,
        [index]: {
          loading: false,
          success: result.success,
          message: result.message || (result.success ? "Test OK" : "Test failed"),
          output: result.output,
          test_kind: result.test_kind,
        },
      }));
    } catch (e) {
      setTierTests((prev) => ({
        ...prev,
        [index]: { loading: false, success: false, message: e instanceof Error ? e.message : "Test failed" },
      }));
    }
  }, [providers, tiers]);

  const saveTiers = useCallback(async () => {
    setSaving(true);
    setError(null);
    setSuccess(null);
    try {
      const payload = buildTierSettingsPayload(settings, tiers);
      await saveSettings(payload, "Update translation tiers");
      tierConfigsHashRef.current = tierConfigsHash(tiers);
      setTierTests({});
      setTierDirty(false);
      tierDirtyRef.current = false;
      setSuccess("Tiers saved successfully");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save tiers");
    } finally {
      setSaving(false);
    }
  }, [tiers, settings]);

  /* ── Stats ── */
  const runningCount = workers.filter((w) => w.status === "running").length;
  const stoppedCount = workers.filter((w) => w.status !== "running").length;
  const totalInstances = workers.reduce((sum, w) => sum + (w.running || 0), 0);
  const totalQueue = workers.reduce((sum, w) => sum + (w.queue_size || 0), 0);
  const pendingTierTests = Object.keys(tierTests).length;
  const enabledTierCount = tiers.filter((tier) => tier.enabled).length;
  const tierSummary = tiers
    .map((tier, index) => {
      const provider = providers.find((p) => p.id === tier.provider_id);
      const model = isCopilotProvider(provider) ? "copilot" : tier.model || "no model";
      return `${index + 1}. ${providerLabel(provider, tier)} · ${model}${tier.enabled ? "" : " (off)"}`;
    })
    .join(" → ");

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
      <PageHeader
        title="Settings"
        description="Cấu hình worker, provider, render profile và thông số runtime."
        actions={<>

          {wsStatus === "reconnecting" && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-[10px] font-medium text-amber-700 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
              <RefreshCcw weight="bold" className="h-3 w-3 animate-spin" />
              Reconnecting...
            </span>
          )}
          {wsStatus === "disconnected" && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-rose-200 bg-rose-50 px-2.5 py-1 text-[10px] font-medium text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300">
              <XCircle weight="bold" className="h-3 w-3" />
              Disconnected
            </span>
          )}
          {wsStatus === "connected" && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-[10px] font-medium text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300">
              <Activity weight="fill" className="h-3 w-3" />
              Live
            </span>
          )}
        </>}
      />

      {/* Reconnection banner */}
      <AnimatePresence>
        {wsStatus === "reconnecting" && (
          <motion.div initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
            exit={{ opacity: 0, height: 0 }}
            className="flex items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-700 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-300">
            <RefreshCcw weight="bold" className="h-4 w-4 animate-spin shrink-0" />
            WebSocket disconnected. Auto-reconnecting with exponential backoff...
          </motion.div>
        )}
      </AnimatePresence>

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
                    <div className="flex flex-wrap gap-1.5 items-center">
                      <Button size="sm" variant="primary" onClick={() => handleSingleWorker(w.name, "start")} disabled={isRunning}>
                        Start
                      </Button>
                      <Button size="sm" variant="secondary" onClick={() => handleSingleWorker(w.name, "restart")}>
                        Restart
                      </Button>
                      <Button size="sm" variant="danger" onClick={() => handleSingleWorker(w.name, "stop")} disabled={!isRunning}>
                        Stop
                      </Button>
                      <div className="ml-auto flex items-center gap-1">
                        <span className="text-[10px] text-content-subtle">Scale:</span>
                        <input
                          type="number"
                          min={0}
                          max={20}
                          defaultValue={w.expected ?? 1}
                          onBlur={async (e) => {
                            const val = Number(e.target.value);
                            try {
                              await scaleWorker(w.name, val);
                              setWorkers((await getWorkers()) as WorkerInfo[]);
                            } catch (err) {
                              setError(err instanceof Error ? err.message : `Failed to scale ${w.name}`);
                            }
                          }}
                          className="w-12 rounded border border-border bg-surface px-1.5 py-0.5 text-xs text-content text-center"
                        />
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* ── Tiers tab ── */}
      {activeTab === "tiers" && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-content">Translation Tiers</h2>
              {tierDirty && (
                <span className="rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-amber-700 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
                  Unsaved
                </span>
              )}
              {pendingTierTests > 0 && (
                <span className="rounded border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-blue-700 dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300">
                  Tests: {pendingTierTests}
                </span>
              )}
            </div>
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

          {tiers.length > 0 && (
            <div className="rounded-card border border-border bg-surface-muted px-4 py-3 text-xs text-content-muted">
              <div className="font-medium text-content">{enabledTierCount}/{tiers.length} tiers enabled</div>
              <div className="mt-1 break-words">{tierSummary}</div>
              {tierDirty && (
                <div className="mt-1 text-amber-600 dark:text-amber-300">Unsaved draft — will not be overwritten by auto-sync.</div>
              )}
            </div>
          )}

          {tiers.length === 0 ? (
            <p className="text-sm text-content-muted">No translation tiers configured. Add one to get started.</p>
          ) : (
            <div className="space-y-3">
              {tiers.map((tier, i) => {
                const selectedProvider = providers.find((p) => p.id === tier.provider_id);
                const models = selectedProvider?.cached_models || [];
                const testState = tierTests[i];
                return (
                  <div
                    key={i}
                    className="space-y-3 rounded-card border border-border bg-surface p-4"
                  >
                    <div className="flex flex-wrap items-end gap-3">
                      {/* Provider */}
                      <div className="min-w-[160px] flex-1">
                        <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">Provider</label>
                        <select
                          value={tier.provider_id ?? ""}
                          onChange={(e) => updateTierProvider(i, e.target.value)}
                          className="w-full rounded-lg border border-border bg-surface px-3 py-1.5 text-xs text-content focus:border-primary focus:outline-none"
                        >
                          <option value="">Select provider</option>
                          {providers.map((p) => (
                            <option key={p.id} value={p.id}>{p.name || p.provider_type}</option>
                          ))}
                        </select>
                      </div>

                      {/* Model */}
                      <div className="min-w-[150px] flex-1">
                        <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">Model</label>
                        {isCopilotProvider(selectedProvider) ? (
                          <div className="rounded-lg border border-border bg-surface-muted px-3 py-1.5 text-xs text-content-muted">
                            Auto model: copilot
                          </div>
                        ) : models.length > 0 ? (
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
                        ) : (
                          <input
                            type="text"
                            value={tier.model ?? ""}
                            onChange={(e) => updateTier(i, "model", e.target.value)}
                            placeholder="model name"
                            className="w-full rounded-lg border border-border bg-surface px-3 py-1.5 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
                          />
                        )}
                      </div>

                      <div className="min-w-[90px]">
                        <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">Batch</label>
                        <input
                          type="number"
                          min={1}
                          value={tier.batch_size ?? 100}
                          onChange={(e) => updateTier(i, "batch_size", Number(e.target.value) || 100)}
                          className="w-full rounded-lg border border-border bg-surface px-3 py-1.5 text-xs text-content focus:border-primary focus:outline-none"
                        />
                      </div>

                      {/* Enabled toggle */}
                      <div className="flex items-center gap-2 pb-1.5">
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
                        <Button size="sm" variant="secondary" onClick={() => testTier(i)} disabled={testState?.loading}>
                          {testState?.loading ? "Testing..." : "Test"}
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => moveTier(i, -1)} disabled={i === 0} aria-label="Move tier up">
                          <RefreshCcw weight="bold" className="h-3 w-3" />
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => moveTier(i, 1)} disabled={i === tiers.length - 1} aria-label="Move tier down">
                          <RefreshCcw weight="bold" className="h-3 w-3 scale-y-[-1]" />
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => removeTier(i)} className="text-rose-500" aria-label="Remove tier">
                          <Trash2 weight="bold" className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </div>

                    {testState && !testState.loading && (
                      <div className={`rounded-lg border px-3 py-2 text-xs ${
                        testState.success
                          ? "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300"
                          : "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300"
                      }`}>
                        <div className="font-medium">{testState.message}</div>
                        {testState.test_kind && <div className="mt-1 opacity-80">{testState.test_kind}</div>}
                        {testState.output && <pre className="mt-2 max-h-28 overflow-auto whitespace-pre-wrap text-[11px]">{testState.output}</pre>}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* ── TTS tab ── */}
      {activeTab === "tts" && <TTSSection />}



      {/* ── AI Providers tab ── */}
      {activeTab === "providers" && <AIProvidersSection onProvidersChanged={fetchData} />}

      {/* ── Defaults tab ── */}
      {activeTab === "defaults" && <DefaultConfigSection />}

      {/* ── Render tab ── */}
      {activeTab === "render" && <RenderStudioSection />}


    </div>
  );
}

export { SettingsPage };
