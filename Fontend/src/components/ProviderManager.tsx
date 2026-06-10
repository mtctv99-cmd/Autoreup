import { useState, useCallback } from 'react';
import { Plus, RefreshCw, Trash2, Wifi, WifiOff, ChevronDown, ChevronUp, Server } from './icons';
import { apiRequest } from '../lib/api';
import type { AIProviderConfig } from '../lib/renderStudio';

const PROVIDER_PRESETS = [
  { value: 'openai', label: 'OpenAI', provider_type: 'openai_compatible', url: 'https://api.openai.com/v1', needsKey: true },
  { value: 'anthropic', label: 'Anthropic', provider_type: 'openai_compatible', url: 'https://api.anthropic.com/v1', needsKey: true },
  { value: 'groq', label: 'Groq', provider_type: 'openai_compatible', url: 'https://api.groq.com/openai/v1', needsKey: true },
  { value: 'deepseek', label: 'DeepSeek', provider_type: 'openai_compatible', url: 'https://api.deepseek.com', needsKey: true },
  { value: 'together', label: 'Together AI', provider_type: 'openai_compatible', url: 'https://api.together.xyz/v1', needsKey: true },
  { value: 'mistral', label: 'Mistral', provider_type: 'openai_compatible', url: 'https://api.mistral.ai/v1', needsKey: true },
  { value: 'ollama', label: 'Ollama (Local)', provider_type: 'ollama', url: 'http://localhost:11434', needsKey: false },
  { value: 'copilot', label: 'Copilot Local', provider_type: 'copilot', url: 'http://localhost:8002/v1', needsKey: false },
  { value: 'remote-tts', label: 'Remote TTS (Voice)', provider_type: 'remote_tts', url: 'http://localhost:8000/v1', needsKey: false },
  { value: 'custom', label: 'Custom (tự nhập URL)', provider_type: 'openai_compatible', url: '', needsKey: false },
] as const;

const PROVIDER_TYPE_LABELS: Record<string, string> = {
  openai_compatible: 'OpenAI-Compatible',
  ollama: 'Ollama',
  copilot: 'Copilot Local',
  remote_tts: 'Remote TTS Server',
};


interface Props {
  providers: AIProviderConfig[];
  onProvidersChange: () => void;
}

