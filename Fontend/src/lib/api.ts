const API_KEY_STORAGE_KEY = 'admin_api_key_session';

function getDefaultApiBaseUrl(): string {
  // In production or when VITE_API_BASE_URL is set, use explicit config
  if (import.meta.env.VITE_API_BASE_URL) {
    return import.meta.env.VITE_API_BASE_URL as string;
  }
  
  // In development with Vite dev server, proxy to same origin by default
  // This avoids hardcoding localhost which fails when accessing from other machines
  if (import.meta.env.DEV) {
    // Use relative URL which will be proxied by Vite
    return '';
  }
  
  // Fallback to explicit localhost only if no other option
  return 'http://localhost:8001';
}

export const API_BASE_URL = getDefaultApiBaseUrl().replace(/\/+$/, '');

/** Get API key from env or sessionStorage. Set VITE_API_KEY in .env or use setApiKey(). */
export function getApiKey(): string | null {
  const fromEnv = import.meta.env.VITE_API_KEY as string | undefined;
  if (fromEnv?.trim()) return fromEnv.trim();
  try {
    const fromStorage = sessionStorage.getItem(API_KEY_STORAGE_KEY);
    return fromStorage?.trim() || null;
  } catch {
    return null;
  }
}

/** Store API key for subsequent requests for this browser session only. */
export function setApiKey(key: string | null): void {
  try {
    if (key?.trim()) {
      sessionStorage.setItem(API_KEY_STORAGE_KEY, key.trim());
    } else {
      sessionStorage.removeItem(API_KEY_STORAGE_KEY);
    }
  } catch {
    /* ignore */
  }
}

type ApiEnvelope<T> = {
  success?: boolean;
  message?: string;
  data?: T;
  detail?: string | { message?: string };
};

type RequestOptions = Omit<RequestInit, 'body' | 'signal'> & {
  body?: BodyInit | object | null;
  signal?: AbortSignal | null;
};

/** Combine multiple AbortSignals — aborts when any fires. */
function anySignal(...signals: AbortSignal[]): AbortSignal {
  const controller = new AbortController();
  const onAbort = () => controller.abort(signals.find((s) => s.aborted)?.reason);
  for (const s of signals) {
    if (s.aborted) { onAbort(); break; }
    s.addEventListener('abort', onAbort, { once: true });
  }
  return controller.signal;
}

function buildUrl(path: string): string {
  if (/^https?:\/\//.test(path)) {
    return path;
  }

  return `${API_BASE_URL}${path.startsWith('/') ? path : `/${path}`}`;
}

export async function apiRequest<T>(path: string, init: RequestOptions = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const apiKey = getApiKey();
  if (apiKey) {
    headers.set('X-API-Key', apiKey);
  }
  const body =
    init.body && typeof init.body === 'object' && !(init.body instanceof FormData)
      ? JSON.stringify(init.body)
      : init.body;

  if (body && !(body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 30000);
  const mergedSignal = init.signal ? anySignal(init.signal, controller.signal) : controller.signal;

  let response: Response;
  try {
    response = await fetch(buildUrl(path), {
      ...init,
      headers,
      body,
      signal: mergedSignal,
    });
  } finally {
    clearTimeout(timeoutId);
  }

  if (response.status === 204) {
    return null as T;
  }

  const contentType = response.headers.get('content-type') || '';
  const payload: ApiEnvelope<T> | null = contentType.includes('application/json')
    ? ((await response.json()) as ApiEnvelope<T>)
    : null;

  if (!response.ok) {
    let detail: string;
    if (typeof payload?.detail === 'string') {
      detail = payload.detail;
    } else if (Array.isArray(payload?.detail)) {
      detail = (payload.detail as Array<Record<string, unknown>>)
        .map((d) => (d.msg as string) || (d.message as string) || JSON.stringify(d))
        .join('; ');
    } else {
      detail = (payload?.detail as Record<string, string> | undefined)?.message
        || payload?.message
        || response.statusText;
    }

    throw new Error(detail || 'Request failed');
  }

  return (payload?.data ?? payload) as T;
}

export function toVietnamTime(value?: string | null): string {
  if (!value) {
    return 'N/A';
  }

  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }

  return new Intl.DateTimeFormat('vi-VN', {
    dateStyle: 'short',
    timeStyle: 'short',
  }).format(date);
}

