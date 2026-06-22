import { apiRequest } from "../../lib/api";

export type BrowserProfileType = 'upload' | 'system';

export type ScheduleSettings = {
  mode: 'daily' | 'weekly';
  times: string[];
  days: string[];
  max_per_day: number;
};

export type BrowserProfile = {
  id: string;
  name?: string;
  platform?: string;
  type?: 'upload' | 'system';
  group_name?: string;
  path?: string;
  health?: string;
  has_cookies?: boolean;
  cookies_valid?: boolean;
  channel_name?: string;
  schedule?: ScheduleSettings | null;
  page_target?: string | null;
  facebook_role?: 'login' | 'page' | string | null;
  parent_profile_id?: string | null;
  page_id?: string | null;
  page_name?: string | null;
  page_url?: string | null;
  fanpage_ready?: boolean;
  last_used?: string | null;
  tts_profile_id?: number | string | null;
  language?: string;
};

export type FacebookReadinessResponse = {
  status: string;
  logged_in: boolean;
  page_target_configured?: boolean;
  page_ready: boolean;
  message?: string;
};

export type FacebookPageCandidate = {
  page_id: string;
  page_name: string;
  page_url: string;
  page_target: string;
};

export type FacebookPageScanResponse = {
  status: string;
  message?: string;
  pages: FacebookPageCandidate[];
};

export type IdentityEditorTab = 'general' | 'schedule' | 'publishing' | 'health';

export const weekdayOptions = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

export function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

export function updateSchedule(
  schedule: ScheduleSettings | null | undefined,
  patch: Partial<ScheduleSettings>,
): ScheduleSettings {
  return {
    mode: patch.mode ?? schedule?.mode ?? 'weekly',
    times: patch.times ?? schedule?.times ?? [],
    days: patch.days ?? schedule?.days ?? [],
    max_per_day: patch.max_per_day ?? schedule?.max_per_day ?? 1,
  };
}

export async function fetchBrowserProfiles(): Promise<{
  upload_profiles: BrowserProfile[];
  system_profiles: BrowserProfile[];
}> {
  const raw = await apiRequest<unknown>('/api/profiles/browser');
  const data = (raw && typeof raw === 'object' && 'data' in (raw as Record<string, unknown>))
    ? (raw as Record<string, unknown>).data as Record<string, unknown>
    : raw as Record<string, unknown>;
  return {
    upload_profiles: ((data.upload_profiles || []) as BrowserProfile[]).map((item) => ({ ...item, type: 'upload' as const })),
    system_profiles: ((data.system_profiles || []) as BrowserProfile[]).map((item) => ({ ...item, type: 'system' as const })),
  };
}
