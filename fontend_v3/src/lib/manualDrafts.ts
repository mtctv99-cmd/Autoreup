import type { UploadProfile } from './types';

export interface DraftPolicy {
  profile_id: string;
  delivery_plan_enabled: boolean;
  auto_publish_enabled: boolean;
}

export interface Draft {
  delivery_id: number;
  job_id: string;
  destination: string;
  profile_id: string;
  platform: string;
  intent_key: string;
  final_revision: number;
  final_artifact_key: string;
  sha256: string | null;
  title: string | null;
  state: string;
}

export function accountLabel(p: UploadProfile) {
  return [p.platform, p.channel_name || p.page_name || p.name, p.id].filter(Boolean).join(' · ');
}

export function approvalSnapshot(d: Draft, p: UploadProfile) {
  if (d.state !== 'planned' || !p.id || p.id !== d.profile_id || p.id !== d.destination ||
      p.platform !== d.platform || !['youtube', 'facebook', 'tiktok'].includes(d.platform) ||
      !Number.isSafeInteger(d.delivery_id) || d.delivery_id <= 0 ||
      !Number.isSafeInteger(d.final_revision) || d.final_revision < 0 ||
      !d.job_id?.trim() || !d.intent_key?.trim() || !d.final_artifact_key?.trim() ||
      !d.sha256 || !/^[a-f0-9]{64}$/i.test(d.sha256) || !d.title?.trim()) return null;
  const { delivery_id, intent_key, final_revision, final_artifact_key, sha256, title } = d;
  return { delivery_id, intent_key, final_revision, final_artifact_key, sha256, metadata: { title } };
}

export function confirmDraft(d: Draft, p: UploadProfile, ask: (message: string) => boolean) {
  const snapshot = approvalSnapshot(d, p);
  if (!snapshot) return null;
  const prompt = [
    'Xác nhận duyệt? Video có thể được đăng công khai ngay trên nền tảng bên ngoài.',
    accountLabel(p), 'Công việc ' + d.job_id + ' · Bản ' + d.final_revision,
    d.final_artifact_key, 'SHA-256 ' + d.sha256, d.title,
  ].join('\n');
  return ask(prompt) ? snapshot : null;
}
