import { useEffect, useState } from 'react';
import { approveDraft, manualDraftPolicy, reviewDrafts } from '../lib/api';
import { accountLabel, approvalSnapshot, confirmDraft } from '../lib/manualDrafts';
import type { Draft, DraftPolicy } from '../lib/manualDrafts';
import type { UploadProfile } from '../lib/types';

const button = 'rounded-lg border border-border px-3 py-1.5 font-medium hover:bg-surface-muted disabled:opacity-50';

export function ManualDrafts({ profiles }: { profiles: UploadProfile[] }) {
  const [selected, select] = useState('');
  const targets = profiles.filter(p => p.id && ['youtube', 'facebook', 'tiktok'].includes(p.platform ?? ''));
  const profile = targets.find(p => p.id === selected);
  return <details className="max-h-[45vh] overflow-auto rounded-xl border border-border bg-surface p-3 text-xs text-content">
    <summary className="cursor-pointer font-semibold">Duyệt đăng thủ công</summary>
    <div className="mt-3 space-y-2">
      <p>Chọn tài khoản để tạo bản nháp cho video hoàn tất từ nay. Tắt tạo nháp vẫn giữ các mục đã có.</p>
      <select aria-label="Tài khoản đăng" className="max-w-full rounded-lg border border-border bg-surface p-2"
        value={profile?.id ?? ''} onChange={event => select(event.target.value)}>
        <option value="">{targets.length ? 'Chọn tài khoản đăng' : 'Chưa có tài khoản đăng'}</option>
        {targets.map(p => <option key={p.id} value={p.id}>{accountLabel(p)}</option>)}
      </select>
      {profile && <DraftList key={accountLabel(profile)} profile={profile} />}
    </div>
  </details>;
}

function DraftList({ profile }: { profile: UploadProfile }) {
  const [policy, setPolicy] = useState<DraftPolicy>();
  const [rows, setRows] = useState<Draft[]>([]);
  const [limited, setLimited] = useState(false);
  const [busy, setBusy] = useState(true);
  const [message, setMessage] = useState('');
  const [refresh, reload] = useState(0);
  useEffect(() => {
    let active = true;
    setBusy(true);
    setMessage('Đang tải…');
    setPolicy(undefined);
    setRows([]);
    setLimited(false);
    Promise.all([manualDraftPolicy(profile.id), reviewDrafts()]).then(([settings, review]) => {
      if (!active) return;
      if (settings.profile_id !== profile.id || typeof settings.auto_publish_enabled !== 'boolean' ||
          typeof settings.delivery_plan_enabled !== 'boolean') throw new Error();
      setRows(review.items.filter(d => d.profile_id === profile.id));
      setLimited(review.items.length >= review.limit);
      setPolicy(settings);
      setMessage('');
    }).catch(() => {
      if (active) setMessage('Không tải được bản nháp. Kiểm tra quyền vận hành và thử lại.');
    }).finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, [profile.id, refresh]);

  async function toggle() {
    if (busy || !policy || policy.auto_publish_enabled) return;
    setBusy(true);
    try {
      const updated = await manualDraftPolicy(profile.id, !policy.delivery_plan_enabled);
      if (updated.profile_id !== profile.id || updated.auto_publish_enabled !== false ||
          updated.delivery_plan_enabled !== !policy.delivery_plan_enabled) throw new Error();
      setPolicy(updated);
      setMessage('Đã lưu cài đặt cho video mới.');
    } catch {
      setPolicy(undefined);
      setMessage('Chưa xác nhận được cài đặt. Hãy tải lại.');
    } finally { setBusy(false); }
  }

  async function approve(d: Draft) {
    if (busy || !policy || policy.auto_publish_enabled) return;
    const snapshot = confirmDraft(d, profile, message => window.confirm(message));
    if (!snapshot) return;
    setBusy(true);
    try {
      const result = await approveDraft(snapshot);
      if (result.delivery_id !== d.delivery_id) throw new Error();
      setRows(items => items.filter(row => row.delivery_id !== d.delivery_id));
      const status = result.replayed ? 'Đã duyệt trước đó.' : result.state === 'blocked'
        ? 'Đã duyệt, đang chờ tập trước.' : 'Đã duyệt, đang chờ xử lý.';
      setMessage(d.job_id + ' · ' + status);
    } catch {
      setPolicy(undefined);
      setMessage('Chưa xác nhận được kết quả. Tải lại và kiểm tra trạng thái trước khi duyệt tiếp.');
    } finally { setBusy(false); }
  }

  return <div className="space-y-2">
    <div className="flex flex-wrap items-center gap-3">
      {policy && (policy.auto_publish_enabled ? <span>Tài khoản đang bật đăng tự động.</span> :
        <label className="flex items-center gap-2"><input type="checkbox" checked={policy.delivery_plan_enabled}
          disabled={busy} onChange={toggle} />Tạo bản nháp mới để duyệt</label>)}
      <button type="button" className={button} disabled={busy} onClick={() => reload(n => n + 1)}>Tải lại</button>
      <span role="status">{message}</span>
    </div>
    {limited && <p>Chỉ hiển thị trong phạm vi 500 bản nháp đầu tiên của tất cả tài khoản.</p>}
    {policy && !rows.length && <p>Chưa thấy bản nháp chờ duyệt.</p>}
    {rows.map(d => <article key={d.delivery_id} className="space-y-1 break-all border-t border-border pt-2">
      <strong>{d.title || 'Thiếu tiêu đề'}</strong>
      <p>{accountLabel(profile)} · Công việc {d.job_id} · Bản {d.final_revision}</p>
      <p className="font-mono">{d.final_artifact_key} · SHA-256 {d.sha256 || 'chưa có'}</p>
      {approvalSnapshot(d, profile) ? <button type="button" disabled={busy || !policy || policy.auto_publish_enabled}
        className={button + ' text-primary'} onClick={() => approve(d)}>Duyệt để đăng…</button>
        : <p>Thiếu thông tin hoặc đích đăng không khớp. Chưa thể duyệt.</p>}
    </article>)}
  </div>;
}
