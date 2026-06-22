import type { JobDetailResponse, QueueEntry, TierTestResult, TranslationTierConfig } from './types';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? '';

async function apiRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const controller = new AbortController();
  const id = setTimeout(() => controller.abort(), 30_000);

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(init?.headers as Record<string, string>),
  };

  const apiKey = getApiKey();
  if (apiKey) headers['X-API-Key'] = apiKey;

  try {
    const res = await fetch(`${API_BASE_URL}${path}`, {
      ...init,
      headers,
      signal: controller.signal,
    });

    if (res.status === 204) return undefined as T;

    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        msg = body.detail ?? JSON.stringify(body);
      } catch { /* ignore */ }
      throw new Error(msg);
    }

    return (await res.json()) as T;
  } finally {
    clearTimeout(id);
  }
}

function unwrapArray(raw: unknown, ...keys: string[]): unknown[] {
  if (Array.isArray(raw)) return raw;
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>;
    // Check top-level keys
    for (const key of keys) {
      if (Array.isArray(obj[key])) return obj[key] as unknown[];
    }
    // Check data.{key}
    const data = obj.data;
    if (data && typeof data === 'object') {
      const dataObj = data as Record<string, unknown>;
      for (const key of keys) {
        if (Array.isArray(dataObj[key])) return dataObj[key] as unknown[];
      }
    }
    // Check data.items (generic)
    if (Array.isArray(data)) return data;
    if (data && typeof data === 'object' && Array.isArray((data as Record<string, unknown>).items)) {
      return (data as Record<string, unknown>).items as unknown[];
    }
  }
  return [];
}

function getApiKey(): string | null {
  return sessionStorage.getItem('sever_api_key');
}

function setApiKey(key: string): void {
  sessionStorage.setItem('sever_api_key', key);
}

/* ---- Jobs ---- */

interface GetJobsParams {
  status?: string;
  page?: number;
  page_size?: number;
}

function getJobs(params?: GetJobsParams) {
  const sp = new URLSearchParams();
  if (params?.status) sp.set('status', params.status);
  // backend uses limit/offset, not page/page_size
  if (params?.page != null && params?.page_size != null) {
    sp.set('offset', String((params.page - 1) * params.page_size));
    sp.set('limit', String(params.page_size));
  }
  const qs = sp.toString();
  return apiRequest<unknown>(`/api/v2/jobs${qs ? '?' + qs : ''}`).then(r => unwrapArray(r, 'items'));
}

function getJobDetail(jobId: string) {
  return apiRequest<JobDetailResponse>(`/api/v2/jobs/${jobId}`);
}

function getWorkers() {
  return apiRequest<unknown>('/api/v2/workers').then(r => unwrapArray(r, 'workers', 'items'));
}

