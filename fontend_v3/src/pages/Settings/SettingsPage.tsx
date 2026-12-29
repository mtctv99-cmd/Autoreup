import { useState, useEffect, useCallback, useRef } from "react";
import { SchedulerPanel } from "./SchedulerPanel";
import { motion, AnimatePresence } from "framer-motion";
import { Button, Badge, SkeletonPanel, StatusIndicator } from "../../components/ui";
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
  CaretUp,
  CaretDown,
} from "../../lib/icons";
import {
  getSettings,
  getWorkers,
  getWorkerInventory,
  normalizeWorkerInfo,
  startWorker,
  stopWorker,
  restartWorker,
  scaleWorker,
  mutateAllWorkers,
  saveSettings,
  testTranslationTier,
} from "../../lib/api";
import type { WorkerHealth, WorkerInfo, TranslationTierConfig, AIProviderConfig } from "../../lib/types";
import { TTSSection, DefaultConfigSection, AIProvidersSection } from "./SettingsSections";
import { openRealtimeChannel } from "../../lib/realtime";

/* ── Tab definitions ── */
const TABS = [
  { key: "workers", label: "Workers" },
  { key: "tiers", label: "Tiers" },
  { key: "providers", label: "AI Providers" },
  { key: "defaults", label: "Defaults" },
  { key: "tts", label: "TTS Voices" },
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
function WorkerAssignments({ worker }: { worker: WorkerInfo }) {
  const [page, setPage] = useState(0);
  const rows = worker.assignments ?? [];
  const size = 5;
  const last = Math.ceil(rows.length / size) - 1;
  const current = Math.min(page, last);
  const start = current * size;
  if (!rows.length) {
    if (worker.active_leases === 0) return null;
    if (worker.current_job_id || worker.stage) return (
      <p className="mb-3 break-all text-xs">Job {worker.current_job_id ?? "unknown"} / Stage {worker.stage ?? "unknown"}</p>
    );
    return worker.active_leases ? <p className="mb-3 text-xs">Assignment details unavailable</p> : null;
  }
  return (
    <section className="mb-3 text-xs" aria-label="Active assignments">
      <div className="flex items-center justify-between">
        <strong>Active tasks ({rows.length})</strong>
        {last > 0 && <div className="flex items-center gap-2">
          <button type="button" className="underline disabled:opacity-40" disabled={!current} onClick={() => setPage(current - 1)}>Previous</button>
          {current + 1} / {last + 1}
          <button type="button" className="underline disabled:opacity-40" disabled={current === last} onClick={() => setPage(current + 1)}>Next</button>
        </div>}
      </div>
      <ul className="max-h-56 overflow-auto divide-y divide-border">
        {rows.slice(start, start + size).map((row, index) => (
          <li key={index} className="break-all py-1">
            <strong>Stage {row.stage}</strong> / Task {row.task_id}
            <div>Job {row.job_id}</div>
          </li>
        ))}
      </ul>
    </section>
  );
}

function SettingsPage() {
  const [activeTab, setActiveTab] = useState<TabKey>("workers");
  const [workers, setWorkers] = useState<WorkerInfo[]>([]);
  const [health, setHealth] = useState<WorkerHealth>();
  const [inventoryReady, setInventoryReady] = useState(false);
  const inventoryRequest = useRef(0);
  const isDrainMode = useRef(false);
  const refreshInventory = useCallback(async () => {
    const request = ++inventoryRequest.current;
    try {
      const snapshot = await getWorkerInventory();
      if (request !== inventoryRequest.current) return;
      isDrainMode.current = !!snapshot.health;
      setHealth(snapshot.health);
      setWorkers(snapshot.workers);
      setInventoryReady(true);
    } catch (e) {
      if (request === inventoryRequest.current) setInventoryReady(false);
      throw e;
    }
  }, []);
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
      const [, s] = await Promise.all([
        refreshInventory(),
        getSettings(),
      ]);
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
  }, [refreshInventory]);

  useEffect(() => {
    const currentDirty = tierConfigsHash(tiers) !== tierConfigsHashRef.current;
    setTierDirty(currentDirty);
    tierDirtyRef.current = currentDirty;
  }, [tiers]);

  useEffect(() => {
    fetchData();
    const interval = setInterval(() => {
      refreshInventory()
        .catch((e) => console.warn("Worker poll failed:", e));
    }, 8000);
    const ws = openRealtimeChannel("/ws/status");
    setWsStatus("connected");
    ws.onopen = () => setWsStatus("connected");
    ws.onclose = () => setWsStatus((prev) => prev === "connected" ? "reconnecting" : "disconnected");
    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        if (!isDrainMode.current && Array.isArray(data.workers)) {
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
  }, [fetchData, refreshInventory]);

  /* ── Worker actions with confirm ── */
  const confirmThen = useCallback((msg: string, fn: () => Promise<unknown>) => {
    setConfirmMsg(msg);
    setConfirmAction(() => async () => {
      setConfirmMsg(null);
      setError(null);
      try {
        await fn();
        await refreshInventory();
      } catch (e) {
        setError(e instanceof Error ? e.message : "Action failed");
      }
    });
  }, [refreshInventory]);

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
    const provider = providers.find((p) => String(p.id) === String(id));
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
        base_url: sanitizeMasked(provider?.base_url) ?? sanitizeMasked(tier.base_url),
        api_key: sanitizeMasked(provider?.api_key) ?? sanitizeMasked(tier.api_key),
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
      await fetchData();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save tiers");
    } finally {
      setSaving(false);
    }
  }, [tiers, settings, fetchData]);

  /* ── Stats ── */
  const runningCount = workers.filter((w) => w.status === "running").length;
  const stoppedCount = workers.filter((w) => w.status !== "running").length;
  const totalInstances = workers.reduce((sum, w) => sum + (w.running || 0), 0);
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
          <div className="w-full max-w-sm rounded-2xl border border-border bg-surface p-6">
            <p className="mb-4 text-sm text-content">{confirmMsg}</p>
            <div className="flex justify-end gap-3">
              <Button variant="secondary" size="sm" onClick={() => { setConfirmMsg(null); setConfirmAction(null); }}>
                Hủy
              </Button>
              <Button variant="danger" size="sm" onClick={() => confirmAction?.()}>
                Xác nhận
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

      {/* Header Toolbar (Tabs + Status) */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-bento border border-border/80 bg-surface p-3">
        <div className="flex flex-wrap items-center gap-1.5">
          {TABS.map((tab) => (
            <button
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition-colors ${
                activeTab === tab.key
                  ? "border-primary bg-primary/15 text-primary"
                  : "border-border/80 bg-surface text-content-muted hover:border-primary/40 hover:text-content"
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-2">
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
        </div>
      </div>

      {/* ── Workers tab ── */}
      {activeTab === "workers" && (
        <div className="space-y-5">
          {!inventoryReady ? (
            <p role="status" className="text-sm text-amber-600">Chưa có trạng thái worker. Đang thử lại.</p>
          ) : health ? (
            <section className="space-y-3 rounded-card border border-border bg-surface p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-semibold">{health.draining_all ? "Toàn hệ thống đang bảo trì" : "Hệ thống đang nhận việc"}</h2>
                  <p className="text-xs text-content-muted">Bảo trì ngừng nhận tác vụ và lượt tải lên mới trên mọi máy. Việc đang chạy vẫn tiếp tục đến khi xong.</p>
                </div>
                <Button size="sm" variant={health.draining_all ? "primary" : "secondary"}
                  onClick={() => health.draining_all
                    ? confirmThen("Cho phép mọi máy nhận lại tác vụ và lượt tải lên mới?", () => mutateAllWorkers("resume"))
                    : confirmThen("Ngừng nhận tác vụ và lượt tải lên mới trên mọi máy để bảo trì?", () => mutateAllWorkers("drain"))}>
                  {health.draining_all ? "Tiếp tục trên mọi máy" : "Bảo trì toàn hệ thống"}
                </Button>
              </div>
              <SchedulerPanel />
            </section>
          ) : (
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
          )}

          {/* Worker cards */}
          {!inventoryReady ? null : workers.length === 0 ? (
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
                        <span className="text-content-subtle">{health ? "Heartbeat" : "Queue"} </span>
                        <span className="font-semibold text-content">{health ? (w.heartbeat_age_sec == null ? "N/A" : w.heartbeat_age_sec + "s ago") : w.queue_size ?? 0}</span>
                      </div>
                      <div className="rounded bg-surface-muted px-2 py-1">
                        <span className="text-content-subtle">{health ? "Leases" : "Processed"} </span>
                        <span className="font-semibold text-content">{health ? w.active_leases ?? "N/A" : w.processed ?? 0}</span>
                      </div>
                    </div>
                    <WorkerAssignments worker={w} />
                    {!health && <div className="flex flex-wrap gap-1.5 items-center">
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
                    </div>}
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
                <span className="rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold uppercase text-amber-700 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
                  Unsaved
                </span>
              )}
              {pendingTierTests > 0 && (
                <span className="rounded border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold uppercase text-blue-700 dark:border-blue-800 dark:bg-blue-950/40 dark:text-blue-300">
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
            <div className="overflow-hidden rounded-bento border border-border bg-surface">
              {/* Header row */}
              <div className="hidden grid-cols-12 items-center gap-3 border-b border-border bg-surface-muted/60 px-4 py-2 text-[10px] font-semibold uppercase text-content-muted lg:grid">
                <div className="col-span-1 text-center">#</div>
                <div className="col-span-3">Provider</div>
                <div className="col-span-4">Model</div>
                <div className="col-span-1 text-center">Batch</div>
                <div className="col-span-1 text-center">Status</div>
                <div className="col-span-2 text-right">Actions</div>
              </div>

              {/* Tier rows */}
              <div className="divide-y divide-border/60">
                {tiers.map((tier, i) => {
                  const selectedProvider = providers.find((p) => String(p.id) === String(tier.provider_id));
                  const models = selectedProvider?.cached_models || [];
                  const testState = tierTests[i];
                  return (
                    <div key={i} className="space-y-2 p-3 transition-colors hover:bg-surface-muted/20 sm:p-3.5">
                      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-12 lg:items-center lg:gap-3">
                        {/* Index / Order badge */}
                        <div className="hidden items-center justify-center lg:col-span-1 lg:flex">
                          <span className="flex h-6 w-6 items-center justify-center rounded-md bg-surface-muted text-xs font-semibold text-content-muted">
                            {i + 1}
                          </span>
                        </div>

                        {/* Provider */}
                        <div className="lg:col-span-3">
                          <span className="mb-1 block text-[10px] font-semibold text-content-subtle lg:hidden">Provider</span>
                          <select
                            value={tier.provider_id != null ? String(tier.provider_id) : ""}
                            onChange={(e) => updateTierProvider(i, e.target.value)}
                            className="h-8.5 w-full rounded-lg border border-border/80 bg-surface px-2.5 py-1 text-xs text-content focus:border-primary focus:outline-none"
                          >
                            <option value="">Select provider</option>
                            {providers.map((p) => (
                              <option key={p.id} value={p.id}>{p.name || p.provider_type}</option>
                            ))}
                          </select>
                        </div>

                        {/* Model */}
                        <div className="lg:col-span-4">
                          <span className="mb-1 block text-[10px] font-semibold text-content-subtle lg:hidden">Model</span>
                          {isCopilotProvider(selectedProvider) ? (
                            <div className="flex h-8.5 items-center rounded-lg border border-border/80 bg-surface-muted px-2.5 text-xs text-content-muted">
                              Auto model: copilot
                            </div>
                          ) : models.length > 0 ? (
                            <select
                              value={tier.model ?? ""}
                              onChange={(e) => updateTier(i, "model", e.target.value)}
                              className="h-8.5 w-full rounded-lg border border-border/80 bg-surface px-2.5 py-1 text-xs text-content focus:border-primary focus:outline-none"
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
                              className="h-8.5 w-full rounded-lg border border-border/80 bg-surface px-2.5 py-1 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
                            />
                          )}
                        </div>

                        {/* Batch */}
                        <div className="lg:col-span-1">
                          <span className="mb-1 block text-[10px] font-semibold text-content-subtle lg:hidden">Batch</span>
                          <input
                            type="number"
                            min={1}
                            value={tier.batch_size ?? 100}
                            onChange={(e) => updateTier(i, "batch_size", Number(e.target.value) || 100)}
                            className="h-8.5 w-full rounded-lg border border-border/80 bg-surface px-2 py-1 text-center text-xs text-content focus:border-primary focus:outline-none"
                          />
                        </div>

                        {/* Enabled toggle */}
                        <div className="flex h-8.5 items-center justify-start lg:col-span-1 lg:justify-center">
                          <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-content-muted select-none">
                            <input
                              type="checkbox"
                              checked={tier.enabled}
                              onChange={(e) => updateTier(i, "enabled", e.target.checked)}
                              className="h-4 w-4 rounded border-border text-primary focus:ring-primary/30"
                            />
                            <span className="lg:hidden">Enabled</span>
                          </label>
                        </div>

                        {/* Actions */}
                        <div className="flex h-8.5 items-center justify-end gap-1 lg:col-span-2">
                          <Button size="sm" variant="secondary" onClick={() => testTier(i)} disabled={testState?.loading} className="h-8 px-2 text-[11px]">
                            {testState?.loading ? "Testing..." : "Test"}
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => moveTier(i, -1)} disabled={i === 0} aria-label="Move tier up" className="h-8 w-7.5 p-0">
                            <CaretUp weight="bold" className="h-3.5 w-3.5" />
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => moveTier(i, 1)} disabled={i === tiers.length - 1} aria-label="Move tier down" className="h-8 w-7.5 p-0">
                            <CaretDown weight="bold" className="h-3.5 w-3.5" />
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => removeTier(i)} className="h-8 w-7.5 p-0 text-rose-500 hover:text-rose-600 hover:bg-rose-500/10" aria-label="Remove tier">
                            <Trash2 weight="bold" className="h-3.5 w-3.5" />
                          </Button>
                        </div>
                      </div>

                      {testState && !testState.loading && (
                        <div className={`mt-2 rounded-lg border px-3 py-2 text-xs ${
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
    </div>
  );
}

export { SettingsPage };
