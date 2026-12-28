import { VocalOption } from "./browser-identities/VocalOption";
import React, { useEffect, useMemo, useState } from 'react';
import { Button, Card, SkeletonPanel } from '../components/ui';
import { ArrowLeft, ExternalLink, Save, Trash2, Globe } from '../lib/icons';
import { useNavigate, useParams } from 'react-router-dom';
import { apiRequest, getLanguages, getVoices, toVietnamTime } from '../lib/api';
import { BrowserIdentityListPage } from './browser-identities/BrowserIdentityListPage';
import {
  clone, fetchBrowserProfiles, updateSchedule,
  type BrowserProfile, type IdentityEditorTab,
} from './browser-identities/types';

export const BrowserIdentityEditorPage: React.FC<{ profileId?: string; onBack?: () => void }> = ({ profileId: propProfileId, onBack }) => {
  const navigate = useNavigate();
  const { profileId: paramProfileId } = useParams<{ profileId: string }>();
  const profileId = propProfileId || paramProfileId;
  const [uploadProfiles, setUploadProfiles] = useState<BrowserProfile[]>([]);
  const [systemProfiles, setSystemProfiles] = useState<BrowserProfile[]>([]);
  const [editingProfile, setEditingProfile] = useState<BrowserProfile | null>(null);
  const [activeTab, setActiveTab] = useState<IdentityEditorTab>('general');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [languages, setLanguages] = useState<Record<string, string>>({});
  const [voices, setVoices] = useState<{ voice_id: string; name: string; provider?: string }[]>([]);
  const [customTagInput, setCustomTagInput] = useState('');

  const PRESET_TAGS = [
    'Hoạt hình 2D/3D',
    'Người đóng',
    'Tranh cát / Đất sét',
    'Truyện tranh động',
    'Tu tiên',
    'Hài hước / Parody',
    'Drama / Tổng tài',
    'Sinh tồn',
    'Giám bảo',
    'Y đạo',
    'Khoa học / Tri thức',
    'Shorts (<3p)',
    'Phim dài (>15p)',
  ];

  const loadProfiles = async () => {
    setLoading(true); setError(null);
    try {
      const browserData = await fetchBrowserProfiles();
      setUploadProfiles(browserData.upload_profiles);
      setSystemProfiles(browserData.system_profiles);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load browser identities');
    } finally { setLoading(false); }
  };

  useEffect(() => {
    loadProfiles();
    getLanguages().then(setLanguages).catch(() => {});
    getVoices().then(r => setVoices(r as any[])).catch(() => {});
  }, [profileId]);

  const selectedProfile = useMemo(() => {
    return [...uploadProfiles, ...systemProfiles].find((p) => p.id === profileId) || null;
  }, [profileId, systemProfiles, uploadProfiles]);

  useEffect(() => {
    if (!selectedProfile) { setEditingProfile(null); return; }
    setEditingProfile(clone(selectedProfile));
  }, [selectedProfile]);

  const saveBrowserProfile = async () => {
    if (!editingProfile?.id) return;
    setSaving(true); setMessage(null); setError(null);
    try {
      await apiRequest(`/api/profiles/browser/${editingProfile.id}`, {
        method: 'PUT',
        body: JSON.stringify({
          name: editingProfile.name,
          channel_name: editingProfile.channel_name || null,
          page_target: editingProfile.page_target || null,
          schedule: editingProfile.schedule || null,
          language: editingProfile.language || 'vi',
          voice_id: editingProfile.voice_id || null,
          separate_vocals: editingProfile.type === 'upload' ? editingProfile.separate_vocals === true : undefined,
          final_speed_reference: "original",
          final_speed: editingProfile.final_speed !== undefined ? Number(editingProfile.final_speed) : null,
          zoom: editingProfile.zoom !== undefined ? Number(editingProfile.zoom) : null,
          remove_sub: editingProfile.remove_sub !== undefined ? Boolean(editingProfile.remove_sub) : true,
          remove_watermark: editingProfile.remove_watermark !== undefined ? Boolean(editingProfile.remove_watermark) : true,
          flip: editingProfile.flip !== undefined ? Boolean(editingProfile.flip) : false,
          tags: editingProfile.tags || [],
          notes: editingProfile.notes || '',
        }),
      });
      setMessage('Saved successfully.');
      await loadProfiles();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to update');
    } finally { setSaving(false); }
  };

  const deleteBrowserProfile = async (id: string) => {
    try {
      await apiRequest(`/api/profiles/browser/${id}`, { method: 'DELETE' });
      if (onBack) onBack(); else navigate('/browser-identities');
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete');
    }
  };

  const openBrowserProfile = async (id: string) => {
    try {
      const res = await apiRequest(`/api/profiles/browser/${id}/open`, { method: 'POST' }) as { message?: string };
      setMessage(res?.message ?? 'Browser opened');
    } catch (openError) {
      setError(openError instanceof Error ? openError.message : 'Failed to open browser');
    }
  };

  const update = (patch: Partial<BrowserProfile>) =>
    setEditingProfile((c) => (c ? { ...c, ...patch } : c));

  const editorTabs: IdentityEditorTab[] = ['general', 'schedule'];

  if (loading) return <SkeletonPanel lines={6} />;

  if (!editingProfile) {
    if (profileId) return (
      <div className="space-y-4">
        <button onClick={() => navigate('/browser-identities')} className="inline-flex items-center gap-2 text-sm text-content-muted hover:text-content">
          <ArrowLeft size={16} /> Back
        </button>
        <Card inset className="flex flex-col items-center gap-3 py-12 text-center">
          <Globe weight="bold" className="h-8 w-8 text-content-subtle" />
          <p className="text-sm text-content-muted">{error || 'Profile not found'}</p>
        </Card>
      </div>
    );
    return <BrowserIdentityListPage />;
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <button onClick={() => (onBack ? onBack() : navigate('/browser-identities'))}
            className="inline-flex items-center gap-1.5 text-xs text-content-muted hover:text-content mb-1">
            <ArrowLeft size={14} /> Back
          </button>
          <h1 className="text-base font-semibold text-content">{editingProfile.name || editingProfile.id}</h1>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" size="sm" onClick={() => openBrowserProfile(editingProfile.id)}>
            <ExternalLink size={14} /> Open
          </Button>
          <Button variant="primary" size="sm" disabled={saving} onClick={saveBrowserProfile}>
            <Save size={14} /> {saving ? 'Saving...' : 'Save'}
          </Button>
          <Button variant="danger" size="sm" onClick={() => deleteBrowserProfile(editingProfile.id)}>
            <Trash2 size={14} /> Delete
          </Button>
        </div>
      </div>

      {error && <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-2.5 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">{error}</div>}
      {message && <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-2.5 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">{message}</div>}

      {/* Tab bar */}
      <div className="flex gap-1 border-b border-border pb-px">
        {editorTabs.map((tab) => (
          <button key={tab} onClick={() => setActiveTab(tab)}
            className={`rounded-t-lg px-4 py-2 text-xs font-medium transition-colors ${
              activeTab === tab ? 'bg-surface text-content shadow-sm ring-1 ring-border' : 'text-content-muted hover:text-content'
            }`}>
            {tab === 'general' ? 'General' : 'Schedule'}
          </button>
        ))}
      </div>

      {/* General tab */}
      {activeTab === 'general' && (
        <div className="space-y-4">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Tên Kênh / Profile Name</label>
              <input value={editingProfile.name || ''} onChange={(e) => update({ name: e.target.value })}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm font-medium" placeholder="Nhập tên hiển thị" />
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Language (Ngôn ngữ dịch)</label>
              <select value={editingProfile.language || 'vi'} onChange={(e) => update({ language: e.target.value })}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm">
                {Object.entries(languages).length === 0
                  ? <option value="vi">Vietnamese</option>
                  : Object.entries(languages).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Default Voice (Giọng đọc)</label>
              <select value={editingProfile.voice_id || ''} onChange={(e) => update({ voice_id: e.target.value || undefined })}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm">
                <option value="">Default (auto)</option>
                {voices.map((v) => (
                  <option key={v.voice_id} value={v.voice_id}>{v.name}{v.provider ? ` (${v.provider})` : ''}</option>
                ))}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Speed (Tốc độ video)</label>
              <input type="number" min={0.5} max={2.0} step={0.05} value={editingProfile.final_speed ?? 1.0}
                onChange={(e) => update({ final_speed: e.target.value === '' ? undefined : Number(e.target.value) })}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm" placeholder="1.0" title="Speed relative to original: 1.0 = original speed, 1.15 = 15% faster. Download slowdown is compensated automatically." />
            </div>
            {editingProfile.type === 'upload' && (
              <VocalOption checked={editingProfile.separate_vocals === true} onChange={value => update({ separate_vocals: value })} />
            )}
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Zoom (Thu phóng khung hình)</label>
              <input type="number" min={0.5} max={3.0} step={0.05} value={editingProfile.zoom ?? 1.0}
                onChange={(e) => update({ zoom: e.target.value === '' ? undefined : Number(e.target.value) })}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm" placeholder="1.3" title="Zoom factor relative to the source frame." />
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Xoá sub &amp; Đè sub dịch</label>
              <label className="flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm text-content cursor-pointer">
                <input
                  type="checkbox"
                  checked={editingProfile.remove_sub ?? true}
                  onChange={(e) => update({ remove_sub: e.target.checked })}
                  className="rounded border-border"
                />
                Bật nhận diện AI xoá sub cũ &amp; chèn sub dịch
              </label>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Xoá Logo / Watermark / Text thừa</label>
              <label className="flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm text-content cursor-pointer">
                <input
                  type="checkbox"
                  checked={editingProfile.remove_watermark ?? true}
                  onChange={(e) => update({ remove_watermark: e.target.checked })}
                  className="rounded border-border"
                />
                Bật nhận diện AI xoá logo &amp; watermark cố định
              </label>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Lật gương video (Flip)</label>
              <label className="flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm text-content cursor-pointer">
                <input
                  type="checkbox"
                  checked={editingProfile.flip ?? false}
                  onChange={(e) => update({ flip: e.target.checked })}
                  className="rounded border-border"
                />
                Lật ngang khung hình (Horizontal Flip)
              </label>
            </div>
          </div>

          {/* Tags / Categories section */}
          <div className="space-y-2 rounded-xl border border-border bg-surface-muted/30 p-4">
            <div className="flex items-center justify-between">
              <label className="text-[11px] font-semibold uppercase text-content">
                Thể loại / Nhãn kênh (Tags)
              </label>
              <span className="text-xs text-content-subtle">
                {(editingProfile.tags || []).length} nhãn đã chọn
              </span>
            </div>

            {/* Quick preset chips */}
            <div className="flex flex-wrap gap-1.5 pt-1">
              {PRESET_TAGS.map((tag) => {
                const isSelected = (editingProfile.tags || []).includes(tag);
                return (
                  <button
                    key={tag}
                    type="button"
                    onClick={() => {
                      const current = editingProfile.tags || [];
                      const next = isSelected
                        ? current.filter((t) => t !== tag)
                        : [...current, tag];
                      update({ tags: next });
                    }}
                    className={`rounded-lg px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer ${
                      isSelected
                        ? 'bg-primary text-primary-foreground font-semibold'
                        : 'bg-surface border border-border text-content-muted hover:border-primary/50 hover:text-content'
                    }`}
                  >
                    {isSelected ? '✓ ' : '+ '}
                    {tag}
                  </button>
                );
              })}
            </div>

            {/* Selected tags badges & custom input */}
            <div className="pt-2">
              <div className="flex flex-wrap items-center gap-1.5 rounded-lg border border-border bg-surface p-2">
                {(editingProfile.tags || []).map((tag) => (
                  <span
                    key={tag}
                    className="inline-flex items-center gap-1 rounded-md bg-primary/10 border border-primary/20 px-2 py-0.5 text-xs font-medium text-primary"
                  >
                    #{tag}
                    <button
                      type="button"
                      onClick={() => {
                        update({
                          tags: (editingProfile.tags || []).filter((t) => t !== tag),
                        });
                      }}
                      className="ml-0.5 hover:text-primary/70 font-semibold"
                    >
                      ×
                    </button>
                  </span>
                ))}
                <input
                  type="text"
                  value={customTagInput}
                  onChange={(e) => setCustomTagInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ',') {
                      e.preventDefault();
                      const val = customTagInput.trim().replace(/^#/, '');
                      if (val && !(editingProfile.tags || []).includes(val)) {
                        update({ tags: [...(editingProfile.tags || []), val] });
                      }
                      setCustomTagInput('');
                    }
                  }}
                  placeholder="Gõ thêm tag khác và nhấn Enter..."
                  className="min-w-[180px] flex-1 bg-transparent px-1 py-0.5 text-xs text-content placeholder:text-content-subtle focus:outline-none"
                />
              </div>
            </div>
          </div>

          {/* Notes section */}
          <div className="space-y-1">
            <label className="text-[11px] font-semibold uppercase text-content">
              Ghi chú riêng cho kênh (Notes)
            </label>
            <textarea
              rows={3}
              value={editingProfile.notes || ''}
              onChange={(e) => update({ notes: e.target.value })}
              placeholder="Ghi chú thêm: mục đích kênh, lưu ý upload, tài khoản liên quan..."
              className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            />
          </div>

          <div className="flex flex-wrap gap-4 text-xs text-content-muted">
            <span>Type: {editingProfile.type || '-'}</span>
            {editingProfile.last_used && <span>Last used: {toVietnamTime(editingProfile.last_used)}</span>}
            <span>Health: {editingProfile.health || 'unknown'}</span>
            <span>Cookies: {editingProfile.cookies_valid ? 'valid' : editingProfile.has_cookies ? 'present' : 'missing'}</span>
          </div>
        </div>
      )}

      {/* Schedule tab */}
      {activeTab === 'schedule' && (
        <div className="space-y-4 max-w-lg">
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Mode</label>
              <select value={editingProfile.schedule?.mode || 'daily'} onChange={(e) =>
                setEditingProfile((c) => c ? { ...c, schedule: updateSchedule(c.schedule, { mode: e.target.value as 'daily' | 'weekly' }) } : c)}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm">
                <option value="daily">Daily</option>
                <option value="weekly">Weekly</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Max / day</label>
              <input type="number" min={1} max={10} value={editingProfile.schedule?.max_per_day ?? 2}
                onChange={(e) => setEditingProfile((c) => c ? { ...c, schedule: updateSchedule(c.schedule, { max_per_day: Number(e.target.value) || 1 }) } : c)}
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm" />
            </div>
          </div>
          <div>
            <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Times</label>
            <div className="space-y-2">
              {(editingProfile.schedule?.times || []).map((t, idx) => (
                <div key={idx} className="flex items-center gap-2">
                  <input type="time" value={t} onChange={(e) => {
                    if (!e.target.value) return;
                    setEditingProfile((c) => {
                      if (!c) return c;
                      const times = [...(c.schedule?.times || [])]; times[idx] = e.target.value;
                      return { ...c, schedule: updateSchedule(c.schedule, { times }) };
                    });
                  }} className="rounded-lg border border-border bg-surface px-3 py-2 text-sm" />
                  <button onClick={() => setEditingProfile((c) => {
                    if (!c) return c;
                    const times = (c.schedule?.times || []).filter((_, i) => i !== idx);
                    return { ...c, schedule: updateSchedule(c.schedule, { times }) };
                  })} className="rounded-lg border border-border px-2 py-1.5 text-xs text-content-muted hover:bg-surface-muted">Remove</button>
                </div>
              ))}
              <button onClick={() => setEditingProfile((c) => {
                if (!c) return c;
                return { ...c, schedule: updateSchedule(c.schedule, { times: [...(c.schedule?.times || []), '12:00'] }) };
              })} className="rounded-lg border border-dashed border-border-strong px-3 py-1.5 text-xs font-medium text-content-muted hover:bg-surface-muted">+ Add time</button>
            </div>
          </div>
          <div>
            <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">Days</label>
            <div className="flex flex-wrap gap-2">
              {['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((day) => {
                const selected = editingProfile.schedule?.days?.includes(day);
                return (
                  <button key={day} onClick={() => setEditingProfile((c) => {
                    if (!c) return c;
                    const days = c.schedule?.days || [];
                    return { ...c, schedule: updateSchedule(c.schedule, { days: selected ? days.filter((d) => d !== day) : [...days, day] }) };
                  })} className={`rounded-lg border px-3 py-1.5 text-xs font-semibold ${selected ? 'border-primary bg-primary/10 text-primary' : 'border-border bg-surface text-content-muted'}`}>
                    {day}
                  </button>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export const BrowserIdentitiesPage: React.FC = () => {
  const { profileId } = useParams<{ profileId: string }>();
  return profileId ? <BrowserIdentityEditorPage /> : <BrowserIdentityListPage />;
};
