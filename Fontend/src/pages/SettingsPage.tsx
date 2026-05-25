import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation } from 'react-router-dom';
import {
  Activity,
  LoaderCircle,
  Plus,
  Power,
  RefreshCcw,
  RotateCcw,
  Save,
  Settings2,
} from 'lucide-react';
import { apiRequest, extractWorkerItems, getApiKey, normalizeWorkerItem, statusClassName, type WorkersResponse } from '../lib/api';
import { type AIProviderConfig, type TranslationTierConfig } from '../lib/renderStudio';
import ProviderManager from '../components/ProviderManager';
import ConfirmDialog from '../components/ConfirmDialog';
import { openRealtimeChannel } from '../lib/realtime';
import { BrowserIdentityListPage, BrowserIdentityEditorPage } from './BrowserIdentitiesPage';
import { RenderStudioListPage, RenderStudioEditorPage } from './RenderStudioPage';

type SettingsSection = 'workers' | 'tiers' | 'tts' | 'render_studio' | 'browser_identities' | 'history';
type TierTestStatus = 'idle' | 'testing' | 'success' | 'error';

type WorkerItem = {
  name: string;
  status?: string;
  activity_status?: string;
  running?: number;
  instances?: number;
  expected?: number;
  queue_size?: number;
  processed?: number;
  stale_instances?: number;
  active_instances?: number;
};

type BrowserProfile = {
  id: string;
  name?: string;
  platform?: string;
  type?: 'upload' | 'system';
};

type SettingsSnapshot = Record<string, unknown>;

type TierTestResult = {
  status: TierTestStatus;
  message?: string;
  output?: string;
};

function supportsDirectTierTest(_provider: string): boolean { // eslint-disable-line @typescript-eslint/no-unused-vars
  return true;
}

