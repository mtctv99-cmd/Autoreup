import React, { useMemo, useState } from 'react';
import { Check, CheckSquare, ExternalLink, LoaderCircle, Plus, RefreshCw } from '../components/icons';
import { apiRequest, extractWorkerItems, normalizeWorkerItem, type WorkersResponse } from '../lib/api';
import { CREATE_PIPELINE_JOB_ENDPOINT, createJobPayload, type CreateJobFormState } from '../lib/dashboardPayload';
import { WorkerProgress } from '../components/WorkerProgress';
import { StatTiles } from '../components/dashboard/StatTiles';
import { Button } from '../components/ui';
import { useInvalidateQuery, useQuery } from '../lib/query';

type RenderProfile = {
  id?: string | number;
  name?: string;
};

type VoiceItem = {
  id?: string | number;
  voice_id?: string;
  name?: string;
  lang?: string;
  language?: string;
};

type BrowserProfile = {
  id: string;
  name?: string;
  platform?: string;
  group_name?: string;
  channel_name?: string;
  fanpage_ready?: boolean;
  facebook_role?: 'login' | 'page' | string;
  type?: string;
};

type WorkerInstance = {
  worker_id: string;
  status: string;
  current_job?: string;
  heartbeat_age?: number | null;
  liveness: string;
};

type WorkerData = {
  name: string;
  status: string;
  activity_status: string;
  running: number;
  expected: number;
  queue_size: number;
  processed: number;
  instances_detail: WorkerInstance[];
};

function normalizeDashboardWorker(raw: unknown): WorkerData {
  const worker = normalizeWorkerItem(raw);
  const item = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const rawInstances = Array.isArray(item.instances) ? item.instances : [];
  const instances = rawInstances.slice(0, worker.running || 0).map((instance, index) => {
    const record = instance && typeof instance === 'object' ? (instance as Record<string, unknown>) : {};
    const status = String(record.runtime_status || record.status || worker.activity_status || 'idle');

    return {
      worker_id: String(record.worker_id || record.worker_key || `${worker.name}-${index + 1}`),
      status,
      current_job: typeof record.current_job === 'string' ? record.current_job : undefined,
      heartbeat_age: typeof record.heartbeat_age === 'number' ? record.heartbeat_age : null,
      liveness: String(record.liveness || 'running'),
    };
  });

  return {
    name: worker.name,
    status: worker.status || 'stopped',
    activity_status: worker.activity_status || 'idle',
    running: worker.running || 0,
    expected: worker.expected || 0,
    queue_size: worker.queue_size || 0,
    processed: worker.processed || 0,
    instances_detail: instances,
  };
}

type JobFormState = CreateJobFormState & {
  url: string;
  render_profile_id: string;
  voice_id: string;
  download_type: 'video' | 'playlist' | 'short_film';
  target_channels: string[];
  upload_immediately: boolean;
  series_title_reuse: boolean;
  remove_vocals: boolean;
};

const initialForm: JobFormState = {
  url: '',
  render_profile_id: '',
  voice_id: 'auto',
  download_type: 'video',
  target_channels: [],
  upload_immediately: false,
  series_title_reuse: false,
  remove_vocals: true,
};

const platformOrder = ['youtube', 'tiktok', 'facebook', 'bilibili', 'other'];
const EMPTY_WORKERS: WorkerData[] = [];
const EMPTY_RENDER_PROFILES: RenderProfile[] = [];
const EMPTY_VOICES: VoiceItem[] = [];
const EMPTY_BROWSER_PROFILES: BrowserProfile[] = [];

function normalizePlatform(platform?: string | null): string {
  const value = (platform || '').toLowerCase();
  if (platformOrder.includes(value)) {
    return value;
  }
  return 'other';
}

function isFacebookLoginIdentity(profile: BrowserProfile): boolean {
  return (profile.platform || '').toLowerCase() === 'facebook' && profile.facebook_role === 'login';
}

function groupProfiles(profiles: BrowserProfile[]): Record<string, BrowserProfile[]> {
  return profiles.reduce<Record<string, BrowserProfile[]>>((accumulator, profile) => {
    if (isFacebookLoginIdentity(profile)) {
      return accumulator;
    }
    const key = normalizePlatform(profile.platform);
    accumulator[key] = accumulator[key] || [];
    accumulator[key].push(profile);
    return accumulator;
  }, {});
}

