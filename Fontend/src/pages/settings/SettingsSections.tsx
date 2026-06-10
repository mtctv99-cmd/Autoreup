import React, { useCallback, useEffect, useState } from 'react';
import { LoaderCircle, RefreshCcw, RotateCcw } from '../../components/icons';
import { apiRequest, getApiKey } from '../../lib/api';
import ConfirmDialog from '../../components/ConfirmDialog';
import { SkeletonTable } from '../../components/ui';
import { BrowserIdentityEditorPage } from '../BrowserIdentitiesPage';
import { BrowserIdentityListPage } from '../browser-identities/BrowserIdentityListPage';
import { RenderStudioListPage, RenderStudioEditorPage } from '../RenderStudioPage';

export const RenderStudioSection: React.FC = () => {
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

export const BrowserIdentitiesSection: React.FC<{ initialProfileId?: string | null }> = ({ initialProfileId }) => {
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

export const SettingsHistorySection: React.FC = () => {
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
          <h3 className="text-sm font-semibold text-content">Settings History</h3>
          <p className="mt-1 text-sm text-content-subtle">
            View previous settings versions and roll back to any point in time.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void fetchHistory()}
          className="flex items-center gap-2 rounded-lg border border-border bg-surface px-4 py-2 text-sm font-medium text-content shadow-sm transition-all hover:bg-surface-muted"
        >
          <RefreshCcw size={16} />
          Refresh
        </button>
      </div>

      {message ? (
        <div className="mb-4 rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
          {message}
        </div>
      ) : null}

      {error ? (
        <div className="mb-4 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {error}
        </div>
      ) : null}

      {loading ? (
        <SkeletonTable rows={5} cols={4} />
      ) : entries.length === 0 ? (
        <div className="rounded-xl border border-dashed border-border-strong bg-surface-muted px-4 py-5 text-center text-sm text-content-subtle">
          No settings history available.
        </div>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-border">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-border bg-surface-muted text-xs font-semibold uppercase tracking-wider text-content-subtle">
                <th className="px-4 py-3">Version</th>
                <th className="px-4 py-3">Timestamp</th>
                <th className="px-4 py-3">Actor</th>
                <th className="px-4 py-3">Reason</th>
                <th className="px-4 py-3">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {entries.map((entry) => (
                <tr key={entry.version_id} className="hover:bg-surface-muted/50">
                  <td className="px-4 py-3 font-mono text-xs text-content">
                    {entry.version_id}
                  </td>
                  <td className="px-4 py-3 text-content">
                    {new Date(entry.activated_at * 1000).toLocaleString()}
                  </td>
                  <td className="px-4 py-3 text-content">{entry.actor}</td>
                  <td className="px-4 py-3 text-content">{entry.reason}</td>
                  <td className="px-4 py-3">
                    <button
                      type="button"
                      onClick={() => setConfirmRollbackId(entry.version_id)}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-orange-500/30 bg-orange-500/10 px-3 py-1.5 text-xs font-semibold text-orange-700 dark:text-orange-300 transition-colors hover:bg-orange-100"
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
  { value: 'remote_tts', label: 'Remote TTS Server' },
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

export const TTSSection: React.FC = () => {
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
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">{error}</div>
      ) : null}
      {message ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">{message}</div>
      ) : null}

      <div className="card">
        <h3 className="mb-2 text-sm font-semibold text-content">Voice Clones</h3>
        <p className="mb-4 text-sm text-content-subtle">Existing voice clones. Add new ones below.</p>

        {loading ? (
          <div className="flex items-center justify-center py-8 text-sm text-content-subtle">
            <LoaderCircle size={18} className="mr-2 animate-spin" /> Loading voices...
          </div>
        ) : voices.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border-strong bg-surface-muted px-4 py-5 text-center text-sm text-content-subtle">
            No voices yet. Create your first voice clone below.
          </div>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-border">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-border bg-surface-muted text-xs font-semibold uppercase tracking-wider text-content-subtle">
                  <th className="px-4 py-3">Voice ID</th>
                  <th className="px-4 py-3">Name</th>
                  <th className="px-4 py-3">Language</th>
                  <th className="px-4 py-3">Provider</th>
                  <th className="px-4 py-3">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {voices.map((voice) => {
                  const voiceId = voice.voice_id || String(voice.id ?? '');
                  return (
                    <tr key={voiceId} className="hover:bg-surface-muted/50">
                      <td className="px-4 py-3 font-mono text-xs text-content">{voiceId}</td>
                      <td className="px-4 py-3 text-content">{voice.name || voiceId}</td>
                      <td className="px-4 py-3 text-content">{voice.lang || voice.language || '—'}</td>
                      <td className="px-4 py-3 text-content">{voice.provider || '—'}</td>
                      <td className="px-4 py-3">
                        <button
                          type="button"
                          onClick={() => handleDelete(voice)}
                          className="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-1.5 text-xs font-semibold text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/15"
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
        <h3 className="mb-2 text-sm font-semibold text-content">Create New Voice Clone</h3>
        <p className="mb-4 text-sm text-content-subtle">
          Upload a reference audio clip (3-10s, WAV/MP3) with the transcript text to create a new voice clone.
        </p>

        <form onSubmit={handleCreate} className="space-y-4 max-w-lg">
          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-content">Voice Name</label>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. Giọng Nam, Ngọc Huyền 2, ..."
              className="w-full rounded-lg border border-border px-3 py-2 text-sm"
              required
            />
          </div>

          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-content">Engine</label>
            <select
              value={engine}
              onChange={(e) => setEngine(e.target.value)}
              className="w-full rounded-lg border border-border px-3 py-2 text-sm"
            >
              {VOICE_CLONE_ENGINE_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </div>

          {engine === 'omnivoice' ? (
            <div>
              <label className="mb-1.5 block text-[13px] font-medium text-content">Language</label>
              <select
                value={createLanguage}
                onChange={(e) => setCreateLanguage(e.target.value)}
                className="w-full rounded-lg border border-border px-3 py-2 text-sm"
              >
                {OMNI_LANGUAGE_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>{option.label}</option>
                ))}
              </select>
              <p className="mt-1 text-xs text-content-subtle">OmniVoice supports 600+ languages. Auto-detect works well for most cases.</p>
            </div>
          ) : null}


          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-content">Reference Audio</label>
            <input
              type="file"
              accept="audio/*"
              onChange={(e) => setAudioFile(e.target.files?.[0] || null)}
              className="w-full rounded-lg border border-border px-3 py-2 text-sm file:mr-3 file:rounded file:border-0 file:bg-surface-muted file:px-3 file:py-1 file:text-xs file:font-semibold file:text-content"
            />
            <p className="mt-1 text-xs text-content-subtle">WAV or MP3, 3-10 seconds recommended. Will be converted to 24kHz mono WAV.</p>
          </div>

          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-content">Transcript Text</label>
            <textarea
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="Optional: transcript of the reference audio. If empty, only the audio will be saved."
              rows={3}
              className="w-full rounded-lg border border-border px-3 py-2 text-sm"
            />
          </div>

          <button
            type="submit"
            disabled={saving || !name.trim() || !audioFile}
            className="inline-flex items-center gap-2 rounded-lg bg-primary px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-primary disabled:opacity-50"
          >
            {saving ? <LoaderCircle size={16} className="animate-spin" /> : null}
            {saving ? 'Creating...' : 'Create Voice Clone'}
          </button>
        </form>
      </div>

      <div className="card">
        <h3 className="mb-2 text-sm font-semibold text-content">Test Voice</h3>
        <p className="mb-4 text-sm text-content-subtle">
          Type text and click generate to preview a voice clone before using it.
        </p>

        <div className="space-y-4 max-w-lg">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="mb-1.5 block text-[13px] font-medium text-content">Voice</label>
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
                className="w-full rounded-lg border border-border px-3 py-2 text-sm"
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
                <label className="mb-1.5 block text-[13px] font-medium text-content">Language</label>
                <select
                  value={testLanguage}
                  onChange={(e) => setTestLanguage(e.target.value)}
                  className="w-full rounded-lg border border-border px-3 py-2 text-sm"
                >
                  {OMNI_LANGUAGE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>{option.label}</option>
                  ))}
                </select>
              </div>
            ) : null}
          </div>

          <div>
            <label className="mb-1.5 block text-[13px] font-medium text-content">Text</label>
            <textarea
              value={testText}
              onChange={(e) => setTestText(e.target.value)}
              rows={3}
              className="w-full rounded-lg border border-border px-3 py-2 text-sm"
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
              className="inline-flex items-center gap-2 rounded-lg bg-primary px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-primary disabled:opacity-50"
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