function ensureSharedTierConfigs(
  value: unknown,
  fallback: TranslationTierConfig[]
): TranslationTierConfig[] {
  if (!Array.isArray(value)) {
    return fallback;
  }

  const normalized = value
    .map((item) => {
      if (!item || typeof item !== 'object') {
        return null;
      }

      const tier = item as Record<string, unknown>;
      const provider = String(tier.provider || '').trim();
      if (!provider) {
        return null;
      }

      const providerId = tier.provider_id != null ? Number(tier.provider_id) : undefined;
      return {
        provider: provider.toLowerCase(),
        model: String(tier.model || ''),
        enabled: tier.enabled !== false,
        base_url: String(tier.base_url || tier.baseUrl || ''),
        api_key: String(tier.api_key || tier.apiKey || ''),
        provider_id: providerId,
        provider_name: tier.provider_name ? String(tier.provider_name) : undefined,
        batch_size: tier.batch_size != null ? Number(tier.batch_size) : 100,
      };
    })
    .filter(Boolean) as TranslationTierConfig[];

  return normalized.length > 0 ? normalized : fallback;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function resolveSharedTierConfigs(snapshot: SettingsSnapshot): TranslationTierConfig[] {
  const flatConfigs = ensureSharedTierConfigs(snapshot.shared_tier_configs, []);
  if (flatConfigs.length > 0) {
    return flatConfigs;
  }

  const workerSettings = isRecord(snapshot.workers) ? snapshot.workers : null;
  const nestedConfigs = ensureSharedTierConfigs(workerSettings?.SHARED_TIER_CONFIGS, []);
  if (nestedConfigs.length > 0) {
    return nestedConfigs;
  }

  const legacyTranslate = ensureSharedTierConfigs(snapshot.translate_tier_configs, []);
  if (legacyTranslate.length > 0) {
    return legacyTranslate;
  }

  const legacyMetadata = ensureSharedTierConfigs(snapshot.metadata_tier_configs, []);
  if (legacyMetadata.length > 0) {
    return legacyMetadata;
  }

  return [];
}

function normalizeSettingsSnapshot(raw: unknown): SettingsSnapshot {
  const snapshot = isRecord(raw) ? { ...raw } : {};
  const sharedTierConfigs = resolveSharedTierConfigs(snapshot);

  return {
    ...snapshot,
    shared_tier_configs: sharedTierConfigs,
    metadata_tier_configs: sharedTierConfigs,
    translate_tier_configs: sharedTierConfigs,
  };
}

function withSharedTierConfigs(settings: SettingsSnapshot, tierConfigs: TranslationTierConfig[]): SettingsSnapshot {
  const workers = isRecord(settings.workers) ? settings.workers : {};

  return {
    ...settings,
    workers: {
      ...workers,
      SHARED_TIER_CONFIGS: tierConfigs,
    },
    shared_tier_configs: tierConfigs,
    metadata_tier_configs: tierConfigs,
    translate_tier_configs: tierConfigs,
  };
}

const SETTINGS_POLL_MS = 8000;

export const SettingsPage: React.FC = () => {
  const location = useLocation();
  const tierDirtyRef = useRef(false);
  const tierConfigsHashRef = useRef<string>('');

  const [activeSection, setActiveSection] = useState<SettingsSection>('workers');
  const [workers, setWorkers] = useState<WorkerItem[]>([]);
  const [browserProfiles, setBrowserProfiles] = useState<BrowserProfile[]>([]);
  const [settings, setSettings] = useState<SettingsSnapshot>({});
  const [providers, setProviders] = useState<AIProviderConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [tierTests, setTierTests] = useState<Record<string, TierTestResult>>({});
  const [lastSyncedAt, setLastSyncedAt] = useState<Date | null>(null);
  const [settingsAutoRefresh, setSettingsAutoRefresh] = useState(true);
  const [tierDirty, setTierDirty] = useState(false);
  const [confirmAllWorkersOpen, setConfirmAllWorkersOpen] = useState(false);
  const [pendingAllWorkersAction, setPendingAllWorkersAction] = useState<'start' | 'stop' | 'restart' | null>(null);
  const statusSocketRef = useRef<WebSocket | null>(null);

  const loadProviders = useCallback(async () => {
    try {
      const res = await apiRequest<AIProviderConfig[]>('/api/providers/');
      setProviders(Array.isArray(res) ? res : []);
    } catch {
      /* ignore – providers may not be available yet */
    }
  }, []);

  const loadSettings = useCallback(async (opts?: { silent?: boolean }) => {
    const silent = Boolean(opts?.silent);
    if (!silent) {
      setLoading(true);
      setError(null);
    }

    try {
      const [workerData, settingsData, browserProfilesData] = await Promise.all([
        apiRequest<WorkersResponse>('/api/v2/workers'),
        apiRequest<{settings: SettingsSnapshot}>('/api/v2/settings'),
        apiRequest<{ upload_profiles: BrowserProfile[] }>('/api/profiles/browser'),
      ]);

      setWorkers(extractWorkerItems(workerData).map(normalizeWorkerItem));
      setBrowserProfiles(browserProfilesData.upload_profiles || []);

      const normalized = normalizeSettingsSnapshot(settingsData.settings);
      const nextHash = JSON.stringify(normalized.shared_tier_configs);

      if (!silent) {
        tierDirtyRef.current = false;
        setTierDirty(false);
        tierConfigsHashRef.current = nextHash;
        setSettings(normalized);
        setTierTests({});
      } else if (!tierDirtyRef.current) {
        if (tierConfigsHashRef.current !== '' && tierConfigsHashRef.current !== nextHash) {
          setMessage('Đã đồng bộ cấu hình tier từ server.');
          setTierTests({});
        }
        tierConfigsHashRef.current = nextHash;
        setSettings(normalized);
      }

      await loadProviders();
    } catch (fetchError) {
      if (!silent) {
        setError(fetchError instanceof Error ? fetchError.message : 'Failed to load settings');
      }
    } finally {
      if (!silent) {
        setLoading(false);
      }
      setLastSyncedAt(new Date());
    }
  }, [loadProviders]);

  useEffect(() => {
    void loadSettings();
  }, [loadSettings]);

  useEffect(() => {
    const section = new URLSearchParams(location.search).get('section');
    if (section === 'workers' || section === 'tiers' || section === 'tts' || section === 'render_studio' || section === 'browser_identities' || section === 'history') {
      setActiveSection(section);
    }
  }, [location.search]);

  useEffect(() => {
    const handleRefresh = () => {
      void loadSettings();
    };

    window.addEventListener('workers:refresh', handleRefresh);
    return () => window.removeEventListener('workers:refresh', handleRefresh);
  }, [loadSettings]);

  /** Làm mới định kỳ khi đang ở /settings: worker + tier + provider (không ghi đè tier nếu đang sửa chưa lưu). */
  useEffect(() => {
    if (location.pathname !== '/settings' || !settingsAutoRefresh) {
      return;
    }

    let fallbackIntervalId: number | null = null;
    const startFallbackPolling = () => {
      if (fallbackIntervalId !== null) {
        return;
      }
      fallbackIntervalId = window.setInterval(() => {
        if (document.visibilityState !== 'visible' || !settingsAutoRefresh) {
          return;
        }
        void loadSettings({ silent: true });
      }, SETTINGS_POLL_MS);
    };

    if (import.meta.env.VITE_ENABLE_REALTIME === 'true') {
      try {
        const socket = openRealtimeChannel('/ws/status');
        statusSocketRef.current = socket;
        socket.onmessage = (event) => {
          try {
            const data = JSON.parse(event.data) as { workers?: WorkerItem[] };
            if (Array.isArray(data.workers)) {
              setWorkers(data.workers.map(normalizeWorkerItem));
            }
          } catch {
            void loadSettings({ silent: true });
          }
        };
        socket.onerror = () => {
          startFallbackPolling();
        };
        socket.onclose = () => {
          if (settingsAutoRefresh && location.pathname === '/settings') {
            startFallbackPolling();
          }
        };
      } catch {
        startFallbackPolling();
      }
    } else {
      startFallbackPolling();
    }

    return () => {
      if (fallbackIntervalId !== null) {
        clearInterval(fallbackIntervalId);
      }
      if (statusSocketRef.current) {
        statusSocketRef.current.close();
        statusSocketRef.current = null;
      }
    };
  }, [location.pathname, settingsAutoRefresh, loadSettings]);

  useEffect(() => {
    const onVis = () => {
      if (
        document.visibilityState === 'visible' &&
        location.pathname === '/settings' &&
        settingsAutoRefresh
      ) {
        void loadSettings({ silent: true });
      }
    };
    document.addEventListener('visibilitychange', onVis);
    return () => document.removeEventListener('visibilitychange', onVis);
  }, [location.pathname, settingsAutoRefresh, loadSettings]);

  const mutateWorker = async (workerName: string, action: 'start' | 'stop' | 'restart' | 'scale') => {
    setMessage(null);
    setError(null);

    try {
      if (action === 'scale') {
        return;
      }
      await apiRequest(`/api/v2/workers/${workerName}/${action}`, { method: 'POST' });
      setMessage(`Worker ${workerName} ${action} request sent.`);
      await loadSettings();
    } catch (mutateError) {
      setError(mutateError instanceof Error ? mutateError.message : `Failed to ${action} worker`);
    }
  };

  const scaleWorker = async (worker: WorkerItem, action: 'up' | 'down') => {
    setMessage(null);
    setError(null);

    try {
      const currentScale = Number(worker.expected ?? worker.running ?? 0);
      const desiredScale = action === 'up' ? currentScale + 1 : Math.max(0, currentScale - 1);
      await apiRequest(`/api/v2/workers/${worker.name}/scale`, {
        method: 'POST',
        body: { desired_scale: desiredScale }
      });
      setMessage(`Worker ${worker.name} scaled ${action}.`);
      await loadSettings();
    } catch (scaleError) {
      setError(scaleError instanceof Error ? scaleError.message : 'Failed to scale worker');
    }
  };

  const mutateAllWorkers = async (action: 'start' | 'stop' | 'restart') => {
    setMessage(null);
    setError(null);

    try {
      await apiRequest(`/api/v2/system/control/${action}`, { method: 'POST' });
      setMessage(
        action === 'start'
          ? 'All workers start request sent.'
          : action === 'stop'
            ? 'All workers stop request sent.'
            : 'All workers restart request sent.'
      );
      setConfirmAllWorkersOpen(false);
      setPendingAllWorkersAction(null);
      await loadSettings();
    } catch (mutateError) {
      setError(
        mutateError instanceof Error ? mutateError.message : `Failed to ${action} all workers`
      );
    }
  };

  /** Dùng functional update để tránh ghi đè khi gọi nhiều lần trong một handler (vd. đổi provider + model). */
  const updateSharedTierConfigs = (
    nextValueOrFn:
      | TranslationTierConfig[]
      | ((prev: TranslationTierConfig[]) => TranslationTierConfig[])
  ) => {
    tierDirtyRef.current = true;
    setTierDirty(true);
    setSettings((current) => {
      const prev = ensureSharedTierConfigs(current.shared_tier_configs, []);
      const nextValue =
        typeof nextValueOrFn === 'function' ? nextValueOrFn(prev) : nextValueOrFn;
      return withSharedTierConfigs(current, nextValue);
    });
  };

  const resetTierTest = (index: number) => {
    setTierTests((current) => {
      if (!current[index]) {
        return current;
      }
      const next = { ...current };
      delete next[index];
      return next;
    });
  };

  const moveSharedTier = (index: number, direction: -1 | 1) => {
    let movedTargetIndex: number | null = null;
    updateSharedTierConfigs((currentConfigs) => {
      const item = currentConfigs[index];
      if (!item) {
        return currentConfigs;
      }

      const targetIndex = index + direction;
      if (targetIndex < 0 || targetIndex >= currentConfigs.length) {
        return currentConfigs;
      }

      const nextConfigs = [...currentConfigs];
      const [movedItem] = nextConfigs.splice(index, 1);
      nextConfigs.splice(targetIndex, 0, movedItem);
      movedTargetIndex = targetIndex;
      return nextConfigs;
    });
    if (movedTargetIndex !== null) {
      resetTierTest(index);
      resetTierTest(movedTargetIndex);
    }
  };

  const addSharedTier = () => {
    const firstProvider = providers[0];
    const newTier: TranslationTierConfig = {
      provider: firstProvider ? 'proxyapi' : 'proxyapi',
      model: '',
      enabled: true,
      base_url: '',
      api_key: '',
      provider_id: firstProvider?.id,
      batch_size: 100,
    };
    updateSharedTierConfigs((currentConfigs) => [...currentConfigs, newTier]);
  };

  const updateSharedTier = (
    index: number,
    field: keyof TranslationTierConfig,
    value: string | boolean | number
  ) => {
    updateSharedTierConfigs((currentConfigs) => {
      const nextConfigs = [...currentConfigs];
      const nextTier = {
        ...nextConfigs[index],
        [field]: value,
      };
      if (field === 'provider_id') {
        nextTier.model = '';
      }
      if (nextTier.provider === 'copilot') {
        nextTier.model = 'copilot';
      }
      nextConfigs[index] = nextTier;
      return nextConfigs;
    });
    resetTierTest(index);
  };

  const removeSharedTier = (index: number) => {
    updateSharedTierConfigs((currentConfigs) => currentConfigs.filter((_, tierIndex) => tierIndex !== index));
    resetTierTest(index);
  };

  const testTier = async (tier: TranslationTierConfig, index: number) => {
    setTierTests((current) => ({
      ...current,
      [index]: { status: 'testing', message: 'Đang kiểm tra tier...' },
    }));

    try {
      const response = await apiRequest<{
        provider: string;
        model: string;
        output?: string;
        test_kind?: string;
      }>('/api/settings/test-tier', {
        method: 'POST',
        body: {
          tier,
        },
      });

      setTierTests((current) => ({
        ...current,
        [index]: {
          status: 'success',
          message: response.test_kind
            ? `Test OK (${response.test_kind}).`
            : 'Test OK.',
          output: response.output,
        },
      }));
    } catch (testError) {
      setTierTests((current) => ({
        ...current,
        [index]: {
          status: 'error',
          message: testError instanceof Error ? testError.message : 'Tier test failed',
        },
      }));
    }
  };

  const activateSettings = async (nextSettings: SettingsSnapshot, reason: string) => {
    await apiRequest('/api/v2/settings/activate', {
      method: 'POST',
      body: {
        settings: nextSettings,
        actor: 'admin_ui',
        reason,
      },
    });
  };

  const saveTierSettings = async () => {
    setSaving(true);
    setMessage(null);
    setError(null);

    try {
      const tierConfigs = ensureSharedTierConfigs(settings.shared_tier_configs, []);
      await activateSettings(
        { workers: { SHARED_TIER_CONFIGS: tierConfigs } },
        'update_shared_tier_configs'
      );
      setMessage('Shared tier settings saved successfully.');
      await loadSettings();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save tier settings');
    } finally {
      setSaving(false);
    }
  };

  const workerSummary = useMemo(() => {
    const runningWorkers = workers.filter((worker) => Number(worker.running ?? 0) > 0).length;
    const stoppedWorkers = workers.length - runningWorkers;
    const totalInstances = workers.reduce((sum, worker) => sum + (worker.instances ?? 0), 0);
    const totalQueue = workers.reduce((sum, worker) => sum + (worker.queue_size ?? 0), 0);

    return [
      {
        label: 'Workers',
        value: loading ? '...' : String(workers.length),
        tone: 'text-slate-700 bg-surface border-slate-200',
      },
      {
        label: 'Running',
        value: loading ? '...' : String(runningWorkers),
        tone: 'text-emerald-700 bg-emerald-50/70 border-emerald-200/70',
      },
      {
        label: 'Stopped',
        value: loading ? '...' : String(stoppedWorkers),
        tone: 'text-rose-700 bg-rose-50/70 border-rose-200/70',
      },
      {
        label: 'Instances',
        value: loading ? '...' : String(totalInstances),
        tone: 'text-blue-700 bg-blue-50/70 border-blue-200/70',
      },
      {
        label: 'Queue',
        value: loading ? '...' : String(totalQueue),
        tone: 'text-amber-700 bg-amber-50/70 border-amber-200/70',
      },
    ];
  }, [loading, workers]);

  const bilibiliProfiles = useMemo(
    () => browserProfiles.filter((profile) => profile.platform === 'bilibili'),
    [browserProfiles]
  );

  const updateSetting = (key: string, value: string) => {
    setSettings((current) => ({
      ...current,
      [key]: value,
    }));
  };

  const saveWorkerProfileOverrides = async () => {
    setSaving(true);
    setMessage(null);
    setError(null);

    try {
      await activateSettings(
        {
          watcher_bilibili_profile: String(settings.watcher_bilibili_profile || ''),
          metadata_bilibili_profile: String(settings.metadata_bilibili_profile || ''),
          downloader_bilibili_profile: String(settings.downloader_bilibili_profile || ''),
        },
        'update_worker_bilibili_profiles'
      );
      setMessage('Worker Bilibili profile overrides saved successfully.');
      await loadSettings();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save worker profile overrides');
    } finally {
      setSaving(false);
    }
  };

  const updateBoolSetting = (key: string, value: boolean) => {
    setSettings((current) => ({
      ...current,
      [key]: value,
    }));
  };

  const savePipelineOutputSettings = async () => {
    setSaving(true);
    setMessage(null);
    setError(null);

    try {
      await activateSettings(
        { keep_job_output_artifacts: Boolean(settings.keep_job_output_artifacts) },
        'update_pipeline_settings'
      );
      setMessage('Đã lưu cài đặt giữ output / pipeline (Redis).');
      await loadSettings();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save pipeline settings');
    } finally {
      setSaving(false);
    }
  };


  const sharedTierConfigs = ensureSharedTierConfigs(settings.shared_tier_configs, []);

  const tierChainSummary = useMemo(() => {
    if (sharedTierConfigs.length === 0) {
      return '';
    }
    return sharedTierConfigs
      .map((t, i) => {
        const name = (t.provider_name || t.provider || '?').trim();
        const model = (t.model || '—').trim();
        const off = t.enabled ? '' : ' (tắt)';
        return `${i + 1}. ${name} · ${model}${off}`;
      })
      .join(' → ');
  }, [sharedTierConfigs]);

  return (
    <div className="space-y-6">
      <ConfirmDialog
        open={confirmAllWorkersOpen}
        title={pendingAllWorkersAction === 'stop' ? 'Stop all workers' : 'Confirm worker action'}
        description={
          pendingAllWorkersAction === 'stop'
            ? 'This will stop all worker processes immediately. Use only for maintenance or incident response.'
            : pendingAllWorkersAction === 'restart'
              ? 'This will restart all worker processes and may interrupt in-flight work.'
              : 'This will start all worker processes using the current runtime intent configuration.'
        }
        confirmLabel={
          pendingAllWorkersAction === 'stop'
            ? 'Stop all'
            : pendingAllWorkersAction === 'restart'
              ? 'Restart all'
              : 'Start all'
        }
        cancelLabel="Cancel"
        tone={pendingAllWorkersAction === 'stop' ? 'danger' : 'default'}
        onConfirm={() => pendingAllWorkersAction && void mutateAllWorkers(pendingAllWorkersAction)}
        onCancel={() => {
          setConfirmAllWorkersOpen(false);
          setPendingAllWorkersAction(null);
        }}
      />
      <div className="flex flex-col gap-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
          <div>
            <h1 className="heading-1">Settings</h1>
            <p className="mt-1 text-[13px] text-slate-500">
              Chỉ giữ phần quản trị hệ thống chung: worker runtime controls và shared tier fallback.
              Metadata và translate giờ dùng chung một chain để dễ kiểm soát hơn, đặc biệt khi dùng ProxyAPI.
            </p>
          </div>
          <div className="flex flex-col items-end gap-2 self-start">
            <div className="flex flex-wrap items-center justify-end gap-3">
              <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-600">
                <input
                  type="checkbox"
                  className="rounded border-slate-300 text-primary focus:ring-primary/30"
                  checked={settingsAutoRefresh}
                  onChange={(e) => setSettingsAutoRefresh(e.target.checked)}
                />
                Tự làm mới 8s
              </label>
              <span className="text-xs text-slate-400">
                {lastSyncedAt
                  ? `Đồng bộ: ${lastSyncedAt.toLocaleTimeString('vi-VN')}`
                  : 'Chưa đồng bộ'}
              </span>
              {tierDirty ? (
                <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-800">
                  Tier chưa lưu
                </span>
              ) : null}
            </div>
            <button
              type="button"
              onClick={() => void loadSettings()}
              className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
            >
              <RefreshCcw size={16} />
              Refresh
            </button>
          </div>
        </div>

        <div className="inline-flex w-fit items-center rounded-lg border border-slate-200/50 bg-slate-100/80 p-1">
          {[
            ['workers', 'Workers'],
            ['tiers', 'Tiers'],
            ['tts', 'TTS Voices'],
            ['render_studio', 'Render Studio'],
            ['browser_identities', 'Browser Identities'],
            ['history', 'Settings History'],
          ].map(([key, label]) => (
            <button
              key={key}
              onClick={() => setActiveSection(key as SettingsSection)}
              className={`rounded-md px-4 py-1.5 text-[13px] font-medium transition-all duration-200 ${
                activeSection === key
                  ? 'bg-white text-slate-800 shadow-sm ring-1 ring-slate-200/50'
                  : 'text-slate-500 hover:text-slate-700'
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {error ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      ) : null}

      {message ? (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
          {message}
        </div>
      ) : null}

      {loading ? (
        <div className="card flex items-center justify-center py-12 text-sm text-slate-500">
          <LoaderCircle size={18} className="mr-2 animate-spin" />
          Loading settings data...
        </div>
      ) : null}

      {!loading && activeSection === 'workers' ? (
        <div className="space-y-6">
          <section className="space-y-4">
            <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
              <div className="space-y-3">
                <div>
                  <h2 className="text-sm font-black uppercase tracking-[0.2em] text-slate-500">
                    Worker Processes
                  </h2>
                  <p className="mt-1 text-sm text-slate-500">
                    Tất cả nút start, stop, restart và scale hiện đã nối thẳng vào worker API.
                  </p>
                </div>
                <div className="flex flex-wrap gap-2">
                  {workerSummary.map(({ label, value, tone }) => (
                    <div
                      key={label}
                      className={`inline-flex items-center gap-2 rounded-full border px-3 py-2 text-sm shadow-sm ${tone}`}
                    >
                      <span className="font-medium">{label}</span>
                      <span className="rounded-full bg-white/80 px-2 py-0.5 text-xs font-semibold text-slate-900">
                        {value}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => {
                    setPendingAllWorkersAction('start');
                    setConfirmAllWorkersOpen(true);
                  }}
                  className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-semibold text-emerald-700 hover:bg-emerald-100"
                >
                  Start all
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setPendingAllWorkersAction('restart');
                    setConfirmAllWorkersOpen(true);
                  }}
                  className="rounded-lg border border-orange-200 bg-orange-50 px-3 py-2 text-xs font-semibold text-orange-700 hover:bg-orange-100"
                >
                  Restart all
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setPendingAllWorkersAction('stop');
                    setConfirmAllWorkersOpen(true);
                  }}
                  className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-100"
                >
                  Stop all
                </button>
              </div>
            </div>


            <div className="card space-y-4">
              <div className="flex items-start justify-between gap-4">
                <div>
                  <h3 className="text-sm font-semibold text-slate-800">Worker Bilibili Profiles</h3>
                  <p className="mt-1 text-sm text-slate-500">
                    Gán profile Bilibili riêng cho từng worker. Để trống để dùng `BILIBILI_PROFILE_NAME`.
                    Thay đổi có hiệu lực sau khi restart worker tương ứng.
                  </p>
                </div>
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => void saveWorkerProfileOverrides()}
                  className="inline-flex items-center rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-slate-800 disabled:opacity-70"
                >
                  <Save size={14} className="mr-2" />
                  Save overrides
                </button>
              </div>

              <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
                {[
                  ['watcher_bilibili_profile', 'Watcher Profile'],
                  ['metadata_bilibili_profile', 'Metadata Profile'],
                  ['downloader_bilibili_profile', 'Downloader Profile'],
                ].map(([key, label]) => (
                  <div key={key}>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">{label}</label>
                    <select
                      value={String(settings[key] || '')}
                      onChange={(event) => updateSetting(key, event.target.value)}
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    >
                      <option value="">Use global default</option>
                      {bilibiliProfiles.map((profile) => (
                        <option key={`${key}-${profile.id}`} value={profile.name || ''}>
                          {profile.name || profile.id}
                        </option>
                      ))}
                    </select>
                  </div>
                ))}
              </div>

              {bilibiliProfiles.length === 0 ? (
                <div className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-700">
                  Chưa có profile nền tảng Bilibili để gán cho worker.
                </div>
              ) : null}
            </div>

            <div className="card space-y-4 border border-slate-200/80">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                <div>
                  <h3 className="text-sm font-semibold text-slate-800">Output &amp; segment (pipeline)</h3>
                  <p className="mt-1 text-sm text-slate-500">
                    Lưu vào Redis (<code className="rounded bg-slate-100 px-1 text-xs">system:settings</code>
                    ). Khi bật <strong>giữ nguyên</strong>, worker R2 và publisher không xóa thư mục job (segment
                    R1, <code className="text-xs">video_segments/</code>, tts, …). Có hiệu lực ngay cho thao tác dọn
                    tiếp theo; ưu tiên hơn biến môi trường <code className="text-xs">KEEP_JOB_OUTPUT_ARTIFACTS</code>{' '}
                    nếu đã lưu trên web.
                  </p>
                </div>
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => void savePipelineOutputSettings()}
                  className="inline-flex shrink-0 items-center rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-slate-800 disabled:opacity-70"
                >
                  <Save size={14} className="mr-2" />
                  Lưu pipeline
                </button>
              </div>
              <label className="flex cursor-pointer items-start gap-3 rounded-xl border border-slate-200 bg-slate-50/80 px-4 py-3">
                <input
                  type="checkbox"
                  className="mt-0.5 rounded border-slate-300 text-primary focus:ring-primary/30"
                  checked={settings.keep_job_output_artifacts === true}
                  onChange={(e) => updateBoolSetting('keep_job_output_artifacts', e.target.checked)}
                />
                <span className="text-sm text-slate-700">
                  Giữ nguyên thư mục output sau render &amp; publish (không xóa segment / file trung gian)
                </span>
              </label>
            </div>

            <div className="grid grid-cols-1 gap-5 md:grid-cols-2 xl:grid-cols-4">
              {workers.map((worker) => {
                const runningCount = Number(worker.running ?? 0);
                const displayStatus = worker.status || (runningCount > 0 ? 'running' : 'stopped');
                const statusLabel = worker.activity_status
                  ? `${displayStatus}/${worker.activity_status}`
                  : displayStatus;

                return (
                <div key={worker.name} className="card flex h-full flex-col justify-between p-5">
                  <div>
                    <div className="flex items-start justify-between">
                      <div className={`rounded-lg p-2 ${runningCount > 0 ? 'bg-primary/10 text-primary' : 'bg-slate-100 text-slate-500'}`}>
                        {runningCount > 0 ? <Activity size={18} /> : <Settings2 size={18} />}
                      </div>
                      <span className={`rounded-full border px-2 py-0.5 text-[10px] font-bold uppercase tracking-widest ${statusClassName(displayStatus)}`}>{statusLabel}</span>
                    </div>
                    <h3 className="mt-4 text-[14px] font-semibold text-slate-800">{worker.name}</h3>
                    <div className="mt-3 grid grid-cols-2 gap-2">
                      {[
                        ['Running', runningCount],
                        ['Expected', worker.expected ?? 0],
                        ['Queue', worker.queue_size ?? 0],
                        ['Processed', worker.processed ?? 0],
                      ].map(([label, value]) => (
                        <div key={String(label)} className="rounded-xl border border-slate-200/80 bg-app-muted px-3 py-2">
                          <p className="text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                            {label}
                          </p>
                          <p className="mt-1 text-sm font-semibold text-slate-800">{value}</p>
                        </div>
                      ))}
                    </div>
                  </div>
                  <div className="mt-4 grid grid-cols-2 gap-2">
                    {runningCount > 0 ? (
                      <button type="button" onClick={() => void mutateWorker(worker.name, 'stop')} className="flex items-center justify-center gap-2 rounded bg-rose-50 py-1.5 text-[12px] font-semibold text-rose-600 transition-colors hover:bg-rose-100"><Power size={14} /> Stop</button>
                    ) : (
                      <button type="button" onClick={() => void mutateWorker(worker.name, 'start')} className="flex items-center justify-center gap-2 rounded bg-slate-900 py-1.5 text-[12px] font-semibold text-white transition-colors hover:bg-slate-800"><Power size={14} /> Start</button>
                    )}
                    <button type="button" onClick={() => void mutateWorker(worker.name, 'restart')} className="flex items-center justify-center gap-2 rounded bg-slate-100 py-1.5 text-[12px] font-semibold text-slate-700 transition-colors hover:bg-slate-200"><RefreshCcw size={14} /> Restart</button>
                    <button type="button" onClick={() => void scaleWorker(worker, 'down')} className="rounded bg-rose-50 py-1.5 text-[12px] font-semibold text-rose-600 transition-colors hover:bg-rose-100">Scale -</button>
                    <button type="button" onClick={() => void scaleWorker(worker, 'up')} className="rounded bg-emerald-50 py-1.5 text-[12px] font-semibold text-emerald-600 transition-colors hover:bg-emerald-100">Scale +</button>
                  </div>
                </div>
              );})}
            </div>
          </section>
        </div>
      ) : null}

      {!loading && activeSection === 'tiers' ? (
        <div className="grid grid-cols-1 gap-6">
          {/* Section 1: Provider Management */}
          <ProviderManager providers={providers} onProvidersChange={() => void loadProviders()} />

          {/* Section 2: Translation Tiers */}
          <div className="card">
            <div className="flex items-start justify-between gap-4">
              <div>
                <h3 className="text-sm font-semibold text-slate-800">Translation Tiers</h3>
                <p className="mt-1 text-xs text-slate-500">
                  Chuỗi fallback dịch thuật: chọn provider và model. Kích thước mỗi lần gọi dịch (40 segment / batch,
                  kèm ngữ cảnh batch trước cùng video) do worker cố định — không cấu hình trên UI.
                </p>
              </div>
              <button type="button" onClick={() => addSharedTier()} className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-700 transition-colors hover:bg-slate-50">
                <Plus size={14} className="mr-1 inline-block" /> Add Tier
              </button>
            </div>

            <div className="mt-4 rounded-xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-700 shadow-sm">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-semibold uppercase tracking-wider text-slate-500">
                  Chuỗi tier đang hiển thị
                </span>
                {tierDirty ? (
                  <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-800">
                    Bản nháp chưa lưu — không bị đồng bộ tự động ghi đè
                  </span>
                ) : null}
              </div>
              <p className="mt-2 break-words font-mono text-[13px] leading-relaxed text-slate-800">
                {tierChainSummary || '—'}
              </p>
            </div>

            <div className="mt-5 space-y-3">
              {sharedTierConfigs.map((tier, index) => {
                const canDirectTest = supportsDirectTierTest(tier.provider);
                const testState = tierTests[index] || { status: 'idle' as TierTestStatus };
                const selectedProvider = providers.find((p) => p.id === tier.provider_id);
                const isCopilotTier = tier.provider === 'copilot' || selectedProvider?.provider_type === 'copilot';
                const availableModels = isCopilotTier ? [] : selectedProvider?.cached_models || [];

                return (
                  <div key={`tier-${index}`} className="rounded-xl border border-slate-200 bg-slate-50 p-4">
                    <>
                      {/* Row 1: Provider + Model + Batch + Controls */}
                        <div className="grid grid-cols-1 gap-3 lg:grid-cols-[200px_minmax(0,1fr)_auto]">
                          {/* Provider dropdown */}
                          <select
                            value={tier.provider_id ?? ''}
                            onChange={(e) => {
                              const pid = Number(e.target.value);
                              const p = providers.find((pr) => pr.id === pid);
                              if (p) {
                                updateSharedTier(index, 'provider_id', pid);
                                updateSharedTier(
                                  index,
                                  'provider',
                                  p.provider_type === 'ollama'
                                    ? 'ollama_cloud'
                                    : p.provider_type === 'copilot'
                                      ? 'copilot'
                                      : 'proxyapi'
                                );
                              }
                            }}
                            className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                          >
                            <option value="">-- Chọn provider --</option>
                            {providers.map((p) => (
                              <option key={p.id} value={p.id}>
                                {p.name} ({p.cached_models?.length || 0} models)
                              </option>
                            ))}
                          </select>

                          {/* Model dropdown/input */}
                          {isCopilotTier ? (
                            <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-sm font-medium text-emerald-700">
                              Model tự động: copilot
                            </div>
                          ) : availableModels.length > 0 ? (
                            <select
                              value={tier.model}
                              onChange={(e) => updateSharedTier(index, 'model', e.target.value)}
                              className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                            >
                              <option value="">-- Chọn model --</option>
                              {availableModels.map((m) => (
                                <option key={m} value={m}>{m}</option>
                              ))}
                            </select>
                          ) : (
                            <input
                              value={tier.model}
                              onChange={(e) => updateSharedTier(index, 'model', e.target.value)}
                              placeholder={selectedProvider ? 'Nhấn Connect ở provider để load models' : 'Chọn provider trước'}
                              className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                            />
                          )}

                          {/* Control buttons */}
                          <div className="flex items-center gap-1.5">
                            <label className="flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2 py-2 text-xs">
                              <input
                                type="checkbox"
                                checked={tier.enabled}
                                onChange={(e) => updateSharedTier(index, 'enabled', e.target.checked)}
                              />
                              On
                            </label>
                            <button type="button" onClick={() => moveSharedTier(index, -1)} className="rounded-lg border border-slate-200 px-2 py-2 text-xs text-slate-600 hover:bg-slate-100">↑</button>
                            <button type="button" onClick={() => moveSharedTier(index, 1)} className="rounded-lg border border-slate-200 px-2 py-2 text-xs text-slate-600 hover:bg-slate-100">↓</button>
                            {canDirectTest ? (
                              <button
                                type="button"
                                onClick={() => void testTier(tier, index)}
                                disabled={testState.status === 'testing'}
                                className="rounded-lg border border-blue-200 bg-blue-50 px-2 py-2 text-xs font-semibold text-blue-700 disabled:opacity-60"
                              >
                                {testState.status === 'testing' ? '...' : 'Test'}
                              </button>
                            ) : null}
                            <button type="button" onClick={() => removeSharedTier(index)} className="rounded-lg border border-rose-200 px-2 py-2 text-xs text-rose-600 hover:bg-rose-50">×</button>
                          </div>
                        </div>

                        {/* Row 2: Info badges */}
                        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs text-slate-500">
                          <span className="rounded-full bg-white px-2 py-0.5 font-medium text-slate-600 shadow-sm">Tier {index + 1}</span>
                          {selectedProvider && (
                            <span className="rounded-full bg-blue-50 px-2 py-0.5 font-medium text-blue-700">{selectedProvider.name}</span>
                          )}
                          {tier.model && (
                            <span className="rounded-full bg-slate-200 px-2 py-0.5 font-medium text-slate-700">{tier.model}</span>
                          )}
                          {!tier.enabled && <span className="rounded-full bg-rose-100 px-2 py-0.5 text-rose-700">disabled</span>}
                        </div>

                        {/* Test result */}
                        {testState.status !== 'idle' ? (
                          <div className={`mt-2 rounded-lg border px-3 py-2 text-xs ${testState.status === 'success' ? 'border-emerald-200 bg-emerald-50 text-emerald-800' : testState.status === 'error' ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-slate-200 bg-white text-slate-600'}`}>
                            <div>{testState.message}</div>
                            {testState.output ? <div className="mt-1 whitespace-pre-wrap text-slate-700">{testState.output}</div> : null}
                          </div>
                        ) : null}
                      </>
                  </div>
                );
              })}

              {sharedTierConfigs.length === 0 ? (
                <div className="rounded-xl border border-dashed border-slate-300 bg-slate-50 px-4 py-5 text-center text-sm text-slate-500">
                  Chưa có tier nào. Thêm tier mới để bắt đầu cấu hình.
                </div>
              ) : null}
            </div>

            <div className="mt-5 flex items-center justify-between rounded-xl border border-slate-200 bg-slate-50 px-4 py-3">
              <p className="text-sm text-slate-500">Enabled tiers: {sharedTierConfigs.filter((t) => t.enabled).length}</p>
              <button type="button" disabled={saving} onClick={() => void saveTierSettings()} className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-60">
                <Save size={16} /> Save Tiers
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {!loading && activeSection === 'tts' ? (
        <TTSSection />
      ) : null}

      {!loading && activeSection === 'render_studio' ? (
        <RenderStudioSection />
      ) : null}

      {!loading && activeSection === 'browser_identities' ? (
        <BrowserIdentitiesSection initialProfileId={new URLSearchParams(location.search).get('profile')} />
      ) : null}

      {!loading && activeSection === 'history' ? (
        <SettingsHistorySection />
      ) : null}
    </div>
  );
};

