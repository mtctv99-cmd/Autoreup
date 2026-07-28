import { apiRequest } from "../../lib/api";
import type { BrowserProfile as CanonicalBrowserProfile } from "../../lib/types";

export type BrowserProfileType = 'upload' | 'system';

export type ScheduleSettings = {
  mode: 'daily' | 'weekly';
  times: string[];
  days: string[];
  max_per_day: number;
};

export type BrowserProfile = CanonicalBrowserProfile & {
  path?: string;
  has_cookies?: boolean;
  schedule?: ScheduleSettings | null;
  page_target?: string | null;
  facebook_role?: 'login' | 'page' | string | null;
  parent_profile_id?: string | null;
  page_id?: string | null;
  page_name?: string | null;
  page_url?: string | null;
  last_used?: string | null;
  tts_profile_id?: number | string | null;
};

export type IdentityEditorTab = 'general' | 'schedule';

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
  const raw = await apiRequest('/api/profiles/browser');
  const data = (raw && typeof raw === 'object' && 'data' in (raw as Record<string, unknown>))
    ? (raw as Record<string, unknown>).data as Record<string, unknown>
    : raw as Record<string, unknown>;
  return {
    upload_profiles: ((data.upload_profiles || []) as BrowserProfile[]).map((item) => ({ ...item, type: 'upload' as const })),
    system_profiles: ((data.system_profiles || []) as BrowserProfile[]).map((item) => ({ ...item, type: 'system' as const })),
  };
}
