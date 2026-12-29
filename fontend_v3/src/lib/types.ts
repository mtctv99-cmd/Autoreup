export interface AuditRecord {
  job_id: string;
  stage: string;
  attempt: number;
  decision: string;
  reason?: string;
  actor?: string;
  ts: string;
  chunk_index?: number;
  segment_index?: number;
  language?: string;
  retry_count?: number;
  error_code?: string;
  error_message?: string;
}

export interface PlaylistItem {
  id: string;
  name?: string;
  title?: string;
  translated_title?: string;
  url?: string;
  platform?: string;
  profile_id?: string;
  channel_id?: string;
  voice_id?: string;
  active?: boolean;
  auto_process?: boolean;
  series_title_reuse?: boolean;
  video_count?: number;
  pending_count?: number;
  created_at?: string;
  last_scan?: string;
}

export interface ShortFilmJob {
  job_id: string;
  episode_number?: number;
  title?: string;
  status?: string;
  download_state?: string;
  watermark_state?: string;
  audio_chunk_state?: string;
  stt_state?: string;
  translate_state?: string;
  tts_state?: string;
  overlay_chunk_state?: string;
  final_concat_state?: string;
  publish_state?: string;
  final_video_path?: string;
  full_series_video_path?: string;
  queued_for_upload?: boolean;
  upload_state?: string;
  upload_error?: string;
  error_code?: string;
  error_message?: string;
  recovery_terminal_reason?: string;
  updated_at?: string;
}

export interface ShortFilmItem {
  id: string;
  url: string;
  name: string;
  status: string;
  voice_id?: string;
  target_channels?: string[];
  progress?: number;
  jobs?: ShortFilmJob[];
  created_at: string;
  updated_at?: string;
}

/* BrowserProfile — canonical definition. Sync with pages/browser-identities/types.ts if changing. */
export interface BrowserProfile {
  id: string;
  name?: string;
  platform?: string;
  type?: string;
  facebook_role?: string;
  fanpage_ready?: boolean;
  parent_profile_id?: string;
  page_id?: string;
  page_name?: string;
  page_url?: string;
  page_target?: string;
  schedule?: { times?: string[]; max_per_day?: number } | null;
  health?: string;
  cookies_valid?: boolean;
  login_required?: boolean;
  last_auth_error?: string;
  last_login?: string;
  group_name?: string;
  channel_name?: string;
  language?: string;
  voice_id?: string;
  separate_vocals?: boolean;
  final_speed?: number;
  final_speed_reference?: "original";
  zoom?: number;
  remove_sub?: boolean;
  remove_watermark?: boolean;
  flip?: boolean;
  tags?: string[];
  notes?: string;
  account_email?: string;
  account_mobile?: string;
  account_handle?: string;
  account_contact_manual?: boolean;
}

export interface FacebookPageCandidate {
  name: string;
  url: string;
  page_id?: string;
  page_name?: string;
  page_target?: string;
  page_url?: string;
}

export interface SettingsHistoryItem {
  version_id: string;
  timestamp: string;
  actor: string;
  reason: string;
  snapshot?: unknown;
}

export interface StatTileData {
  key: string;
  label: string;
  value: string | number;
  hint?: string;
  tone?: string;
  icon?: string;
  feature?: string;
  pulse?: boolean;
}

export interface WorkerInstance {
  worker_id: string;
  status: string;
  current_job?: string;
  heartbeat_age?: number;
  liveness?: string;
}

export interface AIProviderPreset {
  id: string;
  name: string;
  provider_type?: string;
  base_url?: string;
  api_key?: string;
  models?: string[];
}

export interface SystemHealth {
  workers_running: number;
  queue_depth: number;
  uptime?: string;
}

/* ---- existing types below ---- */

export interface PipelineStage {
  name: string;
  state: string;
  scope: 'job' | 'chunk' | 'segment';
}

export interface JobOutput {
  lane: string;
  channel_id?: string | null;
  target_language: string;
  shared_separation?: boolean;
  clean_lane?: string;
  overlay_lane?: string | null;
  tts_lane?: string | null;
  voice_id?: string | null;
  separate_vocals?: boolean;
}

export interface StageProgress {
  stage: string;
  language?: string | null;
  done: number;
  total: number;
  running: number;
  failed: number;
}

export interface Job {
  outputs?: JobOutput[];
  current_stage?: string;
  target_languages?: string[];
  workflow_mode?: string;
  job_id: string;
  status: string;
  source_url?: string;
  title?: string;
  original_title?: string;
  translated_title?: string;
  series_key?: string;
  created_at?: string;
  updated_at?: string;
  job_stage_states?: Record<string, string>;
  stages?: Record<string, string>;
  pipeline_meta?: { stages: PipelineStage[] };
  target_channels?: string[];
  voice_id?: string;
  num_chunks?: string;
  series_title_reuse?: boolean;
}

export interface QualityCheck {
  status: "ok" | "warning" | "not_measured";
  samples?: number;
  suspect?: number;
}

