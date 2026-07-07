import React, { useEffect, useMemo, useState } from 'react';
import { Button, Card, SkeletonPanel } from '../components/ui';
import {
  ArrowLeft,
  CheckCircle2,
  ExternalLink,
  Info,
  Save,
  ShieldCheck,
  Trash2,
} from '../lib/icons';
import { useNavigate, useParams } from 'react-router-dom';
import { apiRequest, getLanguages, getVoices, statusClassName, toVietnamTime } from '../lib/api';
import { BrowserIdentityListPage } from './browser-identities/BrowserIdentityListPage';
import {
  clone,
  fetchBrowserProfiles,
  updateSchedule,
  weekdayOptions,
  type BrowserProfile,
  type ScheduleSettings,
  type FacebookPageCandidate,
  type FacebookPageScanResponse,
  type FacebookReadinessResponse,
  type IdentityEditorTab,
} from './browser-identities/types';

export const BrowserIdentityEditorPage: React.FC<{
  profileId?: string;
  onBack?: () => void;
}> = ({ profileId: propProfileId, onBack }) => {
  const navigate = useNavigate();
  const { profileId: paramProfileId } = useParams<{ profileId: string }>();
  const profileId = propProfileId || paramProfileId;
  const [uploadProfiles, setUploadProfiles] = useState<BrowserProfile[]>([]);
  const [systemProfiles, setSystemProfiles] = useState<BrowserProfile[]>([]);
  const [editingProfile, setEditingProfile] = useState<BrowserProfile | null>(null);
  const [activeTab, setActiveTab] = useState<IdentityEditorTab>('general');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [facebookPageCandidates, setFacebookPageCandidates] = useState<FacebookPageCandidate[]>([]);
  const [scanningFacebookPages, setScanningFacebookPages] = useState(false);
  const [creatingFacebookPageTarget, setCreatingFacebookPageTarget] = useState<string | null>(null);
  const [languages, setLanguages] = useState<Record<string, string>>({});
  const [voices, setVoices] = useState<{voice_id: string; name: string; provider?: string}[]>([]);

  const loadProfiles = async () => {
    setLoading(true);
    setError(null);
    try {
      const browserData = await fetchBrowserProfiles();
      setUploadProfiles(browserData.upload_profiles);
      setSystemProfiles(browserData.system_profiles);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load browser identities');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadProfiles();
    getLanguages().then(setLanguages).catch((err) => console.warn("Failed to fetch languages:", err));
    getVoices().then(r => setVoices(r as any[])).catch((err) => console.warn("Failed to fetch voices:", err));
  }, [profileId]);

  const selectedProfile = useMemo(() => {
    const allProfiles = [...uploadProfiles, ...systemProfiles];
    return allProfiles.find((p) => p.id === profileId) || null;
  }, [profileId, systemProfiles, uploadProfiles]);

  const existingFacebookPageTargets = useMemo(
    () => new Set(uploadProfiles
      .filter((p) => p.platform === 'facebook' && p.facebook_role === 'page')
      .map((p) => p.page_target)
      .filter(Boolean)),
    [uploadProfiles],
  );

  useEffect(() => {
    if (!selectedProfile) {
      setEditingProfile(null);
      return;
    }
    setEditingProfile(clone(selectedProfile));
  }, [selectedProfile]);

  const saveBrowserProfile = async () => {
    if (!editingProfile?.id) return;
    setSaving(true);
    setMessage(null);
    setError(null);
    try {
      await apiRequest(`/api/profiles/browser/${editingProfile.id}`, {
        method: 'PUT',
        body: JSON.stringify({
          name: editingProfile.name,
          channel_name: editingProfile.channel_name || null,
          page_target: editingProfile.page_target || null,
          schedule: editingProfile.schedule || null,
          language: editingProfile.language || 'vi',
          voice_id: editingProfile.voice_id || null,
        }),
      });
      setMessage('Browser identity updated successfully.');
      await loadProfiles();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to update browser identity');
    } finally {
      setSaving(false);
    }
  };

  const deleteBrowserProfile = async (currentProfileId: string) => {
    try {
      await apiRequest(`/api/profiles/browser/${currentProfileId}`, { method: 'DELETE' });
      if (onBack) onBack();
      else navigate('/browser-identities');
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete browser identity');
    }
  };

  const openBrowserProfile = async (currentProfileId: string) => {
    try {
      const res = await apiRequest(
        `/api/profiles/browser/${currentProfileId}/open`,
        { method: 'POST' },
      ) as { message?: string };
      setMessage(res?.message ?? 'Browser opened. Close it when done -- cookies will auto-sync.');
    } catch (openError) {
      setError(openError instanceof Error ? openError.message : 'Failed to open browser');
    }
  };

  const checkBrowserHealth = async (currentProfileId: string) => {
    try {
      const result = await apiRequest(
        `/api/profiles/browser/${currentProfileId}/facebook-readiness`, { method: 'POST' },
      ) as {
        status: string;
        logged_in: boolean;
        page_ready: boolean;
        page_target_configured: boolean;
        message: string;
      };
      setMessage(
        `Status: ${result.status} | logged in: ${result.logged_in ? 'yes' : 'no'} | page target: ${result.page_target_configured ? 'configured' : 'missing'}`,
      );
      await loadProfiles();
    } catch (healthError) {
      setError(healthError instanceof Error ? healthError.message : 'Failed to check identity health');
    }
  };

  const checkFacebookReadiness = async (currentProfileId: string) => {
    try {
      const result = await apiRequest(
        `/api/profiles/browser/${currentProfileId}/facebook-readiness`,
        { method: 'POST' },
      ) as FacebookReadinessResponse;
      setMessage(result.message || `Facebook Page status: ${result.status}`);
      await loadProfiles();
    } catch (readinessError) {
      setError(readinessError instanceof Error ? readinessError.message : 'Failed to check Facebook Page readiness');
    }
  };

  const scanFacebookPages = async (currentProfileId: string) => {
    setScanningFacebookPages(true);
    setMessage(null);
    setError(null);
    try {
      const result = await apiRequest(
        `/api/profiles/browser/${currentProfileId}/facebook-pages/scan`,
        { method: 'POST' },
      ) as FacebookPageScanResponse;
      setFacebookPageCandidates(result.pages || []);
      setMessage(result.message || `Facebook Page scan: ${result.status}`);
    } catch (scanError) {
      setFacebookPageCandidates([]);
      setError(scanError instanceof Error ? scanError.message : 'Failed to scan Facebook Pages');
    } finally {
      setScanningFacebookPages(false);
    }
  };

  const createFacebookPageTarget = async (candidate: FacebookPageCandidate) => {
    if (!editingProfile?.id) return;
    setCreatingFacebookPageTarget(candidate.page_target);
    setMessage(null);
    setError(null);
    try {
      await apiRequest('/api/profiles/browser', {
        method: 'POST',
        body: JSON.stringify({
          platform: 'facebook',
          type: 'upload',
          name: candidate.page_name,
          channel_name: candidate.page_name,
          facebook_role: 'page',
          parent_profile_id: editingProfile.id,
          page_id: candidate.page_id,
          page_name: candidate.page_name,
          page_url: candidate.page_url,
          page_target: candidate.page_target,
        }),
      });
      setMessage(`Created Facebook Page upload target: ${candidate.page_name}`);
      await loadProfiles();
    } catch (createError) {
      setError(createError instanceof Error ? createError.message : 'Failed to create Facebook Page target');
    } finally {
      setCreatingFacebookPageTarget(null);
    }
  };

  const editorTabs: Array<{ key: IdentityEditorTab; label: string; description: string }> = [
    { key: 'general', label: 'General', description: 'Name, profile type, platform, recent activity.' },
    { key: 'schedule', label: 'Schedule', description: 'Time windows, running days, daily limit.' },
    { key: 'publishing', label: 'Publishing', description: 'Channel name and page target for upload.' },
    { key: 'health', label: 'Cookies & Health', description: 'Cookie status, fanpage, quick actions.' },
  ];

  if (loading) return <SkeletonPanel lines={6} />;

  if (!editingProfile) {
    if (profileId) {
      return (
        <div className="space-y-6">
          <button
            type="button"
            onClick={() => navigate('/browser-identities')}
            className="mb-3 inline-flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm font-medium text-content shadow-sm transition-all hover:bg-surface-muted"
          >
            <ArrowLeft size={16} />
            Back to Browser Identities
          </button>
          <Card inset className="flex flex-col items-center gap-3 py-12 text-center">
            <Info weight="bold" className="h-8 w-8 text-content-subtle" />
            <p className="text-sm text-content-muted">
              {error || 'Profile not found'}
            </p>
          </Card>
        </div>
      );
    }
    return <BrowserIdentityListPage />;
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <button
            type="button"
            onClick={() => (onBack ? onBack() : navigate('/browser-identities'))}
            className="mb-3 inline-flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm font-medium text-content shadow-sm transition-all hover:bg-surface-muted"
          >
            <ArrowLeft size={16} />
            Back to Browser Identities
          </button>
          <h1 className="heading-1">{editingProfile.name || editingProfile.id}</h1>
          <p className="mt-1 text-sm text-content-subtle">
            Configure name, schedule, publishing, and cookie health.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" size="sm" onClick={() => void openBrowserProfile(editingProfile.id)}>
            <ExternalLink size={14} className="mr-1" />
            Open
          </Button>
          <Button variant="ghost" size="sm" onClick={() => void checkBrowserHealth(editingProfile.id)}>
            <ShieldCheck size={14} className="mr-1" />
            Health
          </Button>
          {editingProfile.platform === 'facebook' ? (
            <Button variant="secondary" size="sm" onClick={() => void checkFacebookReadiness(editingProfile.id)}>
              <CheckCircle2 size={14} className="mr-1" />
              Check Page
            </Button>
          ) : null}
          <Button variant="primary" size="sm" disabled={saving} onClick={() => void saveBrowserProfile()}>
            <Save size={14} className="mr-1" />
            Save
          </Button>
          <Button variant="danger" size="sm" onClick={() => void deleteBrowserProfile(editingProfile.id)}>
            <Trash2 size={14} className="mr-1" />
            Delete
          </Button>
        </div>
      </div>

      {error ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {error}
        </div>
      ) : null}

      {message ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
          {message}
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[320px_minmax(0,1fr)]">
        <div className="card space-y-3">
          {editorTabs.map((tab) => (
            <button
              key={tab.key}
              type="button"
              onClick={() => setActiveTab(tab.key)}
              className={`w-full rounded-2xl border px-4 py-4 text-left transition-all ${
                activeTab === tab.key
                  ? 'border-primary/30 bg-primary/10 shadow-sm'
                  : 'border-border bg-surface hover:bg-surface-muted'
              }`}
            >
              <div className="text-sm font-semibold text-content">{tab.label}</div>
              <div className="mt-1 text-xs leading-5 text-content-subtle">{tab.description}</div>
            </button>
          ))}
        </div>

        <div className="grid grid-cols-1 gap-6 2xl:grid-cols-[minmax(0,1.05fr)_380px]">
          <div className="card">
            {activeTab === 'general' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-content">General</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Name</label>
                    <input
                      value={editingProfile.name || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, name: event.target.value } : current,
                        )
                      }
                      className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Channel Name</label>
                    <input
                      value={editingProfile.channel_name || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, channel_name: event.target.value } : current,
                        )
                      }
                      className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Platform</p>
                    <p className="mt-2 text-sm font-semibold text-content">{editingProfile.platform || '-'}</p>
                  </div>
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Type</p>
                    <p className="mt-2 text-sm font-semibold text-content">{editingProfile.type || '-'}</p>
                  </div>
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Last Used</p>
                    <p className="mt-2 text-sm font-semibold text-content">{toVietnamTime(editingProfile.last_used)}</p>
                  </div>
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Language</p>
                    <select
                      value={editingProfile.language || 'vi'}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, language: event.target.value } : current
                        )
                      }
                      className="mt-1 w-full rounded-lg border border-border bg-surface px-2 py-1.5 text-sm shadow-sm"
                    >
                      {Object.entries(languages).length === 0 ? (
                        <option value="vi">Vietnamese</option>
                      ) : (
                        Object.entries(languages).map(([code, name]) => (
                          <option key={code} value={code}>{name}</option>
                        ))
                      )}
                    </select>
                  </div>
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Default Voice</p>
                    <select
                      value={editingProfile.voice_id || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, voice_id: event.target.value || undefined } : current
                        )
                      }
                      className="mt-1 w-full rounded-lg border border-border bg-surface px-2 py-1.5 text-sm shadow-sm"
                    >
                      <option value="">Default (auto)</option>
                      {voices.map((v) => (
                        <option key={v.voice_id} value={v.voice_id}>
                          {v.name}{v.provider ? ` (${v.provider})` : ''}
                        </option>
                      ))}
                    </select>
                  </div>
                  {editingProfile.platform === 'tiktok' ? (
                    <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                      <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">TTS Profile</p>
                      <p className="mt-2 text-sm font-semibold text-content">
                        {editingProfile.tts_profile_id ? `TTS #${editingProfile.tts_profile_id}` : 'not linked'}
                      </p>
                    </div>
                  ) : null}
                </div>
              </div>
            ) : null}

            {activeTab === 'schedule' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-content">Schedule</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Mode</label>
                    <select
                      value={editingProfile.schedule?.mode || 'daily'}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current
                            ? { ...current, schedule: updateSchedule(current.schedule, { mode: event.target.value as ScheduleSettings['mode'] }) }
                            : current,
                        )
                      }
                      className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                    >
                      <option value="daily">Daily</option>
                      <option value="weekly">Weekly</option>
                    </select>
                  </div>
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Max / day</label>
                    <input
                      type="number" min={1} max={10}
                      value={editingProfile.schedule?.max_per_day || 2}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current
                            ? { ...current, schedule: updateSchedule(current.schedule, { max_per_day: Number(event.target.value) || 1 }) }
                            : current,
                        )
                      }
                      className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                </div>

                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Times</label>
                  <div className="space-y-2">
                    {(editingProfile.schedule?.times || []).map((t, idx) => (
                      <div key={idx} className="flex items-center gap-2">
                        <input
                          type="time"
                          value={t}
                          onChange={(event) => {
                            const val = event.target.value;
                            if (!val) return;
                            setEditingProfile((current) => {
                              if (!current) return current;
                              const times = [...(current.schedule?.times || [])];
                              times[idx] = val;
                              return { ...current, schedule: updateSchedule(current.schedule, { times }) };
                            });
                          }}
                          className="rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                        />
                        <button
                          type="button"
                          onClick={() =>
                            setEditingProfile((current) => {
                              if (!current) return current;
                              const times = (current.schedule?.times || []).filter((_, i) => i !== idx);
                              return { ...current, schedule: updateSchedule(current.schedule, { times }) };
                            })
                          }
                          className="rounded-lg border border-border px-2 py-1.5 text-xs text-content-subtle hover:bg-surface-muted"
                        >
                          Remove
                        </button>
                      </div>
                    ))}
                    <button
                      type="button"
                      onClick={() =>
                        setEditingProfile((current) => {
                          if (!current) return current;
                          const times = [...(current.schedule?.times || []), '12:00'];
                          return { ...current, schedule: updateSchedule(current.schedule, { times }) };
                        })
                      }
                      className="rounded-lg border border-dashed border-border-strong px-3 py-1.5 text-xs font-medium text-content-muted hover:bg-surface-muted"
                    >
                      + Add time slot
                    </button>
                  </div>
                </div>

                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Days</label>
                  <div className="flex flex-wrap gap-2">
                    {weekdayOptions.map((day) => {
                      const selected = editingProfile.schedule?.days?.includes(day);
                      return (
                        <button
                          key={day}
                          type="button"
                          onClick={() =>
                            setEditingProfile((current) => {
                              if (!current) return current;
                              const days = current.schedule?.days || [];
                              const nextDays = selected ? days.filter((d) => d !== day) : [...days, day];
                              return { ...current, schedule: updateSchedule(current.schedule, { days: nextDays }) };
                            })
                          }
                          className={`rounded-lg border px-3 py-1.5 text-xs font-semibold ${
                            selected
                              ? 'border-primary bg-primary/10 text-primary'
                              : 'border-border bg-surface text-content-muted'
                          }`}
                        >
                          {day}
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'publishing' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-content">Publishing</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Channel Name</label>
                    <input
                      value={editingProfile.channel_name || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, channel_name: event.target.value } : current,
                        )
                      }
                      className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Page Target</label>
                    <input
                      value={editingProfile.page_target || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, page_target: event.target.value } : current,
                        )
                      }
                      className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'health' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-content">Cookies & Health</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Health</p>
                    <p className="mt-2 text-sm font-semibold text-content">{editingProfile.health || 'unknown'}</p>
                  </div>
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Cookies</p>
                    <p className="mt-2 text-sm font-semibold text-content">
                      {editingProfile.cookies_valid ? 'valid' : editingProfile.has_cookies ? 'present' : 'missing'}
                    </p>
                  </div>
                  <div className="rounded-2xl border border-border bg-surface-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">Fanpage</p>
                    <p className="mt-2 text-sm font-semibold text-content">
                      {editingProfile.fanpage_ready ? 'ready' : 'not ready'}
                    </p>
                  </div>
                </div>
                <div className="rounded-2xl border border-border bg-surface p-4">
                  <div className="flex flex-wrap gap-3">
                    <button
                      type="button"
                      onClick={() => void openBrowserProfile(editingProfile.id)}
                      className="rounded-lg border border-border px-4 py-2 text-sm font-medium text-content transition-colors hover:bg-surface-muted"
                    >
                      Open Browser
                    </button>
                    <button
                      type="button"
                      onClick={() => void checkBrowserHealth(editingProfile.id)}
                      className="rounded-lg border border-border px-4 py-2 text-sm font-medium text-content transition-colors hover:bg-surface-muted"
                    >
                      Run Health Check
                    </button>
                    {editingProfile.platform === 'facebook' ? (
                      <button
                        type="button"
                        onClick={() => void checkFacebookReadiness(editingProfile.id)}
                        className="rounded-lg border border-border px-4 py-2 text-sm font-medium text-content transition-colors hover:bg-surface-muted"
                      >
                        Check Facebook Page
                      </button>
                    ) : null}
                  </div>
                </div>
                {editingProfile.platform === 'facebook' && editingProfile.facebook_role === 'login' ? (
                  <div className="rounded-2xl border border-border bg-surface p-4">
                    <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                      <div>
                        <h3 className="text-sm font-semibold text-content">Facebook Pages</h3>
                        <p className="mt-1 text-xs leading-5 text-content-subtle">
                          Scan Pages from the open browser account, then create per-Page upload targets.
                        </p>
                      </div>
                      <button
                        type="button"
                        disabled={scanningFacebookPages}
                        onClick={() => void scanFacebookPages(editingProfile.id)}
                        className="rounded-lg border border-border px-4 py-2 text-sm font-medium text-content transition-colors hover:bg-surface-muted disabled:opacity-70"
                      >
                        {scanningFacebookPages ? 'Scanning...' : 'Scan Pages'}
                      </button>
                    </div>
                    {facebookPageCandidates.length > 0 ? (
                      <div className="mt-4 space-y-2">
                        {facebookPageCandidates.map((candidate) => {
                          const exists = existingFacebookPageTargets.has(candidate.page_target);
                          return (
                            <div key={candidate.page_target} className="flex flex-col gap-3 rounded-xl border border-border bg-surface-muted px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
                              <div>
                                <p className="text-sm font-semibold text-content">{candidate.page_name}</p>
                                <p className="mt-1 text-xs text-content-subtle">{candidate.page_url}</p>
                              </div>
                              <button
                                type="button"
                                disabled={exists || creatingFacebookPageTarget === candidate.page_target}
                                onClick={() => void createFacebookPageTarget(candidate)}
                                className="rounded-lg bg-primary px-3 py-2 text-xs font-semibold text-white transition-colors hover:bg-primary disabled:opacity-60"
                              >
                                {exists ? 'Already added' : creatingFacebookPageTarget === candidate.page_target ? 'Creating...' : 'Create upload target'}
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      <p className="mt-4 rounded-xl border border-dashed border-border px-4 py-3 text-xs text-content-subtle">
                        No Page candidates. Open browser, go to Facebook Pages / switch profile area, then click Scan Pages.
                      </p>
                    )}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>

          <aside className="card bg-surface-elevated">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-sm font-semibold text-content">Review</h2>
                <p className="mt-1 text-xs text-content-subtle">Quick profile status check before saving.</p>
              </div>
              <span
                className={`rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${statusClassName(
                  editingProfile.health ?? '',
                )}`}
              >
                {editingProfile.health || 'unknown'}
              </span>
            </div>

            <div className="mt-5 overflow-hidden rounded-[28px] border border-border bg-[radial-gradient(circle_at_top,_rgba(59,130,246,0.16),_transparent_42%),linear-gradient(180deg,_rgba(255,255,255,0.98),_rgba(241,245,249,0.98))] p-4">
              <div className="rounded-[24px] border border-border bg-primary p-4 text-white">
                <div className="flex items-center justify-between text-[11px] uppercase tracking-[0.2em] text-content-subtle">
                  <span>{editingProfile.platform || 'platform'}</span>
                  <span>{editingProfile.type || 'profile'}</span>
                </div>
                <div className="mt-4 aspect-video rounded-[20px] border border-white/10 bg-[radial-gradient(circle_at_top,_rgba(244,63,94,0.18),_transparent_38%),linear-gradient(135deg,_#0f172a,_#020617)] p-5">
                  <div className="flex h-full flex-col justify-between">
                    <div className="rounded-full border border-white/10 bg-surface/10 px-3 py-1 text-[11px] font-semibold uppercase tracking-[0.18em] text-white/80">
                      {(editingProfile.name || editingProfile.id).slice(0, 32)}
                    </div>
                    <div className="space-y-2">
                      <div className="rounded-2xl border border-white/10 bg-surface/10 px-4 py-3">
                        <p className="text-[11px] uppercase tracking-[0.18em] text-white/60">Publishing</p>
                        <p className="mt-2 text-sm font-semibold text-white">
                          {editingProfile.channel_name || 'No channel name'}
                        </p>
                        <p className="mt-1 text-xs text-white/70">
                          {editingProfile.page_target || 'No page target'}
                        </p>
                      </div>
                      <div className="grid grid-cols-2 gap-2">
                        <div className="rounded-2xl border border-white/10 bg-surface/10 px-3 py-3">
                          <p className="text-[10px] uppercase tracking-[0.18em] text-white/60">Cookies</p>
                          <p className="mt-2 text-sm font-semibold text-white">
                            {editingProfile.cookies_valid ? 'Valid' : editingProfile.has_cookies ? 'Present' : 'Missing'}
                          </p>
                        </div>
                        <div className="rounded-2xl border border-white/10 bg-surface/10 px-3 py-3">
                          <p className="text-[10px] uppercase tracking-[0.18em] text-white/60">Schedule</p>
                          <p className="mt-2 text-sm font-semibold text-white">
                            {editingProfile.schedule?.times?.length || 0} slots
                          </p>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <div className="mt-5 space-y-3">
              {[
                ['Platform', editingProfile.platform || '-'],
                ['Type', editingProfile.type || '-'],
                ['Last used', toVietnamTime(editingProfile.last_used)],
                ['Page target', editingProfile.page_target || 'not set'],
              ].map(([label, value]) => (
                <div
                  key={label}
                  className="flex items-center justify-between rounded-2xl border border-border bg-surface-muted px-4 py-3 text-sm"
                >
                  <span className="text-content-subtle">{label}</span>
                  <span className="font-semibold text-content">{value}</span>
                </div>
              ))}
            </div>
          </aside>
        </div>
      </div>
    </div>
  );
};

export const BrowserIdentitiesPage: React.FC = () => {
  const { profileId } = useParams<{ profileId: string }>();

  if (profileId) {
    return <BrowserIdentityEditorPage />;
  }

  return <BrowserIdentityListPage />;
};