export default function ProviderManager({ providers, onProvidersChange }: Props) {
  const [showAddForm, setShowAddForm] = useState(false);
  const [selectedPreset, setSelectedPreset] = useState<string>('openai');
  const [newName, setNewName] = useState('');
  const [newUrl, setNewUrl] = useState('');
  const [newKey, setNewKey] = useState('');
  const [creating, setCreating] = useState(false);
  const [connectingId, setConnectingId] = useState<number | null>(null);
  const [expandedId, setExpandedId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);

  const clearMessages = () => { setError(null); setSuccessMsg(null); };

  const currentPreset = PROVIDER_PRESETS.find((p) => p.value === selectedPreset) ?? PROVIDER_PRESETS[0];
  const isCustom = selectedPreset === 'custom';

  const handlePresetChange = useCallback((presetValue: string) => {
    const preset = PROVIDER_PRESETS.find((p) => p.value === presetValue);
    if (!preset) return;
    setSelectedPreset(presetValue);
    if (presetValue !== 'custom') {
      setNewName(preset.label);
      setNewUrl(preset.url);
    } else {
      setNewName('');
      setNewUrl('');
    }
    setNewKey('');
  }, []);

  const handleCreate = useCallback(async () => {
    clearMessages();
    const name = newName.trim() || currentPreset.label;
    if (!name) { setError('Tên provider không được để trống'); return; }
    if (isCustom && !newUrl.trim()) { setError('URL không được để trống cho Custom provider'); return; }
    setCreating(true);
    try {
      const created = await apiRequest<{ id: number }>('/api/providers/', {
        method: 'POST',
        body: {
          name,
          provider_type: currentPreset.provider_type,
          base_url: newUrl.trim(),
          api_key: newKey.trim(),
        },
      });
      setNewName(''); setNewUrl(''); setNewKey('');
      setSelectedPreset('openai');
      setShowAddForm(false);

      const createdId = created?.id;
      if (createdId) {
        setConnectingId(createdId);
        try {
          const connectRes = await apiRequest<{ models: string[]; count: number }>(`/api/providers/${createdId}/connect`, { method: 'POST' });
          const modelCount = connectRes?.count ?? 0;
          setSuccessMsg(`Provider "${name}" đã tạo & kết nối: ${modelCount} models`);
        } catch {
          setSuccessMsg(`Provider "${name}" đã tạo. Nhấn Connect để tải models.`);
        } finally {
          setConnectingId(null);
        }
      } else {
        setSuccessMsg(`Provider "${name}" đã được tạo`);
      }

      onProvidersChange();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Tạo provider thất bại');
    } finally {
      setCreating(false);
    }
  }, [newName, currentPreset, isCustom, newUrl, newKey, onProvidersChange]);

  const handleConnect = useCallback(async (id: number) => {
    clearMessages();
    setConnectingId(id);
    try {
      const res = await apiRequest<{ models: string[]; count: number }>(`/api/providers/${id}/connect`, { method: 'POST' });
      setSuccessMsg(`Connected: ${res?.count ?? 0} models`);
      onProvidersChange();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Kết nối thất bại');
    } finally {
      setConnectingId(null);
    }
  }, [onProvidersChange]);

  const handleDelete = useCallback(async (id: number, name: string) => {
    clearMessages();
    if (!window.confirm(`Xóa provider "${name}"? Các tier đang dùng provider này sẽ cần chọn provider khác.`)) return;
    try {
      await apiRequest(`/api/providers/${id}`, { method: 'DELETE' });
      setSuccessMsg(`Đã xóa "${name}"`);
      onProvidersChange();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Xóa thất bại');
    }
  }, [onProvidersChange]);

  return (
    <div className="card">
      <div className="flex items-center justify-between">
        <div>
          <h3 className="text-sm font-semibold text-content">AI Providers</h3>
          <p className="mt-1 text-xs text-content-subtle">
            Đăng ký các endpoint AI, nhấn Connect để tải danh sách model.
          </p>
        </div>
        <button
          type="button"
          onClick={() => { setShowAddForm(!showAddForm); clearMessages(); }}
          className="rounded-lg border border-border px-3 py-2 text-xs font-semibold text-content transition-colors hover:bg-surface-muted"
        >
          <Plus size={14} className="mr-1 inline-block" />
          Add Provider
        </button>
      </div>

      {error && <div className="mt-3 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-600 dark:text-rose-300">{error}</div>}
      {successMsg && <div className="mt-3 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-600 dark:text-emerald-300">{successMsg}</div>}

      {showAddForm && (
        <div className="mt-4 rounded-xl border border-sky-500/30 bg-sky-500/10 p-4">
          {/* Preset selector */}
          <div className="mb-3">
            <label className="mb-1.5 block text-xs font-medium text-content-muted">Chọn provider</label>
            <div className="flex flex-wrap gap-1.5">
              {PROVIDER_PRESETS.map((p) => (
                <button
                  key={p.value}
                  type="button"
                  onClick={() => handlePresetChange(p.value)}
                  className={`rounded-lg border px-3 py-1.5 text-xs font-medium transition-all ${
                    selectedPreset === p.value
                      ? 'border-sky-400 bg-sky-500/15 text-sky-700 dark:text-sky-200 shadow-sm'
                      : 'border-border bg-surface text-content-muted hover:border-border-strong hover:bg-surface-muted'
                  }`}
                >
                  {p.label}
                </button>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            {/* Name */}
            <div>
              <label className="mb-1 block text-xs font-medium text-content-subtle">Tên hiển thị</label>
              <input
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder={isCustom ? 'Tên provider (vd: My ProxyAPI)' : currentPreset.label}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
              />
            </div>

            <div>
              <label className="mb-1 block text-xs font-medium text-content-subtle">
                Base URL
                {!isCustom && newUrl && (
                  <span className="ml-1 text-emerald-600 dark:text-emerald-300">(auto-filled)</span>
                )}
              </label>
              <input
                value={newUrl}
                onChange={(e) => setNewUrl(e.target.value)}
                placeholder={isCustom ? 'https://your-api.com/v1' : 'URL will be auto-filled'}
                className={`w-full rounded-lg border px-3 py-2 text-sm shadow-sm ${
                  !isCustom && newUrl
                    ? 'border-emerald-500/30 bg-emerald-500/10'
                    : 'border-border bg-surface'
                }`}
              />
            </div>

            {(currentPreset.needsKey || isCustom) && (
              <div className={isCustom ? '' : 'md:col-span-2'}>
                <label className="mb-1 block text-xs font-medium text-content-subtle">
                  API Key {!currentPreset.needsKey && '(optional)'}
                </label>
                <input
                  value={newKey}
                  onChange={(e) => setNewKey(e.target.value)}
                  placeholder={currentPreset.needsKey ? 'sk-... hoặc API key của bạn' : 'API Key (optional)'}
                  type="password"
                  className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                />
              </div>
            )}
          </div>

          {/* Provider type badge */}
          <div className="mt-2 text-xs text-content-subtle">
            Type: <span className="font-medium text-content-subtle">{PROVIDER_TYPE_LABELS[currentPreset.provider_type] ?? currentPreset.provider_type}</span>
          </div>

          <div className="mt-3 flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={() => { setShowAddForm(false); setSelectedPreset('openai'); setNewName(''); setNewUrl(''); setNewKey(''); }}
              className="rounded-lg border border-border px-3 py-2 text-xs font-semibold text-content-muted hover:bg-surface-muted"
            >
              Hủy
            </button>
            <button
              type="button"
              disabled={creating || (isCustom && !newUrl.trim())}
              onClick={() => void handleCreate()}
              className="rounded-lg bg-primary px-4 py-2 text-xs font-semibold text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-60"
            >
              {creating ? 'Đang tạo...' : 'Tạo Provider'}
            </button>
          </div>
        </div>
      )}

      <div className="mt-4 space-y-2">
        {providers.map((p) => {
          const isExpanded = expandedId === p.id;
          const isConnecting = connectingId === p.id;
          const modelCount = p.cached_models?.length || 0;
          const typeLabel = PROVIDER_TYPE_LABELS[p.provider_type] ?? p.provider_type;
          const isRemoteTTS = p.provider_type === 'remote_tts';

          return (
            <div key={p.id} className="rounded-xl border border-border bg-surface-muted transition-all">
              <div
                className="flex cursor-pointer items-center gap-3 px-4 py-3"
                onClick={() => setExpandedId(isExpanded ? null : p.id)}
              >
                <Server size={16} className="flex-shrink-0 text-content-subtle" />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-content">{p.name}</span>
                    <span className="rounded-full bg-surface-muted px-2 py-0.5 text-[10px] font-medium text-content-muted">
                      {typeLabel}
                    </span>
                    {modelCount > 0 ? (
                      <span className={`flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium ${
                        isRemoteTTS
                          ? 'bg-violet-500/15 text-violet-600 dark:text-violet-300'
                          : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-300'
                      }`}>
                        <Wifi size={10} /> {modelCount} {isRemoteTTS ? 'voices' : 'models'}
                      </span>
                    ) : (
                      <span className="flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-300">
                        <WifiOff size={10} /> chưa kết nối
                      </span>
                    )}
                  </div>
                  {p.base_url && (
                    <p className="mt-0.5 truncate text-xs text-content-subtle">{p.base_url}</p>
                  )}
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    disabled={isConnecting}
                    onClick={(e) => { e.stopPropagation(); void handleConnect(p.id); }}
                    className="rounded-lg border border-sky-500/30 bg-sky-500/10 px-2.5 py-1.5 text-xs font-semibold text-sky-600 dark:text-sky-300 transition-colors hover:bg-sky-500/15 disabled:opacity-60"
                  >
                    {isConnecting ? (
                      <RefreshCw size={12} className="inline-block animate-spin" />
                    ) : (
                      <><RefreshCw size={12} className="mr-1 inline-block" />Connect</>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={(e) => { e.stopPropagation(); void handleDelete(p.id, p.name); }}
                    className="rounded-lg border border-rose-500/30 px-2.5 py-1.5 text-xs font-semibold text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/10"
                  >
                    <Trash2 size={12} />
                  </button>
                  {isExpanded ? <ChevronUp size={14} className="text-content-subtle" /> : <ChevronDown size={14} className="text-content-subtle" />}
                </div>
              </div>

              {isExpanded && modelCount > 0 && (
                <div className="border-t border-border px-4 py-3">
                  <p className="mb-2 text-xs font-medium text-content-muted">Available Models ({modelCount}):</p>
                  <div className="flex max-h-40 flex-wrap gap-1 overflow-y-auto">
                    {p.cached_models.map((m) => (
                      <span key={m} className="rounded-md bg-surface px-2 py-1 text-[11px] text-content shadow-sm">
                        {m}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>
          );
        })}

        {providers.length === 0 && !showAddForm && (
          <div className="rounded-xl border border-dashed border-border-strong bg-surface-muted px-4 py-5 text-center text-sm text-content-subtle">
            Chưa có provider nào. Thêm provider mới để bắt đầu.
          </div>
        )}
      </div>
    </div>
  );
}