export interface JobDetailResponse extends Job {
  thumbnail_state?: string;
  cost_estimate?: {
    status: "partial" | "unpriced";
    cleanup_gpu_infer_ms: number | null;
    gpu_usd_per_hour: number | null;
    cleanup_gpu_usd: number | null;
    ai_usd: number | null;
  };
  stage_attempts?: { stage: string; language?: string; attempts: number; retries: number; capacity_deferrals?: number; finished_wall_ms: number | null }[];
  lanes?: { language: string; state: string; has_final: boolean }[];
  stage_progress?: StageProgress[];
  cleanup_reports?: {
    stage: string;
    chunk_index: number;
    language?: string | null;
    qa?: (QualityCheck & { drift_ms?: number | null; threshold_ms?: number; audio_ms?: number | null; video_ms?: number | null }) | null;
    cleanup: null | {
      elapsed_ms?: number;
      qa?: QualityCheck & Partial<Record<"subtitle" | "logo" | "blur", QualityCheck>>;
      engine?: string;
      gpu?: string | number | boolean;
      backend?: string;
      frames?: number;
      logo_frames?: number;
      subtitle_frames?: number;
      infer_ms?: number;
      inferences?: number;
      reused_regions?: number;
      fused_fallback?: number | boolean;
    };
  }[];
  output_dir?: string;
  video_path?: string;
  final_video_path?: string;
  pipeline_meta?: { stages: PipelineStage[] };
  recovery_attempts?: number;
  recovery_state?: string;
  view_artifacts?: boolean;
}

export interface WorkerHealth {
  draining_all: boolean;
  pending_tasks: number;
  leased_tasks: number;
  stage_queues: Record<string, { pending: number; leased: number }>;
}

export interface WorkerAdmission {
  observed_at_ms?: number | null;
  state: 'ready' | 'partial' | 'blocked' | 'unknown';
  configured_stages?: string[];
  admitted_stages?: string[];
  reasons?: Record<string, string>;
}

export interface WorkerAssignment {
  task_id: number | string;
  job_id: string;
  stage: string;
}

export interface WorkerInfo {
  assignments?: WorkerAssignment[];
  current_job_id?: string;
  stage?: string;
  admission?: WorkerAdmission | null;
  heartbeat_age_sec?: number;
  active_leases?: number;
  name: string;
  status: string;
  activity_status?: string;
  running: number;
  expected?: number;
  queue_size?: number;
  processed?: number;
  stale_instances?: number;
  active_instances?: number;
}

export interface SystemStats {
  total_jobs?: number;
  running_jobs?: number;
  completed_jobs?: number;
  failed_jobs?: number;
}

export interface QueueStats {
  pending?: number;
  uploading?: number;
  done?: number;
  failed?: number;
  cancelled?: number;
  [key: string]: number | undefined;
}

export interface UploadProfile {
  id: string;
  name?: string;
  channel_name?: string;
  page_name?: string;
  login_required?: boolean;
  cookies_valid?: boolean;
  platform?: string;
  facebook_role?: string;
  fanpage_ready?: boolean;
  schedule?: { times?: string[]; max_per_day?: number } | null;
  language?: string;
  voice_id?: string;
  separate_vocals?: boolean;
}

export interface VoiceItem {
  /** Backend sometimes returns `id`, sometimes `voice_id` — normalize to `voice_id` at read-site. */
  id: string;
  voice_id?: string;
  name?: string;
  language?: string;
  provider?: string;
}

export interface LogEntry {
  timestamp: string;
  level: string;
  message: string;
  worker?: string;
  job_id?: string;
}

export interface TranslationTierConfig {
  provider: string;
  model?: string;
  enabled: boolean;
  base_url?: string;
  api_key?: string;
  provider_id?: number;
  provider_name?: string;
  batch_size?: number;
}

export interface AIProviderConfig {
  id: number;
  name: string;
  provider_type: string;
  base_url?: string;
  api_key?: string;
  cached_models?: string[];
}

export interface QueueEntry {
  job_id?: string;
  title?: string;
  channel_id?: string;
  channel_name?: string;
  platform?: string;
  queue_status?: string;
  status?: string;
  uploading_started_at?: string;
  failed_at?: string;
  last_error?: string;
  upload_error?: string;
  created_at?: string;
  scheduled_time?: string | null;
  uploaded_video_url?: string;
  channel_url?: string;
  translated_title?: string;
  source_url?: string;
  updated_at?: string;
  description?: string;
  series_key?: string;
  tags?: string[];
  hashtags?: string[];
  upload_result?: any;
  video_path?: string;
  thumbnail_path?: string;
  episode_number?: number;
  uploaded_at?: string;
  upload_retry_count?: number | string;
}

export interface TierTestResult {
  success: boolean;
  provider?: string;
  model?: string;
  test_kind?: string;
  output?: string;
  message?: string;
  detail?: any;
}

export interface GpuMetric {
  index: number;
  name: string;
  temp: number;
  util_percent: number;
  memory_used_mb: number;
  memory_total_mb: number;
  power_draw_w: number;
  power_limit_w: number;
}

export interface DiskMetric {
  mount: string;
  label: string;
  percent: number;
  used_gb: number;
  total_gb: number;
}

export interface HardwareMetrics {
  cpu: {
    percent: number;
    temp: number | null;
  };
  ram: {
    percent: number;
    used_gb: number;
    total_gb: number;
  };
  disks?: DiskMetric[];
  disk?: {
    percent: number;
    used_gb: number;
    total_gb: number;
  };
  gpus: GpuMetric[];
}


