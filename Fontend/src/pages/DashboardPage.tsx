import React, { useMemo, useState } from 'react';
import { CheckSquare, ExternalLink, LoaderCircle, Plus, RefreshCw } from 'lucide-react';
import { apiRequest, extractWorkerItems, normalizeWorkerItem, type WorkersResponse } from '../lib/api';
import { WorkerProgress } from '../components/WorkerProgress';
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

type JobFormState = {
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

function normalizePlatform(platform?: string | null): string {
  const value = (platform || '').toLowerCase();
  if (platformOrder.includes(value)) {
    return value;
  }
  return 'other';
}

function groupProfiles(profiles: BrowserProfile[]): Record<string, BrowserProfile[]> {
  return profiles.reduce<Record<string, BrowserProfile[]>>((accumulator, profile) => {
    const key = normalizePlatform(profile.platform);
    accumulator[key] = accumulator[key] || [];
    accumulator[key].push(profile);
    return accumulator;
  }, {});
}

export const CREATE_PIPELINE_JOB_ENDPOINT = '/api/v2/jobs';

export function createJobPayload(form: JobFormState, sourceUrl: string, renderProfileId: string) {
  const voiceId = form.voice_id && form.voice_id !== 'auto' ? form.voice_id : undefined;

  return {
    source_url: sourceUrl,
    download_type: form.download_type,
    render_profile_id: renderProfileId,
    ...(voiceId ? { voice_id: voiceId } : {}),
    target_channels: form.target_channels,
    upload_immediately: form.upload_immediately,
    series_title_reuse: form.series_title_reuse,
    remove_vocals: form.remove_vocals,
  };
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

  const workers = dashboardQuery.data?.workers || [];
  const renderProfiles = dashboardQuery.data?.renderProfiles || [];
  const voices = dashboardQuery.data?.voices || [];
  const uploadProfiles = dashboardQuery.data?.uploadProfiles || [];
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
      <div className="flex items-center justify-between">
        <h1 className="heading-1">Jobs</h1>
        <button
          type="button"
          onClick={() => void dashboardQuery.refetch()}
          className="flex items-center gap-1.5 rounded-md border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
        >
          <RefreshCw size={16} />
          Refresh
        </button>
      </div>

      {error || dashboardQuery.isError ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error || dashboardQuery.error?.message || 'Failed to load dashboard'}
        </div>
      ) : null}

      {successMessage ? (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
          {successMessage}
        </div>
      ) : null}

      <section className="card p-4">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-base font-semibold text-slate-800">System readiness</h2>
            <p className="mt-1 text-sm text-slate-500">Kiểm tra cấu hình tối thiểu trước khi tạo job pipeline.</p>
          </div>
          <div className="flex flex-wrap gap-2">
            <a href="/browser-identities" className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50">Create Browser Identity</a>
            <a href="/render-studio/new" className="rounded-lg border border-primary/30 bg-primary/10 px-3 py-2 text-xs font-semibold text-primary hover:bg-primary/20">Create Render Profile</a>
            <a href="/settings" className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50">Open Worker Settings</a>
          </div>
        </div>
        <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-3">
          <div className={`rounded-xl border px-4 py-3 ${hasRenderProfiles ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-rose-200 bg-rose-50 text-rose-700'}`}>
            <p className="text-xs font-semibold uppercase tracking-wide">Render profiles</p>
            <p className="mt-1 text-sm font-medium">{hasRenderProfiles ? `${renderProfiles.length} ready` : 'Missing required profile'}</p>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 text-slate-700">
            <p className="text-xs font-semibold uppercase tracking-wide">Upload targets</p>
            <p className="mt-1 text-sm font-medium">{uploadProfiles.length} configured</p>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 text-slate-700">
            <p className="text-xs font-semibold uppercase tracking-wide">Workers</p>
            <p className="mt-1 text-sm font-medium">{workers.filter((worker) => worker.running > 0).length}/{workers.length} running</p>
          </div>
        </div>
      </section>

      <form onSubmit={handleSubmit} className="card overflow-hidden p-0">
        <div className="border-b border-slate-100 bg-white px-4 py-3">
          <h2 className="flex items-center gap-2 text-base font-semibold text-slate-800">
            <Plus size={18} className="text-primary" /> Create New Job
          </h2>
        </div>

        <div className="bg-slate-50/30 p-4">
          <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(280px,36%)]">
            <div className="min-w-0 space-y-4">
          <div className="grid grid-cols-1 gap-2 lg:grid-cols-[minmax(0,1fr)_200px]">
            <div>
              <label htmlFor="source-url" className="mb-1 block text-xs font-medium text-slate-700">
                Source URL
              </label>
              <input
                id="source-url"
                type="text"
                required
                value={form.url}
                onChange={(event) => setForm((current) => ({ ...current, url: event.target.value }))}
                placeholder="Bilibili video/channel/series, YouTube video/playlist..."
                className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-sm text-slate-800 shadow-sm transition-all placeholder:text-slate-400 focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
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
              <label htmlFor="job-type" className="mb-1 block text-xs font-medium text-slate-700">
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
                className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-sm text-slate-800 shadow-sm transition-all focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="video">Video</option>
                <option value="playlist">Playlist</option>
                <option value="short_film">Short Film</option>
              </select>
            </div>
            <div>
              <label htmlFor="render-profile" className="mb-1 block text-xs font-medium text-slate-700">
                Render Profile
              </label>
              <select
                id="render-profile"
                value={form.render_profile_id}
                onChange={(event) =>
                  setForm((current) => ({ ...current, render_profile_id: event.target.value }))
                }
                className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-sm text-slate-800 shadow-sm transition-all focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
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
              <label htmlFor="voice-id" className="mb-1 block text-xs font-medium text-slate-700">
                Voice (TTS)
              </label>
              <select
                id="voice-id"
                value={form.voice_id}
                onChange={(event) => setForm((current) => ({ ...current, voice_id: event.target.value }))}
                className="w-full rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-sm text-slate-800 shadow-sm transition-all focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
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

          <div className="flex items-start gap-2 rounded-md border border-blue-100 bg-blue-50/50 p-2">
            <input
              type="checkbox"
              id="upload-immediately"
              checked={form.upload_immediately}
              onChange={(event) =>
                setForm((current) => ({ ...current, upload_immediately: event.target.checked }))
              }
              className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-slate-300 text-blue-600 focus:ring-2 focus:ring-blue-500/20"
            />
            <label htmlFor="upload-immediately" className="min-w-0 flex-1 cursor-pointer text-[13px] leading-snug text-slate-700">
              <span className="font-semibold">Upload ngay sau khi xử lý xong</span>
              <span className="block text-[11px] font-normal text-slate-500">
                Bỏ qua khung giờ upload, upload ngay khi xong.
              </span>
            </label>
          </div>

          {form.download_type === 'playlist' || form.download_type === 'short_film' ? (
            <div className="flex items-start gap-2 rounded-md border border-emerald-100 bg-emerald-50/50 p-2">
              <input
                type="checkbox"
                id="series-title-reuse"
                checked={form.series_title_reuse}
                onChange={(event) =>
                  setForm((current) => ({ ...current, series_title_reuse: event.target.checked }))
                }
                className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-slate-300 text-emerald-600 focus:ring-2 focus:ring-emerald-500/20"
              />
              <label htmlFor="series-title-reuse" className="min-w-0 flex-1 cursor-pointer text-[13px] leading-snug text-slate-700">
                <span className="font-semibold">Seri — dịch tiêu đề một lần</span>
                <span className="block text-[11px] font-normal text-slate-500">
                  Tập 1 cache; tập sau tái dùng. Số tập do hệ thống.
                </span>
              </label>
            </div>
          ) : null}

          <div className="flex items-start gap-2 rounded-md border border-purple-100 bg-purple-50/50 p-2">
            <input
              type="checkbox"
              id="remove-vocals"
              checked={form.remove_vocals}
              onChange={(event) =>
                setForm((current) => ({ ...current, remove_vocals: event.target.checked }))
              }
              className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-slate-300 text-purple-600 focus:ring-2 focus:ring-purple-500/20"
            />
            <label htmlFor="remove-vocals" className="min-w-0 flex-1 cursor-pointer text-[13px] leading-snug text-slate-700">
              <span className="font-semibold">Bỏ giọng gốc, giữ âm nền</span>
              <span className="block text-[11px] font-normal text-slate-500">
                Giảm vocal trong audio gốc trước khi overlay TTS (Demucs).
              </span>
            </label>
          </div>

              <WorkerProgress workers={workers} />
            </div>

            <div className="min-w-0">
            <label className="mb-1.5 block text-sm font-medium text-slate-700">
              Upload Profiles
            </label>
            <div className="rounded-lg border border-slate-200 bg-white p-2.5 shadow-sm">
              <p className="mb-2 text-xs leading-snug text-slate-500">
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
                        <span className="text-[10px] font-semibold uppercase tracking-wider text-slate-500">
                          {platform}
                        </span>
                        <span className="text-[10px] text-slate-400">{profiles.length}</span>
                      </div>
                      <div className="flex flex-col gap-1">
                        {profiles.map((profile) => {
                          const selected = form.target_channels.includes(profile.id);
                          const disabled = false;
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
                                  ? 'border-blue-500 bg-blue-50 text-slate-900 shadow-sm'
                                  : 'border-slate-200 bg-slate-50 text-slate-700 hover:border-slate-300'
                              }`}
                            >
                              <button
                                type="button"
                                disabled={disabled}
                                onClick={() => toggleChannel(profile.id)}
                                className={`flex min-w-0 flex-1 items-start gap-2 px-2.5 py-1.5 text-left transition-colors ${
                                  disabled ? 'cursor-not-allowed opacity-50' : 'hover:bg-white/60'
                                }`}
                              >
                                <div className="min-w-0 flex-1 space-y-0.5 text-left">
                                  <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
                                    <span className="min-w-0 break-words text-[13px] font-semibold leading-snug text-slate-900">
                                      {displayName}
                                    </span>
                                    <span className="shrink-0 rounded-md bg-slate-200/80 px-1 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-slate-600">
                                      {profile.platform || '—'}
                                    </span>
                                    {profile.platform === 'facebook' ? (
                                      <span
                                        className={`shrink-0 text-[9px] font-medium ${
                                          profile.fanpage_ready ? 'text-emerald-600' : 'text-rose-600'
                                        }`}
                                      >
                                        {profile.fanpage_ready ? 'Fanpage OK' : 'Thiếu page'}
                                      </span>
                                    ) : null}
                                  </div>
                                  <p className="text-[10px] leading-tight text-slate-500">{metaLine}</p>
                                </div>
                                <span
                                  className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border text-[9px] ${
                                    selected
                                      ? 'border-blue-500 bg-blue-500 text-white'
                                      : 'border-slate-300 bg-white text-transparent'
                                  }`}
                                  aria-hidden
                                >
                                  ✓
                                </span>
                              </button>
                              <button
                                type="button"
                                disabled={openingBrowserProfileId === profile.id}
                                onClick={() => void openBrowserProfile(profile.id)}
                                className="flex w-[3.25rem] shrink-0 flex-col items-center justify-center gap-0.5 border-l border-slate-200/90 bg-white/90 px-1 py-1 text-[9px] font-semibold uppercase tracking-wide text-slate-600 transition-colors hover:bg-slate-100 disabled:cursor-wait sm:w-14 sm:flex-row sm:gap-1 sm:px-2 sm:text-[10px] sm:normal-case sm:tracking-normal"
                                title="Mở Chromium với profile này"
                              >
                                {openingBrowserProfileId === profile.id ? (
                                  <LoaderCircle size={13} className="animate-spin text-slate-500" />
                                ) : (
                                  <ExternalLink size={13} className="shrink-0 text-slate-500" />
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
                  <div className="rounded-md border border-dashed border-slate-200 py-4 text-center text-xs text-slate-500">
                    No upload profiles found. Create them in Browser Identities.
                  </div>
                ) : null}
            </div>
            </div>
          </div>
        </div>

        <div className="flex flex-col gap-2 border-t border-slate-100 bg-slate-50/50 px-4 py-2.5 sm:flex-row sm:justify-end">
          <button
            type="button"
            onClick={() => setForm(initialForm)}
            className="rounded-md border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium text-slate-600 shadow-sm transition-colors hover:bg-slate-50 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
          >
            Reset Form
          </button>
        </div>
      </form>

    </div>
  );
};