export type WorkerRuntimeItem = {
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

export type WorkersResponse = {
  workers?: unknown[];
  items?: unknown[];
  data?: {
    items?: unknown[];
  };
};

export function extractWorkerItems(response: WorkersResponse): unknown[] {
  return response.items || response.data?.items || response.workers || [];
}

export function normalizeWorkerItem(raw: unknown): WorkerRuntimeItem {
  const item = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const runningValue = item.running ?? item.actual_scale;
  const instancesValue = item.instances;
  const activityStatus = Array.isArray(instancesValue)
    ? String((instancesValue[0] as Record<string, unknown> | undefined)?.runtime_status || '')
    : String(item.activity_status || '');

  const running = typeof runningValue === 'number'
    ? runningValue
    : runningValue === true
      ? 1
      : 0;

  const instances = typeof instancesValue === 'number'
    ? instancesValue
    : typeof item.actual_scale === 'number'
      ? item.actual_scale
      : Array.isArray(instancesValue)
        ? instancesValue.length
        : typeof runningValue === 'number'
          ? runningValue
          : runningValue === true
            ? 1
            : 0;

  return {
    name: String(item.name || ''),
    status: String(item.status || item.desired_state || (running > 0 ? 'running' : 'stopped')),
    activity_status: activityStatus,
    running,
    instances,
    expected: typeof item.expected === 'number' ? item.expected : typeof item.desired_scale === 'number' ? item.desired_scale : instances,
    queue_size: typeof item.queue_size === 'number' ? item.queue_size : 0,
    processed: typeof item.processed === 'number' ? item.processed : 0,
    stale_instances: typeof item.stale_instances === 'number' ? item.stale_instances : 0,
    active_instances: typeof item.active_instances === 'number' ? item.active_instances : running,
  };
}

export function statusTone(status?: string | null): string {
  switch ((status || '').toLowerCase()) {
    case 'completed':
    case 'done':
    case 'success':
    case 'published':
    case 'active':
    case 'running':
      return 'emerald';
    case 'processing':
    case 'uploading':
    case 'downloading':
    case 'preparing':
      return 'blue';
    case 'pending':
    case 'paused':
    case 'idle':
    case 'stale':
      return 'amber';
    case 'failed':
    case 'error':
    case 'cancelled':
    case 'stopped':
    case 'stopping':
      return 'rose';
    default:
      return 'slate';
  }
}

export function statusClassName(status?: string | null): string {
  // Alpha-based tints so badges adapt to both light and dark themes.
  switch (statusTone(status)) {
    case 'emerald':
      return 'border-emerald-500/25 bg-emerald-500/10 text-emerald-600 dark:text-emerald-300';
    case 'blue':
      return 'border-sky-500/25 bg-sky-500/10 text-sky-600 dark:text-sky-300';
    case 'amber':
      return 'border-amber-500/25 bg-amber-500/10 text-amber-600 dark:text-amber-300';
    case 'rose':
      return 'border-rose-500/25 bg-rose-500/10 text-rose-600 dark:text-rose-300';
    default:
      return 'border-border bg-surface-muted text-content-muted';
  }
}

// ============================================
// LOG API
// ============================================

export type LogEntry = {
  timestamp: string;
  level: 'INFO' | 'WARNING' | 'ERROR' | 'DEBUG' | 'CRITICAL' | string;
  message: string;
  worker?: string;
  worker_id?: string;
  worker_type?: string;
  job_id?: string;
};

export type LogFilters = {
  job_id?: string | null;
  worker_id?: string | null;
  level?: string | null;
  keyword?: string | null;
};

export type LogResponse = {
  logs: LogEntry[];
  count: number;
  filters: LogFilters;
};

export type LogQueryParams = {
  job_id?: string;
  worker_id?: string;
  level?: 'INFO' | 'WARNING' | 'ERROR' | 'DEBUG' | 'CRITICAL';
  keyword?: string;
  limit?: number;
};

/**
 * Get logs from Redis via API.
 * @param params - Query parameters for filtering logs
 * @returns Array of log entries
 */
export async function getLogs(params: LogQueryParams = {}): Promise<LogEntry[]> {
  const searchParams = new URLSearchParams();
  
  if (params.job_id) searchParams.set('job_id', params.job_id);
  if (params.worker_id) searchParams.set('worker_id', params.worker_id);
  if (params.level) searchParams.set('level', params.level);
  if (params.keyword) searchParams.set('keyword', params.keyword);
  if (params.limit) searchParams.set('limit', String(params.limit));
  
  const query = searchParams.toString();
  const url = `/api/v2/system/logs${query ? `?${query}` : ''}`;
  
  const response = await apiRequest<LogResponse>(url);
  return response?.logs || [];
}

/**
 * Get logs for a specific job.
 * @param jobId - The job ID to get logs for
 * @param limit - Max logs to return (default 100)
 */
export async function getJobLogs(jobId: string, limit = 100): Promise<LogEntry[]> {
  return getLogs({ job_id: jobId, limit });
}

/**
 * Get recent error logs.
 * @param limit - Max logs to return (default 50)
 */
export async function getErrorLogs(limit = 50): Promise<LogEntry[]> {
  return getLogs({ level: 'ERROR', limit });
}

/**
 * Search logs by keyword.
 * @param keyword - Keyword to search for
 * @param limit - Max logs to return (default 100)
 */
export async function searchLogs(keyword: string, limit = 100): Promise<LogEntry[]> {
  return getLogs({ keyword, limit });
}

/**
 * Clear all logs from Redis.
 * @param confirm - Must be true to confirm deletion
 */
export async function clearLogs(confirm: boolean = false): Promise<{ deleted_keys: number }> {
  if (!confirm) {
    throw new Error('Must confirm=true to clear logs');
  }
  return apiRequest<{ deleted_keys: number }>('/api/v2/system/logs?confirm=true', {
    method: 'DELETE',
  });
}

/**
 * Get level color for display.
 */
export function logLevelColor(level?: string): string {
  switch (level) {
    case 'E':
      return 'text-rose-300 bg-rose-500/15';
    case 'W':
      return 'text-amber-300 bg-amber-500/15';
    case 'I':
      return 'text-sky-300 bg-sky-500/15';
    case 'D':
      return 'text-zinc-300 bg-zinc-500/20';
    case 'C':
      return 'text-fuchsia-300 bg-fuchsia-500/15';
    default:
      return 'text-zinc-300 bg-zinc-500/20';
  }
}

/**
 * Get level label.
 */
export function logLevelLabel(level?: string): string {
  switch (level) {
    case 'E':
      return 'ERROR';
    case 'W':
      return 'WARN';
    case 'I':
      return 'INFO';
    case 'D':
      return 'DEBUG';
    case 'C':
      return 'CRITICAL';
    default:
      return 'LOG';
  }
}

// ============================================
// JOB DETAIL API
// ============================================

export type JobStageState = {
  name: string;
  state: string;
  scope: 'job' | 'chunk' | 'segment';
  chunk_index?: number;
  segment_index?: number;
};

export type JobDetailResponse = {
  job_id: string;
  status: string;
  source_url: string;
  title?: string;
  created_at?: string;
  updated_at?: string;
  output_dir?: string;
  video_path?: string;
  final_video_path?: string;
  render_profile_id?: string;
  voice_id?: string;
  target_channels?: string[];
  num_chunks?: string;
  remove_vocals?: string;
  stages?: Record<string, string>;
  pipeline_meta?: {
    stages: JobStageState[];
  };
};

export type AuditRecord = {
  timestamp: string;
  job_id: string;
  stage: string;
  status: string;
  actor: string;
  decision?: string;
  message?: string;
  error?: string;
};

export async function getJobDetail(jobId: string): Promise<JobDetailResponse> {
  return apiRequest<JobDetailResponse>(`/api/v2/jobs/${encodeURIComponent(jobId)}`);
}

export async function getJobAudit(jobId: string): Promise<AuditRecord[]> {
  const response = await apiRequest<{ audit?: AuditRecord[] } | AuditRecord[]>(
    `/api/v2/jobs/${encodeURIComponent(jobId)}/audit`
  );
  if (Array.isArray(response)) return response;
  return (response as { audit?: AuditRecord[] }).audit ?? [];
}

export async function retryJobStage(jobId: string, stage: string, itemId: string, chunkIndex?: number, segmentIndex?: number, reason?: string): Promise<unknown> {
  return apiRequest(`/api/v2/jobs/${encodeURIComponent(jobId)}/retry`, {
    method: 'POST',
    body: { stage, item_id: itemId, chunk_index: chunkIndex, segment_index: segmentIndex, reason },
  });
}

export async function cancelJob(jobId: string): Promise<unknown> {
  return apiRequest(`/api/v2/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: 'POST',
  });
}

export async function deleteJob(jobId: string): Promise<unknown> {
  return apiRequest(`/api/v2/jobs/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
  });
}

export async function updateJob(jobId: string, updates: Record<string, unknown>): Promise<JobDetailResponse> {
  return apiRequest<JobDetailResponse>(`/api/v2/jobs/${encodeURIComponent(jobId)}`, {
    method: 'PATCH',
    body: updates,
  });
}

export async function getJobLogsForJob(jobId: string, limit = 100): Promise<LogEntry[]> {
  return getLogs({ job_id: jobId, limit });
}

export async function getSystemStatus(): Promise<Record<string, unknown>> {
  return apiRequest<Record<string, unknown>>('/api/v2/system/status');
}

export async function getSettingsHistory(limit = 20): Promise<Record<string, unknown>> {
  return apiRequest<Record<string, unknown>>(`/api/v2/settings/history?limit=${limit}`);
}

export async function rollbackSettings(targetVersionId?: string): Promise<Record<string, unknown>> {
  return apiRequest<Record<string, unknown>>('/api/v2/settings/rollback', {
    method: 'POST',
    body: targetVersionId ? { target_version_id: targetVersionId } : {},
  });
}
