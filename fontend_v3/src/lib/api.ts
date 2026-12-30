import type {
  AuditRecord, BrowserProfile, FacebookPageCandidate, Job, JobDetailResponse,
  LogEntry, PlaylistItem, QueueEntry, QueueStats,
  SettingsHistoryItem, ShortFilmItem, TierTestResult,
  TranslationTierConfig, UploadProfile, VoiceItem, WorkerInfo, WorkerHealth, WorkerAdmission,
} from './types';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? '';

import type { Draft, DraftPolicy, approvalSnapshot } from './manualDrafts';

export function manualDraftPolicy(profileId: string, enabled?: boolean) {
  const path = '/api/v2/deliveries/profiles/' + encodeURIComponent(profileId) + '/manual-drafts';
  return v2Request<DraftPolicy>(path, enabled === undefined ? {} : {
    method: 'PATCH', body: JSON.stringify({ delivery_plan_enabled: enabled }),
  });
}

export function reviewDrafts() {
  return v2Request<{ items: Draft[]; limit: number }>('/api/v2/deliveries/review');
}

export function approveDraft(snapshot: NonNullable<ReturnType<typeof approvalSnapshot>>) {
  return v2Request<{ delivery_id: number; state: string; replayed: boolean }>('/api/v2/deliveries/approve', {
    method: 'POST', body: JSON.stringify(snapshot),
  });
}

async function apiRequest<T = unknown>(path: string, init?: RequestInit, timeoutMs = 30_000): Promise<T> {
  const controller = new AbortController();
  const id = setTimeout(() => controller.abort(), timeoutMs);

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(init?.headers as Record<string, string>),
  };

  // Let browser set Content-Type for FormData (multipart boundary)
  if (init?.body instanceof FormData) {
    delete headers['Content-Type'];
  }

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
        if (typeof body?.detail === 'string') {
          msg = body.detail;
        } else if (Array.isArray(body?.detail)) {
          // FastAPI 422 validation errors array
          msg = body.detail.map((d: any) => `${d.loc?.slice(1)?.join('.') || 'field'}: ${d.msg}`).join('; ');
        } else {
          msg = JSON.stringify(sanitizeForLog(body));
        }
      } catch {
        msg += ` (non-JSON response)`;
      }
      throw new Error(msg);
    }

    try {
      return await res.json();
    } catch {
      throw new Error(`Non-JSON response from ${path}`);
    }
  } finally {
    clearTimeout(id);
  }
}

/** Strip known sensitive keys before logging error bodies. */
function sanitizeForLog(obj: unknown): unknown {
  if (!obj || typeof obj !== 'object') return obj;
  const SENSITIVE = new Set(['api_key', 'apiKey', 'sessionid', 'cookies', 'token', 'password', 'secret']);
  if (Array.isArray(obj)) return obj.map(sanitizeForLog);
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj as Record<string, unknown>)) {
    if (SENSITIVE.has(k)) { out[k] = '***'; continue; }
    out[k] = v;
  }
  return out;
}

/**
 * v2 endpoint wrapper: unwrap ApiResponse envelope {data: T, meta, error} → T.
 * v1 (legacy) and array endpoints use regular apiRequest + unwrapArray.
 */
async function v2Request<T = unknown>(path: string, init?: RequestInit, timeoutMs = 30_000): Promise<T> {
  const res = await apiRequest(path, init, timeoutMs) as any;
  return (res?.data ?? res) as T;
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

interface CreateJobResponse {
  job_id: string;
}

function getJobs(params?: GetJobsParams): Promise<Job[]> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set('status', params.status);
  if (params?.page != null && params?.page_size != null) {
    sp.set('offset', String((params.page - 1) * params.page_size));
    sp.set('limit', String(params.page_size));
  }
  const qs = sp.toString();
  return apiRequest(`/api/v2/jobs${qs ? '?' + qs : ''}`).then(r => unwrapArray(r, 'items') as Job[]);
}

export interface JobCounts {
  total: number;
  running: number;
  uploading: number;
  uploaded: number;
  completed: number;
  ready_for_upload: number;
  failed: number;
  error: number;
  upload_failed: number;
  cancelled: number;
}