const RenderStudioSection: React.FC = () => {
  const [selectedProfileId, setSelectedProfileId] = useState<string | null>(null);

  if (selectedProfileId) {
    return (
      <RenderStudioEditorPage
        profileId={selectedProfileId}
        onBack={() => setSelectedProfileId(null)}
      />
    );
  }

  return (
    <RenderStudioListPage
      onSelectProfile={(id) => setSelectedProfileId(id)}
      onNewProfile={() => setSelectedProfileId('new')}
    />
  );
};

const BrowserIdentitiesSection: React.FC<{ initialProfileId?: string | null }> = ({ initialProfileId }) => {
  const [selectedProfileId, setSelectedProfileId] = useState<string | null>(initialProfileId || null);

  if (selectedProfileId) {
    return (
      <BrowserIdentityEditorPage
        profileId={selectedProfileId}
        onBack={() => setSelectedProfileId(null)}
      />
    );
  }

  return (
    <BrowserIdentityListPage
      onSelectProfile={(id) => setSelectedProfileId(id)}
    />
  );
};

type HistoryEntry = {
  version_id: string;
  activated_at: number;
  actor: string;
  reason: string;
};

const SettingsHistorySection: React.FC = () => {
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [entries, setEntries] = useState<HistoryEntry[]>([]);
  const [confirmRollbackId, setConfirmRollbackId] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fetchHistory = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const data = await apiRequest<{ items: HistoryEntry[] }>('/api/v2/settings/history?limit=20');
      setEntries(data.items || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load settings history');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchHistory();
  }, [fetchHistory]);

  const rollbackTo = async (versionId: string) => {
    setMessage(null);
    setError(null);
    try {
      await apiRequest('/api/v2/settings/rollback', {
        method: 'POST',
        body: { target_version_id: versionId },
      });
      setMessage('Rollback successful. History refreshed.');
      setConfirmRollbackId(null);
      void fetchHistory();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Rollback failed');
      setConfirmRollbackId(null);
    }
  };

  return (
    <div className="card">
      <ConfirmDialog
        open={confirmRollbackId !== null}
        title="Confirm Rollback"
        description="This will revert settings to the selected version. Are you sure?"
        confirmLabel="Rollback"
        cancelLabel="Cancel"
        tone="danger"
        onConfirm={() => confirmRollbackId && void rollbackTo(confirmRollbackId)}
        onCancel={() => setConfirmRollbackId(null)}
      />
      <div className="mb-4 flex items-start justify-between gap-4">
        <div>
          <h3 className="text-sm font-semibold text-slate-800">Settings History</h3>
          <p className="mt-1 text-sm text-slate-500">
            View previous settings versions and roll back to any point in time.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void fetchHistory()}
          className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
        >
          <RefreshCcw size={16} />
          Refresh
        </button>
      </div>

      {message ? (
        <div className="mb-4 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
          {message}
        </div>
      ) : null}

      {error ? (
        <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      ) : null}

      {loading ? (
        <div className="flex items-center justify-center py-12 text-sm text-slate-500">
          <LoaderCircle size={18} className="mr-2 animate-spin" />
          Loading history...
        </div>
      ) : entries.length === 0 ? (
        <div className="rounded-xl border border-dashed border-slate-300 bg-slate-50 px-4 py-5 text-center text-sm text-slate-500">
          No settings history available.
        </div>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-slate-200">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 bg-slate-50 text-xs font-semibold uppercase tracking-wider text-slate-500">
                <th className="px-4 py-3">Version</th>
                <th className="px-4 py-3">Timestamp</th>
                <th className="px-4 py-3">Actor</th>
                <th className="px-4 py-3">Reason</th>
                <th className="px-4 py-3">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {entries.map((entry) => (
                <tr key={entry.version_id} className="hover:bg-slate-50/50">
                  <td className="px-4 py-3 font-mono text-xs text-slate-700">
                    {entry.version_id}
                  </td>
                  <td className="px-4 py-3 text-slate-700">
                    {new Date(entry.activated_at * 1000).toLocaleString()}
                  </td>
                  <td className="px-4 py-3 text-slate-700">{entry.actor}</td>
                  <td className="px-4 py-3 text-slate-700">{entry.reason}</td>
                  <td className="px-4 py-3">
                    <button
                      type="button"
                      onClick={() => setConfirmRollbackId(entry.version_id)}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-orange-200 bg-orange-50 px-3 py-1.5 text-xs font-semibold text-orange-700 transition-colors hover:bg-orange-100"
                    >
                      <RotateCcw size={13} />
                      Rollback
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
};

type TTSVoiceItem = {
  id?: string | number;
  voice_id?: string;
  name?: string;
  lang?: string;
  language?: string;
  provider?: string;
};

const TTS_ENGINE_OPTIONS = [
  { value: 'f5', label: 'F5-TTS' },
  { value: 'omnivoice', label: 'OmniVoice Studio' },
  { value: 'tiktok', label: 'TikTok' },
  { value: 'edge', label: 'Edge' },
  { value: 'gtts', label: 'gTTS' },
];

const VOICE_CLONE_ENGINE_OPTIONS = TTS_ENGINE_OPTIONS.filter((engine) => engine.value === 'f5' || engine.value === 'omnivoice');

const OMNI_LANGUAGE_OPTIONS = [
  { value: '', label: 'Auto-detect' },
  { value: 'Vietnamese', label: 'Tiếng Việt' },
  { value: 'English', label: 'English' },
  { value: 'Chinese', label: '中文' },
  { value: 'Japanese', label: '日本語' },
  { value: 'Korean', label: '한국어' },
  { value: 'Thai', label: 'ภาษาไทย' },
  { value: 'German', label: 'Deutsch' },
  { value: 'French', label: 'Français' },
  { value: 'Spanish', label: 'Español' },
  { value: 'Portuguese', label: 'Português' },
  { value: 'Russian', label: 'Русский' },
  { value: 'Arabic', label: 'العربية' },
  { value: 'Hindi', label: 'हिन्दी' },
  { value: 'Indonesian', label: 'Bahasa Indonesia' },
  { value: 'Malay', label: 'Bahasa Melayu' },
  { value: 'Burmese', label: 'မြန်မာဘာသာ' },
  { value: 'Khmer', label: 'ភាសាខ្មែរ' },
];

const TEST_API_BASE = import.meta.env.VITE_API_BASE_URL || '';

const TTSSection: React.FC = () => {
  const [voices, setVoices] = useState<TTSVoiceItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [engine, setEngine] = useState('f5');
  const [createLanguage, setCreateLanguage] = useState('');
  const [text, setText] = useState('');
  const [audioFile, setAudioFile] = useState<File | null>(null);

  const [testVoiceId, setTestVoiceId] = useState('');
  const [testEngine, setTestEngine] = useState('');
  const [testLanguage, setTestLanguage] = useState('');
  const [testText, setTestText] = useState('Xin chào, đây là giọng nói thử nghiệm.');
  const [testAudioUrl, setTestAudioUrl] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);

  const fetchVoices = useCallback(async () => {
    try {
      setLoading(true);
      const res = await apiRequest<TTSVoiceItem[] | { voices: TTSVoiceItem[]; data?: TTSVoiceItem[] }>('/api/profiles/voices');
      const list = Array.isArray(res) ? res : (res as { voices?: TTSVoiceItem[]; data?: TTSVoiceItem[] }).voices || (res as { data?: TTSVoiceItem[] }).data || [];
      setVoices(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load voices');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchVoices();
  }, [fetchVoices]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim()) { setError('Please enter a voice name'); return; }
    if (!audioFile) { setError('Please select an audio file'); return; }

    setSaving(true);
    setError(null);
    setMessage(null);

    try {
      const fd = new FormData();
      fd.append('name', name.trim());
      fd.append('engine', engine);
      fd.append('audio', audioFile);
      if (text.trim()) fd.append('text', text.trim());
      if (engine === 'omnivoice') fd.append('language', createLanguage);

      await apiRequest('/api/v2/voices/create', {
        method: 'POST',
        body: fd,
      });

      setMessage(`Voice "${name}" created successfully`);
      setName('');
      setEngine('f5');
      setCreateLanguage('');
      setText('');
      setAudioFile(null);
      await fetchVoices();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create voice');
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (voice: TTSVoiceItem) => {
    const voiceId = voice.voice_id || String(voice.id ?? '');
    if (!window.confirm(`Delete voice "${voice.name || voiceId}"?`)) return;

    try {
      await apiRequest(`/api/v2/voices/${voiceId}`, { method: 'DELETE' });
      setMessage(`Voice "${voice.name || voiceId}" deleted`);
      await fetchVoices();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete voice');
    }
  };

  return (
    <div className="space-y-6">
      {error ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">{error}</div>
      ) : null}
      {message ? (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">{message}</div>
      ) : null}

      <div className="card">
        <h3 className="mb-2 text-sm font-semibold text-slate-800">Voice Clones</h3>
        <p className="mb-4 text-sm text-slate-500">Existing voice clones. Add new ones below.</p>

        {loading ? (
          <div className="flex items-center justify-center py-8 text-sm text-slate-500">
            <LoaderCircle size={18} className="mr-2 animate-spin" /> Loading voices...
          </div>
        ) : voices.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-300 bg-slate-50 px-4 py-5 text-center text-sm text-slate-500">
            No voices yet. Create your first voice clone below.
          </div>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-slate-200">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-xs font-semibold uppercase tracking-wider text-slate-500">
                  <th className="px-4 py-3">Voice ID</th>
                  <th className="px-4 py-3">Name</th>
                  <th className="px-4 py-3">Language</th>
                  <th className="px-4 py-3">Provider</th>
                  <th className="px-4 py-3">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {voices.map((voice) => {
                  const voiceId = voice.voice_id || String(voice.id ?? '');
                  return (
                    <tr key={voiceId} className="hover:bg-slate-50/50">
                      <td className="px-4 py-3 font-mono text-xs text-slate-700">{voiceId}</td>
                      <td className="px-4 py-3 text-slate-700">{voice.name || voiceId}</td>
                      <td className="px-4 py-3 text-slate-700">{voice.lang || voice.language || '—'}</td>
                      <td className="px-4 py-3 text-slate-700">{voice.provider || '—'}</td>
                      <td className="px-4 py-3">
                        <button
                          type="button"
                          onClick={() => handleDelete(voice)}
                          className="inline-flex items-center gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-3 py-1.5 text-xs font-semibold text-rose-700 transition-colors hover:bg-rose-100"
                        >
                          Delete
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card">
        <h3 className="mb-2 text-sm font-semibold text-slate-800">Create New Voice Clone</h3>
        <p className="mb-4 text-sm text-slate-500">
          Upload a reference audio clip (3-10s, WAV/MP3) with the transcript text to create a new voice clone.
        </p>

        <form onSubmit={handleCreate} className="space-y-4 max-w-lg">
          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Voice Name</label>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. Giọng Nam, Ngọc Huyền 2, ..."
              className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
              required
            />
          </div>

          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Engine</label>
            <select
              value={engine}
              onChange={(e) => setEngine(e.target.value)}
              className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
            >
              {VOICE_CLONE_ENGINE_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </div>

          {engine === 'omnivoice' ? (
            <div>
              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Language</label>
              <select
                value={createLanguage}
                onChange={(e) => setCreateLanguage(e.target.value)}
                className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
              >
                {OMNI_LANGUAGE_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </select>
              <p className="mt-1 text-xs text-slate-400">OmniVoice supports 600+ languages. Auto-detect works well for most cases.</p>
            </div>
          ) : null}


          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Reference Audio</label>
            <input
              type="file"
              accept="audio/*"
              onChange={(e) => setAudioFile(e.target.files?.[0] || null)}
              className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm file:mr-3 file:rounded file:border-0 file:bg-slate-100 file:px-3 file:py-1 file:text-xs file:font-semibold file:text-slate-700"
            />
            <p className="mt-1 text-xs text-slate-400">WAV or MP3, 3-10 seconds recommended. Will be converted to 24kHz mono WAV.</p>
          </div>

          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Transcript Text</label>
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="Optional: transcript of the reference audio. If empty, only the audio will be saved."
              rows={3}
              className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
            />
          </div>

          <button
            type="submit"
            disabled={saving || !name.trim() || !audioFile}
            className="inline-flex items-center gap-2 rounded-lg bg-slate-900 px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-slate-800 disabled:opacity-50"
          >
            {saving ? <LoaderCircle size={16} className="animate-spin" /> : null}
            {saving ? 'Creating...' : 'Create Voice Clone'}
          </button>
        </form>
      </div>

      <div className="card">
        <h3 className="mb-2 text-sm font-semibold text-slate-800">Test Voice</h3>
        <p className="mb-4 text-sm text-slate-500">
          Type text and click generate to preview a voice clone before using it.
        </p>

        <div className="space-y-4 max-w-lg">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Voice</label>
              <select
                value={testVoiceId}
                onChange={(e) => {
                  const vid = e.target.value;
                  setTestVoiceId(vid);
                  const voice = voices.find((v) => (v.voice_id || String(v.id ?? '')) === vid);
                  const provider = voice?.provider || 'f5';
                  setTestEngine(provider);
                  setTestLanguage(provider === 'omnivoice' ? (voice?.language || '') : '');
                }}
                className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
              >
                <option value="">Select a voice...</option>
                {voices.map((v) => {
                  const vid = v.voice_id || String(v.id ?? '');
                  return <option key={vid} value={vid}>{v.name || vid}</option>;
                })}
              </select>
            </div>

            {testEngine === 'omnivoice' ? (
              <div>
                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Language</label>
                <select
                  value={testLanguage}
                  onChange={(e) => setTestLanguage(e.target.value)}
                  className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
                >
                  {OMNI_LANGUAGE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>{option.label}</option>
                  ))}
                </select>
              </div>
            ) : null}
          </div>

          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Text</label>
            <textarea
              value={testText}
              onChange={(e) => setTestText(e.target.value)}
              rows={3}
              className="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
            />
          </div>

          <div className="flex items-center gap-3">
            <button
              type="button"
              disabled={testing || !testVoiceId || !testText.trim()}
              onClick={async () => {
                setTesting(true);
                setTestAudioUrl(null);
                try {
                  const apiKey = getApiKey();
                  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
                  if (apiKey) headers['X-API-Key'] = apiKey;

                  const res = await fetch(`${TEST_API_BASE}/api/v2/voices/test`, {
                    method: 'POST',
                    headers,
                    body: JSON.stringify({
                      voice_id: testVoiceId,
                      text: testText.trim(),
                      engine: testEngine,
                      language: testEngine === 'omnivoice' ? testLanguage : undefined,
                    }),
                  });

                  if (!res.ok) {
                    const errText = await res.text();
                    setError(errText || 'Test failed');
                    return;
                  }

                  const blob = await res.blob();
                  setTestAudioUrl(URL.createObjectURL(blob));
                } catch (err) {
                  setError(err instanceof Error ? err.message : 'Test failed');
                } finally {
                  setTesting(false);
                }
              }}
              className="inline-flex items-center gap-2 rounded-lg bg-slate-900 px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-slate-800 disabled:opacity-50"
            >
              {testing ? <LoaderCircle size={16} className="animate-spin" /> : null}
              {testing ? 'Generating...' : 'Generate & Play'}
            </button>

            {testAudioUrl ? (
              <audio key={testAudioUrl} controls className="h-9 flex-1">
                <source src={testAudioUrl} type="audio/mpeg" />
              </audio>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
};