function createJob(payload: unknown) {
  return apiRequest<unknown>('/api/v2/jobs', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

function cancelJob(jobId: string) {
  return apiRequest<unknown>(`/api/v2/jobs/${jobId}/cancel`, { method: 'POST' });
}

function deleteJob(jobId: string) {
  return apiRequest<void>(`/api/v2/jobs/${jobId}`, { method: 'DELETE' });
}

/* ---- System ---- */

function getSystemStatus() {
  return apiRequest<unknown>('/api/v2/system/status');
}

interface GetLogsParams {
  since?: string;
  level?: string;
  limit?: number;
  worker?: string;
  job_id?: string;
}

function getLogs(params?: GetLogsParams) {
  const sp = new URLSearchParams();
  if (params?.since) sp.set('since', params.since);
  if (params?.level) sp.set('level', params.level);
  if (params?.limit) sp.set('limit', String(params.limit));
  if (params?.worker) sp.set('worker', params.worker);
  if (params?.job_id) sp.set('job_id', params.job_id);
  const qs = sp.toString();
  return apiRequest<unknown[]>(`/api/v2/system/logs${qs ? '?' + qs : ''}`);
}

function getSettings() {
  return apiRequest<unknown>('/api/v2/settings');
}

function saveSettings(settings: unknown, reason: string) {
  return apiRequest<unknown>('/api/v2/settings/activate', {
    method: 'POST',
    body: JSON.stringify({ settings, actor: "admin_ui", reason }),
  });
}

async function testTranslationTier(tier: TranslationTierConfig): Promise<TierTestResult> {
  const response = await apiRequest<any>('/api/settings/test-tier', {
    method: 'POST',
    body: JSON.stringify({ tier }),
  });
  const data = response?.data ?? response;
  return {
    success: Boolean(response?.success ?? data?.success),
    provider: data?.provider ?? tier.provider,
    model: data?.model ?? tier.model ?? '',
    test_kind: data?.test_kind,
    output: data?.output,
    message: response?.message ?? data?.message,
    detail: response?.detail ?? data?.detail,
  };
}

/* ---- Queue & Profiles ---- */

interface QueueParams {
  status?: string;
  page?: number;
  platform?: string;
  channel?: string;
  series?: string;
  search?: string;
}

function getUploadQueue(params?: QueueParams) {
  const sp = new URLSearchParams();
  if (params?.status) sp.set('status', params.status);
  if (params?.page) sp.set('page', String(params.page));
  if (params?.platform) sp.set('platform', params.platform);
  if (params?.channel) sp.set('channel', params.channel);
  if (params?.series) sp.set('series', params.series);
  if (params?.search) sp.set('search', params.search);
  const qs = sp.toString();
  return apiRequest<unknown>(`/api/upload-queue/entries${qs ? '?' + qs : ''}`).then(r => unwrapArray(r, 'entries'));
}

function getRenderProfiles() {
  return apiRequest<unknown>('/api/render-profiles/').then(r => unwrapArray(r, 'profiles'));
}

function getVoices(params?: { engine?: string; language?: string }) {
  const qs = params
    ? '?' + new URLSearchParams(Object.fromEntries(Object.entries(params).filter(([_, v]) => v))).toString()
    : '';
  return apiRequest<unknown>(`/api/profiles/voices${qs}`).then(r => unwrapArray(r, 'voices'));
}

function getUploadProfiles() {
  return apiRequest<unknown>('/api/profiles/browser?type=upload').then(r => unwrapArray(r, 'upload_profiles', 'profiles'));
}

function getLanguages(): Promise<Record<string, string>> {
  return apiRequest<unknown>('/api/profiles/languages').then(r => {
    const data = (r as any)?.data ?? r;
    return typeof data === 'object' ? data : {};
  });
}

/* ---- Worker control ---- */

function startWorker(name: string) {
  return apiRequest<unknown>(`/api/v2/workers/${name}/start`, { method: 'POST' });
}

function stopWorker(name: string) {
  return apiRequest<unknown>(`/api/v2/workers/${name}/stop`, { method: 'POST' });
}

/** No single restart route exists — stop then start. */
async function restartWorker(name: string) {
  await stopWorker(name);
  await startWorker(name);
}

function scaleWorker(name: string, count: number) {
  return apiRequest<unknown>(`/api/v2/workers/${name}/scale`, {
    method: 'POST',
    body: JSON.stringify({ desired_scale: count }),
  });
}

function mutateAllWorkers(action: 'start' | 'stop' | 'restart') {
  return apiRequest<unknown>(`/api/v2/system/control/${action}`, { method: 'POST' });
}

/* ---- Helpers ---- */

function toVietnamTime(iso?: string | number | Date | null): string {
  if (iso == null) return "-";
  try {
    return new Intl.DateTimeFormat('vi-VN', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).format(new Date(iso));
  } catch {
    return String(iso);
  }
}

function statusTone(status: string): string {
  switch (status) {
    case 'running':
    case 'active':
    case 'completed':
    case 'success':
      return 'emerald';
    case 'pending':
    case 'queued':
    case 'idle':
    case 'paused':
      return 'amber';
    case 'failed':
    case 'error':
    case 'dead':
    case 'cancelled':
      return 'rose';
    case 'starting':
    case 'initializing':
    case 'recovering':
      return 'blue';
    default:
      return 'slate';
  }
}

function statusClassName(status: string): string {
  const tone = statusTone(status);
  switch (tone) {
    case 'emerald':
      return 'text-emerald-600 bg-emerald-50 dark:text-emerald-400 dark:bg-emerald-950/40';
    case 'amber':
      return 'text-amber-600 bg-amber-50 dark:text-amber-400 dark:bg-amber-950/40';
    case 'rose':
      return 'text-rose-600 bg-rose-50 dark:text-rose-400 dark:bg-rose-950/40';
    case 'blue':
      return 'text-blue-600 bg-blue-50 dark:text-blue-400 dark:bg-blue-950/40';
    default:
      return 'text-slate-600 bg-slate-50 dark:text-slate-400 dark:bg-slate-950/40';
  }
}

/* ---- Job v2 ---- */

function getJobAudit(jobId: string) {
  return apiRequest<unknown[]>(`/api/v2/jobs/${jobId}/audit`);
}

function retryJobStage(jobId: string, stage: string, itemId: string, chunkIndex?: number, segmentIndex?: number, reason?: string) {
  return apiRequest<unknown>(`/api/v2/jobs/${jobId}/retry`, {
    method: 'POST',
    body: JSON.stringify({
      stage,
      item_id: itemId,
      chunk_index: chunkIndex,
      segment_index: segmentIndex,
      reason,
    }),
  });
}

function updateJob(jobId: string, updates: Record<string, unknown>) {
  return apiRequest<unknown>(`/api/v2/jobs/${jobId}`, {
    method: 'PATCH',
    body: JSON.stringify(updates),
  });
}

/* ---- Playlists ---- */

function getPlaylists() {
  return apiRequest<unknown>('/api/v2/playlists').then(r => unwrapArray(r, 'playlists'));
}

function getPlaylistVideos(playlistId: string) {
  return apiRequest<unknown>(`/api/v2/playlists/${playlistId}/videos?limit=1000`).then(r => unwrapArray(r, 'videos'));
}

function updatePlaylist(id: string, patch: Record<string, unknown>) {
  return apiRequest<unknown>(`/api/v2/playlists/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  });
}

function rescanPlaylist(id: string) {
  return apiRequest<unknown>(`/api/v2/playlists/${id}/rescan`, { method: 'POST' });
}

function deletePlaylist(id: string) {
  return apiRequest<void>(`/api/v2/playlists/${id}`, { method: 'DELETE' });
}

function reorderPlaylistVideos(id: string, videoIds: string[]) {
  return apiRequest<unknown>(`/api/v2/playlists/${id}/reorder`, {
    method: 'POST',
    body: JSON.stringify({ video_ids: videoIds }),
  });
}

function removePlaylistVideo(playlistId: string, videoId: string) {
  return apiRequest<void>(`/api/v2/playlists/${playlistId}/videos/${videoId}`, { method: 'DELETE' });
}

function createPlaylist(payload: Record<string, unknown>) {
  return apiRequest<unknown>('/api/v2/playlists', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

/* ---- Short Films ---- */

function getShortFilms() {
  return apiRequest<unknown>('/api/v2/short-films').then(r => unwrapArray(r, 'data'));
}

function createShortFilm(url: string) {
  return apiRequest<unknown>('/api/v2/short-films', {
    method: 'POST',
    body: JSON.stringify({ url }),
  });
}

function deleteShortFilm(id: string) {
  return apiRequest<void>(`/api/v2/short-films/${id}`, { method: 'DELETE' });
}

/* ---- Browser Profiles ---- */

function getBrowserProfiles(type?: string) {
  const qs = type ? `?type=${encodeURIComponent(type)}` : '';
  return apiRequest<unknown>(`/api/profiles/browser${qs}`).then(r => unwrapArray(r, 'upload_profiles', 'profiles'));
}

function createBrowserProfile(payload: Record<string, unknown>) {
  return apiRequest<unknown>('/api/profiles/browser', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

function updateBrowserProfile(id: string, payload: Record<string, unknown>) {
  return apiRequest<unknown>(`/api/profiles/browser/${id}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

function deleteBrowserProfile(id: string) {
  return apiRequest<void>(`/api/profiles/browser/${id}`, { method: 'DELETE' });
}

function openBrowserProfile(id: string) {
  return apiRequest<unknown>(`/api/profiles/browser/${id}/open`, { method: 'POST' });
}

/* ---- Metrics & Settings ---- */

function getMetrics() {
  return apiRequest<unknown>('/metrics');
}

function getSettingsHistory(limit?: number) {
  const qs = limit ? `?limit=${limit}` : '';
  return apiRequest<unknown>(`/api/v2/settings/history${qs}`).then(r => unwrapArray(r, 'items'));
}

function rollbackSettings(versionId?: string) {
  return apiRequest<unknown>('/api/v2/settings/rollback', {
    method: 'POST',
    body: versionId ? JSON.stringify({ version_id: versionId }) : undefined,
  });
}

/* ---- Upload Queue Management ---- */

function getQueueStats() {
  return apiRequest<unknown>('/api/upload-queue/stats').then(r => {
    const obj = r as Record<string, unknown>;
    const data = obj.data as Record<string, unknown> | undefined;
    return (data?.totals ?? obj) as Record<string, number>;
  });
}

function retryUpload(channelId: string, jobId: string) {
  return apiRequest<unknown>(`/api/upload-queue/retry/${channelId}/${jobId}`, { method: 'POST' });
}

function uploadNow(channelId: string, jobId: string) {
  return apiRequest<unknown>(`/api/upload-queue/upload-now/${channelId}/${jobId}`, { method: 'POST' });
}

function cancelUpload(channelId: string, jobId: string) {
  return apiRequest<void>(`/api/upload-queue/cancel/${channelId}/${jobId}`, { method: 'DELETE' });
}

function deleteUpload(channelId: string, jobId: string) {
  return apiRequest<void>(`/api/upload-queue/delete/${channelId}/${jobId}`, { method: 'DELETE' });
}

function requeueUpload(jobId: string, channelIds: string[]) {
  return apiRequest<unknown>('/api/upload-queue/requeue', {
    method: 'POST',
    body: JSON.stringify({ job_id: jobId, channel_ids: channelIds }),
  });
}

function openUploadVideo(channelId: string, jobId: string): void {
  window.open(`/api/upload-queue/open/${channelId}/${jobId}`, '_blank');
}

/* ---- Queue Entry Status Helper ---- */

function normalizeQueueEntryStatus(entry: QueueEntry): string {
  const raw = entry.queue_status ?? 'unknown';
  const map: Record<string, string> = {
    queued: 'pending',
    uploading: 'uploading',
    uploaded: 'completed',
    done: 'completed',
    error: 'failed',
    cancelled: 'cancelled',
  };
  return map[raw] ?? raw;
}

export {
  API_BASE_URL,
  apiRequest,
  getApiKey,
  setApiKey,
  getJobs,
  getJobDetail,
  getWorkers,
  createJob,
  cancelJob,
  deleteJob,
  getSystemStatus,
  getLogs,
  getSettings,
  saveSettings,
  testTranslationTier,
  getUploadQueue,
  getRenderProfiles,
  getVoices,
  getUploadProfiles,
  startWorker,
  stopWorker,
  restartWorker,
  scaleWorker,
  mutateAllWorkers,
  toVietnamTime,
  statusTone,
  statusClassName,
  getJobAudit,
  retryJobStage,
  updateJob,
  getPlaylists,
  getPlaylistVideos,
  updatePlaylist,
  rescanPlaylist,
  deletePlaylist,
  reorderPlaylistVideos,
  removePlaylistVideo,
  createPlaylist,
  getShortFilms,
  createShortFilm,
  deleteShortFilm,
  getLanguages,
  getBrowserProfiles,
  createBrowserProfile,
  updateBrowserProfile,
  deleteBrowserProfile,
  openBrowserProfile,
  getMetrics,
  getSettingsHistory,
  rollbackSettings,
  getQueueStats,
  retryUpload,
  uploadNow,
  cancelUpload,
  deleteUpload,
  requeueUpload,
  openUploadVideo,
  normalizeQueueEntryStatus,
};