async function getJobTotal(status?: string): Promise<number> {
  const sp = new URLSearchParams({ limit: '1' });
  if (status) sp.set('status', status);
  const res = await v2Request<{ total?: number }>(`/api/v2/jobs?${sp.toString()}`);
  return typeof res?.total === 'number' ? res.total : 0;
}

async function getJobCounts(): Promise<JobCounts> {
  const [total, running, uploading, uploaded, completed, ready_for_upload, failed, error, upload_failed, cancelled] =
    await Promise.all([
      getJobTotal(),
      getJobTotal('running'),
      getJobTotal('uploading'),
      getJobTotal('uploaded'),
      getJobTotal('completed'),
      getJobTotal('ready_for_upload'),
      getJobTotal('failed'),
      getJobTotal('error'),
      getJobTotal('upload_failed'),
      getJobTotal('cancelled'),
    ]);
  return { total, running, uploading, uploaded, completed, ready_for_upload, failed, error, upload_failed, cancelled };
}

function getWorkerDetail(name: string): Promise<unknown> {
  return v2Request(`/api/v2/workers/${name}`);
}

function getJobDetail(jobId: string): Promise<JobDetailResponse> {
  return v2Request<JobDetailResponse>(`/api/v2/jobs/${jobId}`);
}

function workerLabel(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim() : undefined;
}

function normalizeWorkerInfo(raw: any): WorkerInfo {
  const status = raw?.desired_state ?? raw?.status ?? 'stopped';
  const running = typeof raw?.running === 'number'
    ? raw.running
    : typeof raw?.actual_scale === 'number'
    ? raw.actual_scale
    : Array.isArray(raw?.instances)
    ? raw.instances.length
    : 0;
  const expected = typeof raw?.expected === 'number'
    ? raw.expected
    : typeof raw?.desired_scale === 'number'
    ? raw.desired_scale
    : (status === 'running' ? running : 0);

  return {
    name: raw?.name ?? raw?.worker_id ?? '',
    current_job_id: workerLabel(raw?.current_job_id) ?? workerLabel(raw?.job_id),
    stage: workerLabel(raw?.stage) ?? workerLabel(raw?.current_stage),
    assignments: Array.isArray(raw?.assignments) ? raw.assignments.flatMap((item: any) => {
      const task_id = Number.isSafeInteger(item?.task_id) ? item.task_id : workerLabel(item?.task_id);
      const job_id = workerLabel(item?.job_id);
      const stage = workerLabel(item?.stage);
      return task_id != null && job_id && stage ? [{ task_id, job_id, stage }] : [];
    }) : undefined,
    status,
    activity_status: raw?.activity_status ?? (running > 0 ? 'active' : 'idle'),
    running,
    expected,
    heartbeat_age_sec: raw?.heartbeat_age_sec ?? undefined,
    admission: raw?.admission ?? undefined,
    active_leases: raw?.active_leases ?? undefined,
    queue_size: raw?.queue_size ?? undefined,
    processed: raw?.processed ?? 0,
    active_instances: raw?.actual_scale ?? raw?.active_instances ?? (Array.isArray(raw?.instances) ? raw.instances.length : 0),
    stale_instances: raw?.stale_instances ?? 0,
  };
}

export async function getWorkerInventory() {
  const data = await v2Request<{ control_mode?: string; health?: WorkerHealth }>('/api/v2/workers');
  const workers = unwrapArray(data, 'workers', 'items').map(normalizeWorkerInfo);
  return { workers, health: data.control_mode === 'drain' ? data.health : undefined };
}

async function getWorkers(): Promise<WorkerInfo[]> {
  return (await getWorkerInventory()).workers;
}