export const DashboardPage: React.FC = () => {
  const [form, setForm] = useState<JobFormState>(initialForm);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [openingBrowserProfileId, setOpeningBrowserProfileId] = useState<string | null>(null);
  const invalidateQuery = useInvalidateQuery();

  const dashboardQuery = useQuery(
    'dashboard:bootstrap',
    async () => {
      const [workersData, profileData, voiceData, uploadData] = await Promise.all([
        apiRequest<WorkersResponse>('/api/v2/workers'),
        apiRequest<{ profiles: RenderProfile[] }>('/api/render-profiles/'),
        apiRequest<VoiceItem[] | { voices: VoiceItem[] }>('/api/profiles/voices'),
        apiRequest<{ upload_profiles: BrowserProfile[] }>('/api/profiles/browser?type=upload'),
      ]);

      return {
        workers: extractWorkerItems(workersData).map(normalizeDashboardWorker),
        renderProfiles: profileData.profiles || [],
        voices: Array.isArray(voiceData) ? voiceData : voiceData.voices || [],
        uploadProfiles: uploadData.upload_profiles || [],
      };
    },
    { staleTime: 15_000, initialData: { workers: [], renderProfiles: [], voices: [], uploadProfiles: [] } }
  );

  const workers = dashboardQuery.data?.workers ?? EMPTY_WORKERS;
  const runningWorkerCount = workers.filter((worker) => worker.running > 0).length;
  const renderProfiles = dashboardQuery.data?.renderProfiles ?? EMPTY_RENDER_PROFILES;
  const voices = dashboardQuery.data?.voices ?? EMPTY_VOICES;
  const uploadProfiles = dashboardQuery.data?.uploadProfiles ?? EMPTY_BROWSER_PROFILES;
  const hasRenderProfiles = renderProfiles.some((profile) => profile.id != null);

  const groupedProfiles = useMemo(() => groupProfiles(uploadProfiles), [uploadProfiles]);

  const resolveProfileId = (): string => {
    if (form.render_profile_id) return form.render_profile_id;
    const first = renderProfiles.find((p) => p.id != null);
    if (!first) {
      setError('Vui lòng tạo render profile trước khi tạo job.');
      return '';
    }
    return String(first.id);
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    setSuccessMessage(null);


    const trimmedUrl = form.url.trim();
    if (!trimmedUrl) {
      setError('URL không hợp lệ');
      setSubmitting(false);
      return;
    }

    if (form.download_type === 'short_film') {
      const normalizedUrl = trimmedUrl.toLowerCase();
      if (!normalizedUrl.includes('bilibili.com') && !normalizedUrl.includes('b23.tv')) {
        setError('Short Film chỉ hỗ trợ URL Bilibili.');
        setSubmitting(false);
        return;
      }
    }

    const profileId = resolveProfileId();
    if (!profileId) {
      setSubmitting(false);
      return;
    }

    try {
      await apiRequest(CREATE_PIPELINE_JOB_ENDPOINT, {
        method: 'POST',
        body: createJobPayload(form, trimmedUrl, profileId),
      });
      setSuccessMessage('Job created successfully.');

      setForm(initialForm);
      invalidateQuery('dashboard:bootstrap');
      await dashboardQuery.refetch();
    } catch (submitError) {
      setError(submitError instanceof Error ? submitError.message : 'Failed to create job');
    } finally {
      setSubmitting(false);
    }
  };

  const toggleChannel = (profileId: string) => {
    setForm((current) => {
      const exists = current.target_channels.includes(profileId);
      return {
        ...current,
        target_channels: exists
          ? current.target_channels.filter((item) => item !== profileId)
          : [...current.target_channels, profileId],
      };
    });
  };

  const openBrowserProfile = async (profileId: string) => {
    setOpeningBrowserProfileId(profileId);
    setError(null);
    try {
      const res = await apiRequest<{ message?: string }>(
        `/api/profiles/browser/${profileId}/open`,
        { method: 'POST' }
      );
      invalidateQuery('dashboard:bootstrap');      await dashboardQuery.refetch();      setSuccessMessage(
        res?.message ?? 'Đã mở browser profile. Đóng khi xong — cookies sẽ đồng bộ tự động.'
      );
    } catch (openError) {
      setError(openError instanceof Error ? openError.message : 'Không mở được browser profile');
    } finally {
      setOpeningBrowserProfileId(null);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <Button variant="secondary" size="sm" onClick={() => void dashboardQuery.refetch()}>
          <RefreshCw size={15} />
          Refresh
        </Button>
      </div>

      {error || dashboardQuery.isError ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {error || dashboardQuery.error?.message || 'Failed to load dashboard'}
        </div>
      ) : null}

      {successMessage ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
          {successMessage}
        </div>
      ) : null}

      <section className="space-y-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
          <div className="max-w-[60ch]">
            <h2 className="text-lg font-semibold tracking-tight text-content">System readiness</h2>
            <p className="mt-1 text-sm leading-relaxed text-content-subtle">
              Kiểm tra cấu hình tối thiểu trước khi tạo job pipeline.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <a href="/browser-identities" className="rounded-xl border border-border bg-surface px-3 py-2 text-xs font-semibold text-content transition-colors hover:bg-surface-muted">Create Browser Identity</a>
            <a href="/render-studio/new" className="rounded-xl border border-primary/30 bg-primary/10 px-3 py-2 text-xs font-semibold text-primary transition-colors hover:bg-primary/15">Create Render Profile</a>
            <a href="/settings" className="rounded-xl border border-border bg-surface px-3 py-2 text-xs font-semibold text-content transition-colors hover:bg-surface-muted">Open Worker Settings</a>
          </div>
        </div>
        <StatTiles
          tiles={[
            {
              key: 'render',
              label: 'Render profiles',
              value: hasRenderProfiles ? String(renderProfiles.length) : '0',
              hint: hasRenderProfiles ? 'Ready to assign' : 'Missing required profile',
              tone: hasRenderProfiles ? 'ok' : 'warn',
              feature: true,
              pulse: !hasRenderProfiles,
            },
            {
              key: 'upload',
              label: 'Upload targets',
              value: String(uploadProfiles.length),
              hint: 'Configured channels',
              tone: 'neutral',
            },
            {
              key: 'workers',
              label: 'Workers running',
              value: `${runningWorkerCount}/${workers.length}`,
              hint: runningWorkerCount > 0 ? 'Pipeline active' : 'All idle',
              tone: runningWorkerCount > 0 ? 'ok' : 'neutral',
              pulse: runningWorkerCount > 0,
            },
          ]}
        />
      </section>

      <form onSubmit={handleSubmit} className="card overflow-hidden p-0">
        <div className="border-b border-border bg-surface px-4 py-3">
          <h2 className="flex items-center gap-2 text-base font-semibold text-content">
            <Plus size={18} className="text-primary" /> Create New Job
          </h2>
        </div>

        <div className="bg-surface-muted/30 p-4">
          <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(280px,36%)]">
            <div className="min-w-0 space-y-4">
          <div className="grid grid-cols-1 gap-2 lg:grid-cols-[minmax(0,1fr)_200px]">
            <div>
              <label htmlFor="source-url" className="mb-1 block text-xs font-medium text-content">
                Source URL
              </label>
              <input
                id="source-url"
                type="text"
                required
                value={form.url}
                onChange={(event) => setForm((current) => ({ ...current, url: event.target.value }))}
                placeholder="Bilibili video/channel/series, YouTube video/playlist..."
                className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 text-sm text-content shadow-sm transition-all placeholder:text-content-subtle focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
            <div className="flex items-end">
              <button
                type="submit"
                disabled={submitting || !hasRenderProfiles}
                className="flex w-full items-center justify-center gap-1.5 rounded-md bg-primary px-4 py-1.5 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-4 focus-visible:ring-primary/20 disabled:cursor-not-allowed disabled:opacity-70"
              >
                {submitting ? <LoaderCircle size={16} className="animate-spin" /> : <CheckSquare size={16} />}
                Start Processing Job
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
            <div>
              <label htmlFor="job-type" className="mb-1 block text-xs font-medium text-content">
                Type
              </label>
              <select
                id="job-type"
                value={form.download_type}
                onChange={(event) =>
                  setForm((current) => ({
                    ...current,
                    download_type: event.target.value as JobFormState['download_type'],
                  }))
                }
                className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 text-sm text-content shadow-sm transition-all focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="video">Video</option>
                <option value="playlist">Playlist</option>
                <option value="short_film">Short Film</option>
              </select>
            </div>
            <div>
              <label htmlFor="render-profile" className="mb-1 block text-xs font-medium text-content">
                Render Profile
              </label>
              <select
                id="render-profile"
                value={form.render_profile_id}
                onChange={(event) =>
                  setForm((current) => ({ ...current, render_profile_id: event.target.value }))
                }
                className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 text-sm text-content shadow-sm transition-all focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Default Profile</option>
                {renderProfiles.map((profile) => (
                  <option key={String(profile.id ?? profile.name)} value={String(profile.id ?? '')}>
                    {profile.name || profile.id}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="voice-id" className="mb-1 block text-xs font-medium text-content">
                Voice (TTS)
              </label>
              <select
                id="voice-id"
                value={form.voice_id}
                onChange={(event) => setForm((current) => ({ ...current, voice_id: event.target.value }))}
                className="w-full rounded-md border border-border bg-surface px-2.5 py-1.5 text-sm text-content shadow-sm transition-all focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="auto">Auto (use render profile default)</option>
                {voices.map((voice) => {
                  const voiceId = voice.voice_id || String(voice.id ?? '');
                  const language = voice.lang || voice.language;
                  return (
                    <option key={voiceId} value={voiceId}>
                      {voice.name || voiceId}
                      {language ? ` (${language})` : ''}
                    </option>
                  );
                })}
              </select>
            </div>
          </div>

          <div className="flex items-start gap-2 rounded-md border border-sky-500/25 bg-sky-500/10 p-2">
            <input
              type="checkbox"
              id="upload-immediately"
              checked={form.upload_immediately}
              onChange={(event) =>
                setForm((current) => ({ ...current, upload_immediately: event.target.checked }))
              }
              className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-border-strong text-sky-600 dark:text-sky-300 focus:ring-2 focus:ring-sky-500/20"
            />
            <label htmlFor="upload-immediately" className="min-w-0 flex-1 cursor-pointer text-[13px] leading-snug text-content">
              <span className="font-semibold">Upload ngay sau khi xử lý xong</span>
              <span className="block text-[11px] font-normal text-content-subtle">
                Bỏ qua khung giờ upload, upload ngay khi xong.
              </span>
            </label>
          </div>

          {form.download_type === 'playlist' || form.download_type === 'short_film' ? (
            <div className="flex items-start gap-2 rounded-md border border-emerald-500/25 bg-emerald-500/10 p-2">
              <input
                type="checkbox"
                id="series-title-reuse"
                checked={form.series_title_reuse}
                onChange={(event) =>
                  setForm((current) => ({ ...current, series_title_reuse: event.target.checked }))
                }
                className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-border-strong text-emerald-600 dark:text-emerald-300 focus:ring-2 focus:ring-emerald-500/20"
              />
              <label htmlFor="series-title-reuse" className="min-w-0 flex-1 cursor-pointer text-[13px] leading-snug text-content">
                <span className="font-semibold">Seri — dịch tiêu đề một lần</span>
                <span className="block text-[11px] font-normal text-content-subtle">
                  Tập 1 cache; tập sau tái dùng. Số tập do hệ thống.
                </span>
              </label>
            </div>
          ) : null}

          <div className="flex items-start gap-2 rounded-md border border-purple-100 bg-fuchsia-500/10 p-2">
            <input
              type="checkbox"
              id="remove-vocals"
              checked={form.remove_vocals}
              onChange={(event) =>
                setForm((current) => ({ ...current, remove_vocals: event.target.checked }))
              }
              className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-border-strong text-purple-600 dark:text-fuchsia-300 focus:ring-2 focus:ring-purple-500/20"
            />
            <label htmlFor="remove-vocals" className="min-w-0 flex-1 cursor-pointer text-[13px] leading-snug text-content">
              <span className="font-semibold">Bỏ giọng gốc, giữ âm nền</span>
              <span className="block text-[11px] font-normal text-content-subtle">
                Giảm vocal trong audio gốc trước khi overlay TTS (Demucs).
              </span>
            </label>
          </div>

              <WorkerProgress workers={workers} />
            </div>

            <div className="min-w-0">
            <label className="mb-1.5 block text-sm font-medium text-content">
              Upload Profiles
            </label>
            <div className="rounded-lg border border-border bg-surface p-2.5 shadow-sm">
              <p className="mb-2 text-xs leading-snug text-content-subtle">
                Chọn targets · Facebook thiếu page_target bị khóa
              </p>
                {platformOrder.map((platform) => {
                  const profiles = groupedProfiles[platform] || [];
                  if (profiles.length === 0) {
                    return null;
                  }

                  return (
                    <div key={platform} className="mb-2 last:mb-0">
                      <div className="mb-1 flex items-center justify-between px-0.5">
                        <span className="text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                          {platform}
                        </span>
                        <span className="text-[10px] text-content-subtle">{profiles.length}</span>
                      </div>
                      <div className="flex flex-col gap-1">
                        {profiles.map((profile) => {
                          const selected = form.target_channels.includes(profile.id);
                          const isFacebookPage =
                            (profile.platform || '').toLowerCase() === 'facebook' && profile.facebook_role === 'page';
                          const disabled = isFacebookPage && !profile.fanpage_ready;
                          const displayName = (profile.name || '').trim() || profile.id;
                          const metaBits: string[] = [];
                          if (profile.group_name) metaBits.push(`Nhóm: ${profile.group_name}`);
                          if (profile.channel_name) metaBits.push(`Kênh: ${profile.channel_name}`);
                          const metaLine =
                            metaBits.length > 0 ? metaBits.join(' · ') : 'Chưa gán nhóm / kênh';

                          return (
                            <div
                              key={profile.id}
                              className={`flex w-full items-stretch gap-0 overflow-hidden rounded-md border transition-all ${
                                selected
                                  ? 'border-sky-500 bg-sky-500/10 text-content shadow-sm'
                                  : 'border-border bg-surface-muted text-content hover:border-border-strong'
                              }`}
                            >
                              <button
                                type="button"
                                disabled={disabled}
                                onClick={() => toggleChannel(profile.id)}
                                className={`flex min-w-0 flex-1 items-start gap-2 px-2.5 py-1.5 text-left transition-colors ${
                                  disabled ? 'cursor-not-allowed opacity-50' : 'hover:bg-surface/70'
                                }`}
                              >
                                <div className="min-w-0 flex-1 space-y-0.5 text-left">
                                  <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
                                    <span className="min-w-0 break-words text-[13px] font-semibold leading-snug text-content">
                                      {displayName}
                                    </span>
                                    <span className="shrink-0 rounded-md bg-surface-muted px-1 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-content-muted">
                                      {profile.platform || '—'}
                                    </span>
                                    {profile.platform === 'facebook' ? (
                                      <span
                                        className={`shrink-0 text-[9px] font-medium ${
                                          profile.fanpage_ready ? 'text-emerald-600 dark:text-emerald-300' : 'text-rose-600 dark:text-rose-300'
                                        }`}
                                      >
                                        {profile.fanpage_ready ? 'Fanpage OK' : 'Thiếu page'}
                                      </span>
                                    ) : null}
                                  </div>
                                  <p className="text-[10px] leading-tight text-content-subtle">{metaLine}</p>
                                </div>
                                <span
                                  className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
                                    selected
                                      ? 'border-primary bg-primary text-primary-contrast'
                                      : 'border-border-strong bg-surface text-transparent'
                                  }`}
                                  aria-hidden
                                >
                                  <Check size={11} weight="bold" />
                                </span>
                              </button>
                              <button
                                type="button"
                                disabled={openingBrowserProfileId === profile.id}
                                onClick={() => void openBrowserProfile(profile.id)}
                                className="flex w-[3.25rem] shrink-0 flex-col items-center justify-center gap-0.5 border-l border-border bg-surface/90 px-1 py-1 text-[9px] font-semibold uppercase tracking-wide text-content-muted transition-colors hover:bg-surface-muted disabled:cursor-wait sm:w-14 sm:flex-row sm:gap-1 sm:px-2 sm:text-[10px] sm:normal-case sm:tracking-normal"
                                title="Mở Chromium với profile này"
                              >
                                {openingBrowserProfileId === profile.id ? (
                                  <LoaderCircle size={13} className="animate-spin text-content-subtle" />
                                ) : (
                                  <ExternalLink size={13} className="shrink-0 text-content-subtle" />
                                )}
                                <span className="leading-tight">Mở</span>
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  );
                })}

                {uploadProfiles.length === 0 ? (
                  <div className="rounded-md border border-dashed border-border py-4 text-center text-xs text-content-subtle">
                    No upload profiles found. Create them in Browser Identities.
                  </div>
                ) : null}
            </div>
            </div>
          </div>
        </div>

        <div className="flex flex-col gap-2 border-t border-border bg-surface-muted px-4 py-2.5 sm:flex-row sm:justify-end">
          <button
            type="button"
            onClick={() => setForm(initialForm)}
            className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm font-medium text-content-muted shadow-sm transition-colors hover:bg-surface-muted hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
          >
            Reset Form
          </button>
        </div>
      </form>

    </div>
  );
};