function createJob(payload: unknown): Promise<CreateJobResponse> {
  return v2Request<CreateJobResponse>('/api/v2/jobs', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

function cancelJob(jobId: string): Promise<unknown> {
  return v2Request(`/api/v2/jobs/${jobId}/cancel`, { method: 'POST' });
}

function deleteJob(jobId: string): Promise<void> {
  return v2Request<void>(`/api/v2/jobs/${jobId}`, { method: 'DELETE' });
}

/* ---- System ---- */

function getSystemStatus(): Promise<unknown> {
  return v2Request('/api/v2/system/status');
}

function getHardwareMetrics(): Promise<any> {
  return apiRequest('/api/hardware/metrics').then(r => (r as any)?.data);
}

interface GetLogsParams {
  since?: string;
  level?: string;
  limit?: number;
  worker?: string;
  job_id?: string;
}

function getLogs(params?: GetLogsParams): Promise<LogEntry[]> {
  const sp = new URLSearchParams();
  if (params?.limit) sp.set('limit', String(params.limit));
  // Backend only supports limit/offset; frontend-side filtering for level, worker, job_id
  const qs = sp.toString();
  return apiRequest(`/api/v2/system/logs${qs ? '?' + qs : ''}`).then(r => {
    const items = unwrapArray(r, 'data', 'logs', 'entries') as LogEntry[];
    return items.filter(item => {
      if (params?.level && item.level !== params.level) return false;
      if (params?.worker && (item as any).actor !== params.worker) return false;
      if (params?.job_id && item.message?.includes(params.job_id)) return false;
      return true;
    });
  });
}

function getSettings(): Promise<unknown> {
  return v2Request('/api/v2/settings');
}

function saveSettings(settings: unknown, reason: string): Promise<unknown> {
  return v2Request('/api/v2/settings/activate', {
    method: 'POST',
    body: JSON.stringify({ settings, actor: "admin_ui", reason }),
  });
}

async function testTranslationTier(tier: TranslationTierConfig): Promise<TierTestResult> {
  const response = await apiRequest('/api/settings/test-tier', {
    method: 'POST',
    body: JSON.stringify({ tier }),
  });
  const data = (response as Record<string, unknown>)?.data ?? response;
  const dataObj = data as Record<string, unknown>;
  return {
    success: Boolean((response as Record<string, unknown>)?.success ?? dataObj?.success),
    provider: (dataObj?.provider as string) ?? tier.provider,
    model: (dataObj?.model as string) ?? tier.model ?? '',
    test_kind: dataObj?.test_kind as string | undefined,
    output: dataObj?.output as string | undefined,
    message: ((response as Record<string, unknown>)?.message ?? dataObj?.message) as string | undefined,
    detail: (response as Record<string, unknown>)?.detail ?? dataObj?.detail,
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

function getUploadQueue(params?: QueueParams): Promise<QueueEntry[]> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set('status', params.status);
  if (params?.page) sp.set('page', String(params.page));
  if (params?.platform) sp.set('platform', params.platform);
  if (params?.channel) sp.set('channel', params.channel);
  if (params?.series) sp.set('series', params.series);
  if (params?.search) sp.set('search', params.search);
  const qs = sp.toString();
  return apiRequest(`/api/upload-queue/entries${qs ? '?' + qs : ''}`).then(r => unwrapArray(r, 'entries') as QueueEntry[]);
}

function getVoices(params?: { engine?: string; language?: string }): Promise<VoiceItem[]> {
  const qs = params
    ? '?' + new URLSearchParams(Object.fromEntries(Object.entries(params).filter(([_, v]) => v))).toString()
    : '';
  return apiRequest(`/api/profiles/voices${qs}`).then(r => unwrapArray(r, 'voices') as VoiceItem[]);
}

function getUploadProfiles(): Promise<UploadProfile[]> {
  return apiRequest('/api/profiles/browser?type=upload').then(r => unwrapArray(r, 'upload_profiles', 'profiles') as UploadProfile[]);
}

function getLanguages(): Promise<Record<string, string>> {
  return apiRequest('/api/profiles/languages').then(r => {
    const data = (r as Record<string, unknown>)?.data ?? r;
    return typeof data === 'object' ? (data as Record<string, string>) : {};
  });
}

/* ---- Worker control ---- */

function startWorker(name: string): Promise<unknown> {
  return v2Request(`/api/v2/workers/${name}/start`, { method: 'POST' });
}

function stopWorker(name: string): Promise<unknown> {
  return v2Request(`/api/v2/workers/${name}/stop`, { method: 'POST' });
}

/** No single restart route exists — stop then start. */
async function restartWorker(name: string): Promise<void> {
  await stopWorker(name);
  // Poll for stopped state before starting
  for (let i = 0; i < 10; i++) {
    const detail = await getWorkerDetail(name) as any;
    if (detail?.desired_state === 'stopped' || detail?.instances?.length === 0) break;
    await new Promise(r => setTimeout(r, 500));
  }
  await startWorker(name);
}

export interface SchedulerStatus {
  stt_profile?: string;
  discovery?: {
    status: 'fresh' | 'stale' | 'error' | 'stopped' | 'unknown';
    heartbeat_age_sec: number | null; last_success_at_ms: number | null;
    scanned: number | null; jobs_created: number | null;
  };
  profile_backlog?: Array<{
    stage: string; stt_profile: string | null; eligible_count: number; oldest_due_age_sec: number;
    matching_online: number; matching_admitted: number; unknown_profile: number;
  }>;
  pool_profile?: string; pool_node_id?: string; autoscale?: boolean;
  controllable_roles?: string[];
  pool_bounds?: Record<string, [number, number, number]>;
  pool_stages?: Record<string, string[]>;
  queues: { stage: string; runnable: number; pending: number; leased: number }[];
  workers: { worker_id: string; node_id: string; stages: string[]; online: boolean; last_seen_ms: number; leased: number; admission?: WorkerAdmission | null }[];
  nodes: { node_id: string; online: boolean; total_cpu_millis: number; total_ram_mb: number; free_disk_mb: number; disk_reported: boolean; min_disk_headroom_mb: number }[];
  slots: { node_id: string; device_id: string; gpu_index: number; slot_kind: string; total: number; busy: number; quarantined: number }[];
  scale: { node_id: string; stage: string; desired: number; revision: number }[];
  active_jobs: number; max_active_jobs: number; low_disk: boolean; draining: boolean;
  tts_throttled: boolean; overlay_full: boolean; free_disk_mb: number | null; min_disk_headroom_mb: number;
}

export function getSchedulerStatus(profile: string, node: string) {
  const params = new URLSearchParams({ stt_profile: profile, node_id: node === '*' ? '' : node });
  return apiRequest<SchedulerStatus>('/api/scheduler/status?' + params, undefined, 8000);
}

export function setSchedulerScale(node_id: string, stage: string, desired: number) {
  return apiRequest<{ revision: number }>('/api/scheduler/scale', {
    method: 'PUT', body: JSON.stringify({ node_id, stage, desired }),
  });
}

function scaleWorker(name: string, count: number): Promise<unknown> {
  return v2Request(`/api/v2/workers/${name}/scale`, {
    method: 'POST',
    body: JSON.stringify({ desired_scale: count }),
  });
}

function mutateAllWorkers(action: 'start' | 'stop' | 'restart' | 'drain' | 'resume'): Promise<unknown> {
  return v2Request(`/api/v2/system/control/${action}`, { method: 'POST' });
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
  } catch (e) {
    console.warn("toVietnamTime: failed to format date:", e);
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

function getJobAudit(jobId: string): Promise<AuditRecord[]> {
  return v2Request<AuditRecord[]>(`/api/v2/jobs/${jobId}/audit`);
}

function retryJob(jobId: string, reason?: string): Promise<unknown> {
  return v2Request(`/api/v2/jobs/${jobId}/retry`, {
    method: 'POST',
    body: JSON.stringify({ reason }),
  });
}

function retryJobStage(jobId: string, stage: string, language?: string, chunkIndex?: number, segmentIndex?: number, reason?: string): Promise<unknown> {
  return v2Request(`/api/v2/jobs/${jobId}/retry`, {
    method: 'POST',
    body: JSON.stringify({
      stage,
      language,
      chunk_index: chunkIndex,
      segment_index: segmentIndex,
      reason,
    }),
  });
}

function updateJob(jobId: string, updates: Record<string, unknown>): Promise<unknown> {
  return v2Request(`/api/v2/jobs/${jobId}`, {
    method: 'PATCH',
    body: JSON.stringify(updates),
  });
}

/* ---- Playlists ---- */

function getPlaylists(): Promise<PlaylistItem[]> {
  return v2Request('/api/v2/playlists').then(r => unwrapArray(r, 'playlists') as PlaylistItem[]);
}

function getPlaylistVideos(playlistId: string): Promise<unknown[]> {
  return v2Request(`/api/v2/playlists/${playlistId}/videos?limit=1000`).then(r => unwrapArray(r, 'videos') as unknown[]);
}

function updatePlaylist(id: string, patch: Record<string, unknown>): Promise<unknown> {
  return v2Request(`/api/v2/playlists/${id}`, { method: 'PATCH', body: JSON.stringify(patch) });
}

function rescanPlaylist(id: string): Promise<unknown> {
  return v2Request(`/api/v2/playlists/${id}/rescan`, { method: 'POST' });
}

function deletePlaylist(id: string): Promise<void> {
  return v2Request(`/api/v2/playlists/${id}`, { method: 'DELETE' }) as Promise<void>;
}

function reorderPlaylistVideos(id: string, videoIds: string[]): Promise<unknown> {
  return v2Request(`/api/v2/playlists/${id}/reorder`, {
    method: 'POST',
    body: JSON.stringify({ video_ids: videoIds }),
  });
}

function removePlaylistVideo(playlistId: string, videoId: string): Promise<void> {
  return v2Request(`/api/v2/playlists/${playlistId}/videos/${videoId}`, { method: 'DELETE' }) as Promise<void>;
}

function createPlaylist(payload: Record<string, unknown>): Promise<unknown> {
  return v2Request('/api/v2/playlists', { method: 'POST', body: JSON.stringify(payload) });
}

/* ---- Short Films ---- */

function getShortFilms(): Promise<ShortFilmItem[]> {
  return apiRequest('/api/v2/short-films').then(r => unwrapArray(r, 'data') as ShortFilmItem[]);
}

function createShortFilm(payload: string | (({ url: string } | { urls: string[] }) & { name?: string; intro_trim_seconds?: number; [key: string]: unknown })): Promise<unknown> {
  const body = typeof payload === 'string' ? { url: payload } : payload;
  return apiRequest('/api/v2/short-films', {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

function deleteShortFilm(id: string): Promise<void> {
  return apiRequest(`/api/v2/short-films/${id}`, { method: 'DELETE' }) as Promise<void>;
}

/* ---- Browser Profiles ---- */

function getBrowserProfiles(type?: string): Promise<BrowserProfile[]> {
  const qs = type ? `?type=${encodeURIComponent(type)}` : '';
  return apiRequest(`/api/profiles/browser${qs}`).then(r => unwrapArray(r, 'upload_profiles', 'profiles') as BrowserProfile[]);
}

export interface TikTokContact {
  account_email: string;
  account_mobile: string;
  account_handle: string;
}

function getTikTokContact(profileId: string, refresh = false): Promise<TikTokContact> {
  const qs = refresh ? '?refresh=true' : '';
  return apiRequest(`/api/profiles/browser/${encodeURIComponent(profileId)}/contact${qs}`) as Promise<TikTokContact>;
}

function createBrowserProfile(payload: Record<string, unknown>): Promise<unknown> {
  return apiRequest('/api/profiles/browser', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

function updateBrowserProfile(id: string, payload: Record<string, unknown>): Promise<unknown> {
  return apiRequest(`/api/profiles/browser/${id}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

function deleteBrowserProfile(id: string): Promise<void> {
  return apiRequest(`/api/profiles/browser/${id}`, { method: 'DELETE' }) as Promise<void>;
}

function openBrowserProfile(id: string): Promise<unknown> {
  return apiRequest(`/api/profiles/browser/${id}/open`, { method: 'POST' });
}

function loginFacebookProfile(id: string): Promise<unknown> {
  return apiRequest(`/api/profiles/browser/${id}/facebook-login`, { method: 'POST' });
}

function checkFacebookReadiness(id: string): Promise<{ logged_in: boolean; status: string }> {
  return apiRequest(`/api/profiles/browser/${id}/facebook-readiness`, { method: 'POST' }).then(
    r => {
      const data = (r as Record<string, unknown>)?.data as Record<string, unknown> | undefined;
      return {
        logged_in: !!data?.logged_in,
        status: String(data?.status ?? ''),
      };
    },
  );
}

function scanFacebookPages(id: string): Promise<{ pages: FacebookPageCandidate[] }> {
  return apiRequest(`/api/profiles/browser/${id}/facebook-pages/scan`, { method: 'POST' }).then(
    r => {
      const data = (r as Record<string, unknown>)?.data as Record<string, unknown> | undefined;
      return { pages: ((data?.pages ?? []) as FacebookPageCandidate[]) ?? [] };
    },
  );
}

function saveFacebookPages(id: string, pages: FacebookPageCandidate[]): Promise<unknown> {
  return apiRequest(`/api/profiles/browser/${id}/facebook-pages/save`, {
    method: 'POST',
    body: JSON.stringify({ pages }),
  });
}

/* ---- Metrics & Settings ---- */

function getMetrics(): Promise<unknown> {
  return apiRequest('/metrics');
}

function getSettingsHistory(limit?: number): Promise<SettingsHistoryItem[]> {
  const qs = limit ? `?limit=${limit}` : '';
  return apiRequest(`/api/v2/settings/history${qs}`).then(r => unwrapArray(r, 'items') as SettingsHistoryItem[]);
}

function rollbackSettings(versionId?: string): Promise<unknown> {
  return v2Request('/api/v2/settings/rollback', {
    method: 'POST',
    body: versionId ? JSON.stringify({ target_version_id: versionId, version_id: versionId }) : undefined,
  });
}

/* ---- Upload Queue Management ---- */

function getQueueStats(): Promise<QueueStats> {
  return apiRequest('/api/upload-queue/stats').then(r => {
    const obj = r as Record<string, unknown>;
    const data = obj.data as Record<string, unknown> | undefined;
    const totals = (data?.totals ?? obj) as Record<string, unknown>;
    // Map backend keys (queued, uploaded, error) to display keys (pending, done, failed)
    const keyMap: Record<string, string> = {
      queued: 'pending', uploaded: 'done', error: 'failed',
    };
    const normalized: Record<string, number> = {};
    for (const [k, v] of Object.entries(totals)) {
      const mapped = keyMap[k] ?? k;
      normalized[mapped] = Number(v) || 0;
    }
    return normalized as unknown as QueueStats;
  });
}

function retryUpload(channelId: string, jobId: string): Promise<unknown> {
  return apiRequest(`/api/upload-queue/retry/${channelId}/${jobId}`, { method: 'POST' });
}

function uploadNow(channelId: string, jobId: string): Promise<unknown> {
  return apiRequest(`/api/upload-queue/upload-now/${channelId}/${jobId}`, { method: 'POST' });
}

function cancelUpload(channelId: string, jobId: string): Promise<void> {
  return apiRequest(`/api/upload-queue/cancel/${channelId}/${jobId}`, { method: 'DELETE' }) as Promise<void>;
}

function deleteUpload(channelId: string, jobId: string): Promise<void> {
  return apiRequest(`/api/upload-queue/delete/${channelId}/${jobId}`, { method: 'DELETE' }) as Promise<void>;
}

function requeueUpload(jobId: string, channelIds: string[]): Promise<unknown> {
  return apiRequest('/api/upload-queue/requeue', {
    method: 'POST',
    body: JSON.stringify({ job_id: jobId, channel_ids: channelIds }),
  });
}

function openUploadVideo(channelId: string, jobId: string): void {
  window.open(`/api/upload-queue/open/${encodeURIComponent(channelId)}/${encodeURIComponent(jobId)}`, '_blank');
}

/**
 * Standardized settings envelope unwrap. Backend returns {settings: {...}, version: {...}}
 * but some older responses nest it differently. Handles all known shapes.
 */
function unwrapSettingsResponse(raw: any): any {
  if (raw?.data?.settings) return raw.data.settings;
  if (raw?.settings) return raw.settings;
  if (raw?.data && typeof raw.data === 'object') return raw.data;
  return raw;
}

/* ---- Hunter ---- */

export interface HunterChannel {
  id: string;
  name: string;
  platform: string;
}

export interface HunterFilterReport {
  total_episodes?: number;
  accepted_episodes?: number[];
  excluded_episodes?: number[];
  review_episodes?: number[];
  updated_at?: string;
}

export interface HunterItem {
  bvid: string;
  title: string;
  title_vi: string;
  duration: number;
  category: string;
  video_type: string;
  era: string;
  status: string;
  selected_mode: string;
  viral_score: number;
  created_at: string;
  reviewed_at: string;
  desc_sample: string;
  target_channels: string[];
  channels: HunterChannel[];
  filter_report: HunterFilterReport | null;
  contact_sheet_url: string | null;
}

export interface HunterItemsResponse {
  items: HunterItem[];
  total: number;
  counts: Record<string, number>;
  status: string;
  limit: number;
  offset: number;
}

function getHunterItems(params?: { status?: string; q?: string; limit?: number; offset?: number }): Promise<HunterItemsResponse> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set('status', params.status);
  if (params?.q) sp.set('q', params.q);
  if (params?.limit != null) sp.set('limit', String(params.limit));
  if (params?.offset != null) sp.set('offset', String(params.offset));
  const qs = sp.toString();
  return v2Request(`/api/v2/hunter/items${qs ? '?' + qs : ''}`);
}

export type HunterAction = 'vd' | 'sf' | 'pl' | 'reject' | 'filter';

interface HunterActionReceipt {
  id: string;
  state: 'running' | 'done' | 'failed';
  result?: HunterFilterReport & { status?: string; contact_sheet_url?: string };
  error?: string;
}

function startHunterAction(bvid: string, action: HunterAction): Promise<HunterActionReceipt> {
  return v2Request('/api/v2/hunter/actions', {
    method: 'POST',
    body: JSON.stringify({ bvid, action }),
  });
}

function getHunterAction(id: string): Promise<HunterActionReceipt> {
  return v2Request(`/api/v2/hunter/actions/${encodeURIComponent(id)}`, { cache: 'no-store' });
}

function getHunterCovers(bvids: string[]): Promise<{ covers: Record<string, string | null> }> {
  return v2Request('/api/v2/hunter/covers', {
    method: 'POST',
    body: JSON.stringify({ bvids }),
  }, 30_000);
}

async function fetchHunterSheetBlobUrl(sheetPath: string): Promise<string> {
  const headers: Record<string, string> = {};
  const apiKey = getApiKey();
  if (apiKey) headers['X-API-Key'] = apiKey;
  const res = await fetch(`${API_BASE_URL}${sheetPath}`, { headers });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return URL.createObjectURL(await res.blob());
}

export {
  API_BASE_URL,
  apiRequest,
  getApiKey,
  setApiKey,
  getJobs,
  getJobCounts,
  getJobDetail,
  getWorkers,
  normalizeWorkerInfo,
  createJob,
  cancelJob,
  deleteJob,
  getSystemStatus,
  getHardwareMetrics,
  getLogs,
  getSettings,
  saveSettings,
  testTranslationTier,
  getUploadQueue,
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
  retryJob,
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
  getTikTokContact,
  createBrowserProfile,
  updateBrowserProfile,
  deleteBrowserProfile,
  openBrowserProfile,
  loginFacebookProfile,
  checkFacebookReadiness,
  scanFacebookPages,
  saveFacebookPages,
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
  unwrapSettingsResponse,
  getHunterItems,
  startHunterAction,
  getHunterAction,
  getHunterCovers,
  fetchHunterSheetBlobUrl,
};

export interface RetryState {
  job_state?: string; remaining_blockers?: number; blocked_reason?: string | null;
}
export interface ReviewTask extends RetryState {
  task_id: number; job_id: string; stage: string; status: string; retry_count: number;
  error_class?: string | null; reason?: string; wait_kind?: 'capacity' | 'retry' | null; delay_elapsed?: boolean | null;
  last_error_code: string | null; run_after: string | null; can_retry: boolean;
  blocked_reason: string | null; revision: string;
}
export interface MaintenanceReview {
  stages: { stage: string; failed: number; dead_letter: number; retrying: number; capacity_waiting?: number; actionable: number }[];
  tasks: ReviewTask[];
}
export async function getMaintenance() {
  const result = await v2Request<MaintenanceReview>('/api/v2/maintenance', { cache: 'no-store' }, 8000);
  if (!Array.isArray(result?.tasks) || !Array.isArray(result.stages)) throw new Error('Maintenance unavailable');
  return result;
}
export function planRetry({ task_id, revision }: ReviewTask, delay_seconds: number) {
  return v2Request<RetryState & { scheduled: boolean; task_id: number; run_after: string; delay_seconds?: number; requested_delay_seconds?: number }>('/api/v2/maintenance/retry', {
    method: 'POST', body: JSON.stringify({ task_id, revision, delay_seconds }),
  });
}
