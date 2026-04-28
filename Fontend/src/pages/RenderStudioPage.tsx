import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowLeft,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  Download,
  Eye,
  Film,
  Grid3x3,
  LoaderCircle,
  Maximize2,
  Minimize2,
  Plus,
  RefreshCw,
  Save,
  Smartphone,
  Trash2,
  Video,
  Wand2,
} from 'lucide-react';
import { useNavigate, useParams } from 'react-router-dom';
import { apiRequest } from '../lib/api';
import { extractVideoFrameFromFile } from '../lib/extractVideoFrame';
import {
  cloneRenderValue,
  createEmptyRenderProfile,
  ensureRenderProfile,
  ensureTierConfigs,
  type RenderProfile,
} from '../lib/renderStudio';

type RenderEditorTab = 'general' | 'visual' | 'subtitles' | 'audio' | 'logo' | 'review';

type VoiceItem = {
  id?: string | number;
  voice_id?: string;
  name?: string;
  lang?: string;
  language?: string;
};

function updateRenderNumberField(
  setEditingRenderProfile: React.Dispatch<React.SetStateAction<RenderProfile | null>>,
  section: 'sync' | 'video' | 'subtitle' | 'logo' | 'lip_sync',
  field: string,
  fallback: number
) {
  return (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    const value = Number(event.target.value);
    setEditingRenderProfile((current) =>
      current
        ? {
            ...current,
            [section]: {
              ...current[section],
              [field]: Number.isFinite(value) ? value : fallback,
            },
          }
        : current
    );
  };
}

export const RenderStudioListPage: React.FC<{
  onSelectProfile?: (id: string) => void;
  onNewProfile?: () => void;
}> = ({ onSelectProfile, onNewProfile }) => {
  const navigate = useNavigate();
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadProfiles = async () => {
    setLoading(true);
    setError(null);
    try {
      const renderData = await apiRequest<{ profiles: RenderProfile[] }>('/api/render-profiles/');
      setRenderProfiles((renderData.profiles || []).map((profile) => ensureRenderProfile(profile)));
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load render profiles');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadProfiles();
  }, []);

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="heading-1">Render Studio</h1>
          <p className="mt-1 text-sm text-slate-500">
            Quản lý render profiles và mở editor/review chuyên dụng cho từng profile.
          </p>
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')}
            className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90"
          >
            <Plus size={14} className="mr-2 inline-block" />
            New Profile
          </button>
          <button
            type="button"
            onClick={() => void loadProfiles()}
            className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
          >
            <RefreshCw size={14} className="mr-2 inline-block" />
            Refresh
          </button>
        </div>
      </div>

      {error ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      ) : null}

      {loading ? (
        <div className="card flex items-center justify-center py-12 text-sm text-slate-500">
          <LoaderCircle size={18} className="mr-2 animate-spin" />
          Loading render profiles...
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {renderProfiles.length === 0 ? (
            <div className="card col-span-full border-dashed p-8 text-center">
              <p className="text-base font-semibold text-slate-800">Chưa có render profile</p>
              <p className="mt-2 text-sm text-slate-500">Tạo profile trước để Dashboard có cấu hình render khi chạy job.</p>
              <div className="mt-5 flex flex-wrap justify-center gap-2">
                <button type="button" onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')} className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-50">Create Default Profile</button>
                <button type="button" onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')} className="rounded-lg border border-primary/30 bg-primary/10 px-4 py-2 text-sm font-semibold text-primary hover:bg-primary/20">Create TikTok 9:16 Profile</button>
                <button type="button" onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')} className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-50">Create YouTube 16:9 Profile</button>
              </div>
            </div>
          ) : null}
          {renderProfiles.map((profile) => (
            <button
              key={profile.id}
              type="button"
              onClick={() => profile.id ? (onSelectProfile ? onSelectProfile(profile.id) : navigate(`/render-studio/${profile.id}`)) : undefined}
              className="card p-5 text-left transition-all hover:-translate-y-0.5"
            >
              <div className="flex items-start justify-between gap-3">
                <div>
                  <p className="text-base font-semibold text-slate-900">{profile.name}</p>
                  <p className="mt-1 text-xs uppercase tracking-[0.18em] text-slate-500">
                    {profile.video.output_scale}p • {profile.video.orientation}
                  </p>
                </div>
                <Film size={18} className="text-slate-400" />
              </div>
              <div className="mt-4 space-y-2 text-sm text-slate-600">
                <p>Default voice: {profile.tts.voice_id || 'auto'}</p>
                <p>Subtitle: {profile.subtitle.enabled ? profile.subtitle.font_family : 'disabled'}</p>
                <p>Logo: {profile.logo.enabled ? profile.logo.position : 'off'}</p>
                <p>Blur zones: {profile.video.blur_regions.length}</p>
              </div>
            </button>
          ))}
        </div>
      )}
    </div>
  );
};

export const RenderStudioEditorPage: React.FC<{
  profileId?: string;
  onBack?: () => void;
}> = ({ profileId: profileIdProp, onBack }) => {
  const navigate = useNavigate();
  const { profileId: profileIdParam } = useParams<{ profileId: string }>();
  const effectiveProfileId = profileIdProp ?? profileIdParam;
  const isNew = effectiveProfileId === 'new';
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [editingRenderProfile, setEditingRenderProfile] = useState<RenderProfile | null>(null);
  const [activeTab, setActiveTab] = useState<RenderEditorTab>('general');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [previewExpanded, setPreviewExpanded] = useState(false);
  /** Preview-only: không lưu vào profile */
  const [previewSubtitleText, setPreviewSubtitleText] = useState(
    'Đây là dòng phụ đề mẫu — kiểm tra độ dài và độ tương phản trên nền video.'
  );
  const [previewBackdrop, setPreviewBackdrop] = useState<'cinema' | 'checker' | 'solid'>('cinema');
  const [overlaySafeArea, setOverlaySafeArea] = useState(false);
  const [overlayThirds, setOverlayThirds] = useState(false);
  const [jsonCopied, setJsonCopied] = useState(false);

  /** Frame từ video upload — chỉ trong trình duyệt, không gửi server */
  const [previewFrameDataUrl, setPreviewFrameDataUrl] = useState<string | null>(null);
  const [previewVideoMeta, setPreviewVideoMeta] = useState<{
    durationSec: number;
    fileName: string;
    w: number;
    h: number;
  } | null>(null);
  const [previewCaptureTime, setPreviewCaptureTime] = useState(1);
  const [previewVideoBusy, setPreviewVideoBusy] = useState(false);
  const [previewVideoErr, setPreviewVideoErr] = useState<string | null>(null);
  const [previewVideoFileReady, setPreviewVideoFileReady] = useState(false);
  const previewVideoFileRef = useRef<File | null>(null);
  const previewVideoInputRef = useRef<HTMLInputElement | null>(null);

  const previewOutputPx = useMemo(() => {
    const p = editingRenderProfile;
    if (!p) {
      return { w: 0, h: 0, label: '—', aspect: '—' };
    }
    const s = p.video.output_scale;
    const vert = p.video.orientation === 'vertical';
    if (vert) {
      const h = Math.round((s * 16) / 9);
      return { w: s, h, label: `${s}×${h}`, aspect: '9:16' };
    }
    const w = Math.round((s * 16) / 9);
    return { w, h: s, label: `${w}×${s}`, aspect: '16:9' };
  }, [editingRenderProfile]);

  const previewFrameRef = useRef<HTMLDivElement>(null);
  const [previewBox, setPreviewBox] = useState({ w: 320, h: 180 });

  useEffect(() => {
    const el = previewFrameRef.current;
    if (!el) {
      return;
    }
    const ro = new ResizeObserver((entries) => {
      const cr = entries[0]?.contentRect;
      if (cr && cr.width > 0 && cr.height > 0) {
        setPreviewBox({ w: cr.width, h: cr.height });
      }
    });
    ro.observe(el);
    setPreviewBox({ w: el.clientWidth, h: el.clientHeight });
    return () => ro.disconnect();
  }, [loading, previewExpanded, activeTab]);

  /** Khớp pipeline FFmpeg: crop iw/zoom tại tâm + crop_offset, scale; flip sau cùng (gần đúng). */
  const previewVideoLayerStyle = useMemo((): {
    outer: React.CSSProperties;
    innerFlip: React.CSSProperties;
    clip: React.CSSProperties;
  } => {
    const empty = { outer: {}, innerFlip: {}, clip: {} };
    if (!editingRenderProfile) {
      return empty;
    }
    const v = editingRenderProfile.video;
    const tw = previewOutputPx.w;
    const th = previewOutputPx.h;
    if (tw <= 0 || th <= 0) {
      return empty;
    }
    const zoom = Math.max(0.1, v.zoom);
    const scale = zoom >= 1 ? zoom : 1;
    const ox = v.crop_offset_x ?? 0;
    const oy = v.crop_offset_y ?? 0;
    const txPx = (-ox * previewBox.w) / tw;
    const tyPx = (-oy * previewBox.h) / th;

    let clipPath: string | undefined;
    if (previewVideoMeta && previewFrameDataUrl) {
      const cw = v.crop_w;
      const ch = v.crop_h;
      const cx = v.crop_x;
      const cy = v.crop_y;
      const sw = previewVideoMeta.w;
      const sh = previewVideoMeta.h;
      if (
        cw != null &&
        ch != null &&
        cx != null &&
        cy != null &&
        cw > 0 &&
        ch > 0 &&
        sw > 0 &&
        sh > 0
      ) {
        const top = (cy / sh) * 100;
        const right = ((sw - cx - cw) / sw) * 100;
        const bottom = ((sh - cy - ch) / sh) * 100;
        const left = (cx / sw) * 100;
        clipPath = `inset(${top}% ${right}% ${bottom}% ${left}%)`;
      }
    }

    const outer: React.CSSProperties = {
      transform: `translate(${txPx}px, ${tyPx}px) scale(${scale})`,
      transformOrigin: 'center center',
      willChange: 'transform',
    };
    const innerFlip: React.CSSProperties = v.flip
      ? { transform: 'scaleX(-1)', transformOrigin: 'center center' }
      : {};
    const clip: React.CSSProperties = clipPath
      ? { clipPath, WebkitClipPath: clipPath }
      : {};

    return { outer, innerFlip, clip };
  }, [
    editingRenderProfile,
    previewOutputPx.w,
    previewOutputPx.h,
    previewBox.w,
    previewBox.h,
    previewVideoMeta,
    previewFrameDataUrl,
  ]);

  const loadStudio = async () => {
    setLoading(true);
    setError(null);
    try {
      const [renderData, voiceData] = await Promise.all([
        apiRequest<{ profiles: RenderProfile[] }>('/api/render-profiles/'),
        apiRequest<VoiceItem[] | { voices: VoiceItem[] }>('/api/profiles/voices'),
      ]);
      const profiles = (renderData.profiles || []).map((profile) => ensureRenderProfile(profile));
      setRenderProfiles(profiles);
      setVoices(Array.isArray(voiceData) ? voiceData : voiceData.voices || []);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load render studio');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadStudio();
  }, [effectiveProfileId]);

  const selectedProfile = useMemo(() => {
    if (isNew) {
      return null;
    }
    return renderProfiles.find((profile) => profile.id === effectiveProfileId) || null;
  }, [isNew, effectiveProfileId, renderProfiles]);

  useEffect(() => {
    if (isNew) {
      setEditingRenderProfile(createEmptyRenderProfile());
      return;
    }
    if (selectedProfile) {
      setEditingRenderProfile(cloneRenderValue(selectedProfile));
    }
  }, [isNew, selectedProfile]);

  const saveRenderProfile = async () => {
    if (!editingRenderProfile) {
      return;
    }
    setSaving(true);
    setMessage(null);
    setError(null);
    const payload = ensureTierConfigs(editingRenderProfile);
    const { id, name, enabled, config: _existingConfig, ...config } = payload as RenderProfile & { config?: unknown };
    const requestBody = { name, enabled, config };
    try {
      if (id) {
        await apiRequest(`/api/render-profiles/${id}`, {
          method: 'PATCH',
          body: requestBody,
        });
        setMessage('Render profile updated successfully.');
      } else {
        const response = await apiRequest<{ id?: string }>('/api/render-profiles/', {
          method: 'POST',
          body: requestBody,
        });
        setMessage('Render profile created successfully.');
        if (response?.id) {
          navigate(`/settings?section=render_studio`);
          setEditingRenderProfile((current) => current ? { ...current, id: response.id } : current);
        }
      }
      await loadStudio();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save render profile');
    } finally {
      setSaving(false);
    }
  };

  const deleteRenderProfile = async () => {
    if (!editingRenderProfile?.id) {
      return;
    }
    const confirmed = window.confirm(`Delete render profile ${editingRenderProfile.id}?`);
    if (!confirmed) {
      return;
    }
    try {
      await apiRequest(`/api/render-profiles/${editingRenderProfile.id}`, { method: 'DELETE' });
      onBack ? onBack() : navigate('/render-studio');
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete render profile');
    }
  };

  const exportProfileJson = () => {
    if (!editingRenderProfile) {
      return;
    }
    const payload = ensureTierConfigs(editingRenderProfile);
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const safeName = (editingRenderProfile.name || 'profile').replace(/[^\w-]+/g, '-');
    a.download = `render-profile-${safeName}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const copyProfileJson = async () => {
    if (!editingRenderProfile) {
      return;
    }
    try {
      await navigator.clipboard.writeText(JSON.stringify(ensureTierConfigs(editingRenderProfile), null, 2));
      setJsonCopied(true);
      window.setTimeout(() => setJsonCopied(false), 2000);
    } catch {
      setError('Không thể copy JSON (cần quyền clipboard).');
    }
  };

  const captureFrameFromStoredFile = useCallback(async (timeSec: number) => {
    const file = previewVideoFileRef.current;
    if (!file) {
      return;
    }
    setPreviewVideoBusy(true);
    setPreviewVideoErr(null);
    try {
      const r = await extractVideoFrameFromFile(file, timeSec);
      setPreviewFrameDataUrl(r.dataUrl);
      setPreviewVideoMeta({
        durationSec: r.durationSec,
        fileName: file.name,
        w: r.videoWidth,
        h: r.videoHeight,
      });
      setPreviewVideoErr(null);
    } catch (er) {
      setPreviewVideoErr(er instanceof Error ? er.message : 'Lỗi trích frame');
    } finally {
      setPreviewVideoBusy(false);
    }
  }, []);

  const onPreviewVideoFileSelected = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) {
      return;
    }
    previewVideoFileRef.current = file;
    setPreviewVideoFileReady(true);
    event.target.value = '';
    await captureFrameFromStoredFile(previewCaptureTime);
  };

  const clearPreviewVideoFrame = () => {
    previewVideoFileRef.current = null;
    setPreviewVideoFileReady(false);
    setPreviewFrameDataUrl(null);
    setPreviewVideoMeta(null);
    setPreviewVideoErr(null);
  };

  const isTabComplete = (tab: RenderEditorTab): boolean => {
    if (!editingRenderProfile) return false;
    switch (tab) {
      case 'general':
        return !!editingRenderProfile.name && !!editingRenderProfile.translation.target_lang;
      case 'visual':
        return !!editingRenderProfile.video.output_scale && !!editingRenderProfile.video.orientation;
      case 'subtitles':
        return !editingRenderProfile.subtitle.enabled || !!editingRenderProfile.subtitle.font_family;
      case 'audio':
        return !!editingRenderProfile.tts.voice_id;
      case 'logo':
        return !editingRenderProfile.logo.enabled || !!editingRenderProfile.logo.path;
      case 'review':
        return true;
      default:
        return false;
    }
  };

  const editorTabs: Array<{ key: RenderEditorTab; label: string; description: string }> = [
    { key: 'general', label: 'General', description: 'Tên profile, mô tả, trạng thái và ngôn ngữ đích.' },
    { key: 'visual', label: 'Visual', description: 'Output scale, orientation, crop, zoom, blur zones.' },
    { key: 'subtitles', label: 'Subtitles', description: 'Font, màu sắc, outline, position, alignment.' },
    { key: 'audio', label: 'Audio', description: 'Sync, default voice fallback, rate, volume, lip sync.' },
    { key: 'logo', label: 'Logo', description: 'Logo path, position, scale, opacity, margins.' },
    {
      key: 'review',
      label: 'Review',
      description: 'Tóm tắt, export JSON, kích thước pixel và preview nâng cao (cột phải).',
    },
  ];

  if (loading || !editingRenderProfile) {
    return (
      <div className="card flex items-center justify-center py-12 text-sm text-slate-500">
        <LoaderCircle size={18} className="mr-2 animate-spin" />
        Loading render studio...
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <button
            type="button"
            onClick={() => navigate('/render-studio')}
            className="mb-3 inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
          >
            <ArrowLeft size={16} />
            Back to Render Studio
          </button>
          <h1 className="heading-1">{editingRenderProfile.name}</h1>
          <p className="mt-1 text-sm text-slate-500">
            Studio riêng: trái là tab thiết lập, phải là preview và review profile.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            disabled={saving}
            onClick={() => void saveRenderProfile()}
            className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-70"
          >
            <Save size={14} className="mr-2 inline-block" />
            Save
          </button>
          {editingRenderProfile.id ? (
            <button
              type="button"
              onClick={() => void deleteRenderProfile()}
              className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-2 text-sm font-medium text-rose-700 transition-all hover:bg-rose-100"
            >
              <Trash2 size={14} className="mr-2 inline-block" />
              Delete
            </button>
          ) : null}
        </div>
      </div>

      {error ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      ) : null}
      {message ? (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
          {message}
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[240px_minmax(0,1fr)]">
        <div className="card space-y-2 p-4">
          {editorTabs.map((tab) => {
            const isComplete = isTabComplete(tab.key);
            return (
              <button
                key={tab.key}
                type="button"
                onClick={() => setActiveTab(tab.key)}
                className={`group relative w-full rounded-xl border px-3 py-3 text-left transition-all ${
                  activeTab === tab.key
                    ? 'border-primary/30 bg-primary/10 shadow-sm'
                    : 'border-slate-200 bg-white hover:bg-slate-50'
                }`}
              >
                <div className="flex items-center justify-between">
                  <div className="text-[13px] font-semibold text-slate-800">{tab.label}</div>
                  {isComplete && tab.key !== 'review' ? (
                    <CheckCircle2 size={14} className="text-emerald-500" />
                  ) : null}
                </div>
                <div className="mt-1 text-[11px] leading-5 text-slate-500">{tab.description}</div>
              </button>
            );
          })}
        </div>

        <div className={`grid grid-cols-1 gap-6 transition-all ${previewExpanded ? 'xl:grid-cols-1' : '2xl:grid-cols-[minmax(0,1fr)_420px]'}`}>
          <div className="card">
            {activeTab === 'general' ? (
              <div className="space-y-6">
                <div>
                  <h2 className="mb-4 text-sm font-semibold text-slate-800">General Settings</h2>
                  <div className="space-y-4">
                    <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                      <div>
                        <label className="mb-1.5 block text-[13px] font-medium text-slate-700">
                          Profile Name <span className="text-rose-500">*</span>
                        </label>
                        <input
                          value={editingRenderProfile.name}
                          onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, name: event.target.value } : current)}
                          className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                          placeholder="e.g. YouTube Shorts Profile"
                        />
                      </div>
                      <div>
                        <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Final Speed</label>
                        <input
                          type="number"
                          step="0.1"
                          value={editingRenderProfile.final_speed}
                          onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, final_speed: Number(event.target.value) || 1 } : current)}
                          className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                        />
                      </div>
                    </div>
                    <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                      <label className="flex items-center gap-3 rounded-lg border border-slate-200 bg-white px-4 py-3 text-sm text-slate-700 transition-all hover:bg-slate-50">
                        <input
                          type="checkbox"
                          checked={editingRenderProfile.enabled ?? true}
                          onChange={(event) =>
                            setEditingRenderProfile((current) =>
                              current ? { ...current, enabled: event.target.checked } : current
                            )
                          }
                          className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20"
                        />
                        <span className="font-medium">Profile enabled</span>
                      </label>
                      <div>
                        <label className="mb-1.5 block text-[13px] font-medium text-slate-700">
                          Target Language <span className="text-rose-500">*</span>
                        </label>
                        <input
                          value={editingRenderProfile.translation.target_lang}
                          onChange={(event) =>
                            setEditingRenderProfile((current) =>
                              current
                                ? {
                                    ...current,
                                    translation: { ...current.translation, target_lang: event.target.value },
                                  }
                                : current
                            )
                          }
                          className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                          placeholder="e.g. vi, en, zh"
                        />
                      </div>
                    </div>
                    <div>
                      <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Description</label>
                      <textarea
                        value={editingRenderProfile.description || ''}
                        onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, description: event.target.value } : current)}
                        className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                        rows={4}
                        placeholder="Describe this render profile's purpose and use case..."
                      />
                    </div>
                    <div className="rounded-2xl border border-blue-200 bg-blue-50 p-4 text-sm text-blue-700">
                      <p className="font-semibold">💡 Tip</p>
                      <p className="mt-1">Translation tiers hiện được quản lý tập trung trong <span className="font-semibold">Settings → Tiers</span>. Render profile chỉ giữ target language và các cấu hình render/audio liên quan.</p>
                    </div>
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'visual' ? (
              <div className="space-y-6">
                <div>
                  <h2 className="mb-4 text-sm font-semibold text-slate-800">Visual Settings</h2>
                  <div className="space-y-5">
                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Output Configuration</h3>
                      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Output Scale</label>
                          <select value={editingRenderProfile.video.output_scale} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'output_scale', 720)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                            <option value={480}>480p</option>
                            <option value={720}>720p</option>
                            <option value={1080}>1080p</option>
                          </select>
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Orientation</label>
                          <select value={editingRenderProfile.video.orientation} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, orientation: event.target.value as 'horizontal' | 'vertical' } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                            <option value="horizontal">Horizontal (16:9)</option>
                            <option value="vertical">Vertical (9:16)</option>
                          </select>
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Zoom</label>
                          <input type="number" step="0.1" value={editingRenderProfile.video.zoom} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'zoom', 1)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                        </div>
                      </div>
                    </div>

                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Crop & Position</h3>
                      <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
                        <div><label className="mb-1.5 block text-[13px] font-medium text-slate-700">Offset X</label><input type="number" value={editingRenderProfile.video.crop_offset_x} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_offset_x', 0)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" /></div>
                        <div><label className="mb-1.5 block text-[13px] font-medium text-slate-700">Offset Y</label><input type="number" value={editingRenderProfile.video.crop_offset_y} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_offset_y', 0)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" /></div>
                        <div><label className="mb-1.5 block text-[13px] font-medium text-slate-700">Crop Width</label><input type="number" value={editingRenderProfile.video.crop_w ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_w', 0)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="auto" /></div>
                        <div><label className="mb-1.5 block text-[13px] font-medium text-slate-700">Crop Height</label><input type="number" value={editingRenderProfile.video.crop_h ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_h', 0)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="auto" /></div>
                      </div>
                      <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2">
                        <div><label className="mb-1.5 block text-[13px] font-medium text-slate-700">Crop X</label><input type="number" value={editingRenderProfile.video.crop_x ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_x', 0)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="auto" /></div>
                        <div><label className="mb-1.5 block text-[13px] font-medium text-slate-700">Crop Y</label><input type="number" value={editingRenderProfile.video.crop_y ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_y', 0)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="auto" /></div>
                      </div>
                    </div>

                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Effects</h3>
                      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                        <label className="flex items-center gap-3 rounded-lg border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700 transition-all hover:bg-slate-100">
                          <input type="checkbox" checked={editingRenderProfile.video.background_blur} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, background_blur: event.target.checked } } : current)} className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20" />
                          <span className="font-medium">Background blur</span>
                        </label>
                        <label className="flex items-center gap-3 rounded-lg border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700 transition-all hover:bg-slate-100">
                          <input type="checkbox" checked={editingRenderProfile.video.flip} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, flip: event.target.checked } } : current)} className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20" />
                          <span className="font-medium">Horizontal flip</span>
                        </label>
                      </div>
                    </div>

                    <div className="rounded-2xl border border-slate-200 bg-app-muted p-5">
                      <div className="flex items-center justify-between">
                        <h3 className="text-xs font-black uppercase tracking-[0.2em] text-slate-500">Blur Zones</h3>
                        <button
                          type="button"
                          onClick={() =>
                            setEditingRenderProfile((current) =>
                              current
                                ? {
                                    ...current,
                                    video: {
                                      ...current.video,
                                      blur_regions: [
                                        ...current.video.blur_regions,
                                        { x: 10, y: 10, w: 15, h: 8, sigma: 10 },
                                      ],
                                    },
                                  }
                                : current
                            )
                          }
                          className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 transition-all hover:bg-slate-50"
                        >
                          <Plus size={14} className="mr-1 inline-block" />
                          Add zone
                        </button>
                      </div>
                      <div className="mt-4 space-y-3">
                        {editingRenderProfile.video.blur_regions.length === 0 ? (
                          <div className="rounded-xl border border-dashed border-slate-300 bg-white px-4 py-6 text-center text-sm text-slate-500">
                            No blur zones configured. Click "Add zone" to create one.
                          </div>
                        ) : null}
                        {editingRenderProfile.video.blur_regions.map((region, index) => (
                          <div
                            key={`blur-${index}`}
                            className="grid grid-cols-2 gap-3 rounded-xl border border-slate-200 bg-white p-3 md:grid-cols-[repeat(5,minmax(0,1fr))_72px]"
                          >
                            {[
                              ['x', region.x],
                              ['y', region.y],
                              ['w', region.w],
                              ['h', region.h],
                              ['sigma', region.sigma],
                            ].map(([field, value]) => (
                              <div key={field}>
                                <label className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-slate-500">
                                  {field}
                                </label>
                                <input
                                  type="number"
                                  value={value}
                                  onChange={(event) =>
                                    setEditingRenderProfile((current) =>
                                      current
                                        ? {
                                            ...current,
                                            video: {
                                              ...current.video,
                                              blur_regions: current.video.blur_regions.map((item, regionIndex) =>
                                                regionIndex === index
                                                  ? { ...item, [field]: Number(event.target.value) || 0 }
                                                  : item
                                              ),
                                            },
                                          }
                                        : current
                                    )
                                  }
                                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                                />
                              </div>
                            ))}
                            <div className="flex items-end">
                              <button
                                type="button"
                                onClick={() =>
                                  setEditingRenderProfile((current) =>
                                    current
                                      ? {
                                          ...current,
                                          video: {
                                            ...current.video,
                                            blur_regions: current.video.blur_regions.filter(
                                              (_, regionIndex) => regionIndex !== index
                                            ),
                                          },
                                        }
                                      : current
                                  )
                                }
                                className="w-full rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-600 transition-all hover:bg-rose-100"
                              >
                                Remove
                              </button>
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'subtitles' ? (
              <div className="space-y-6">
                <div>
                  <h2 className="mb-4 text-sm font-semibold text-slate-800">Subtitle Settings</h2>
                  <div className="space-y-5">
                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <label className="flex items-center gap-3 text-sm text-slate-700">
                        <input
                          type="checkbox"
                          checked={editingRenderProfile.subtitle.enabled}
                          onChange={(event) =>
                            setEditingRenderProfile((current) =>
                              current
                                ? { ...current, subtitle: { ...current.subtitle, enabled: event.target.checked } }
                                : current
                            )
                          }
                          className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20"
                        />
                        <span className="font-semibold">Enable subtitles</span>
                      </label>
                    </div>

                    {editingRenderProfile.subtitle.enabled ? (
                      <>
                        <div className="rounded-2xl border border-slate-200 bg-white p-5">
                          <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Font Settings</h3>
                          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Font Family</label>
                              <input value={editingRenderProfile.subtitle.font_family} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, font_family: event.target.value } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="e.g. Arial, Roboto" />
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Font Size</label>
                              <input type="number" value={editingRenderProfile.subtitle.font_size} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'font_size', 24)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                            </div>
                          </div>
                          <div className="mt-4">
                            <label className="flex items-center gap-3 text-sm text-slate-700">
                              <input type="checkbox" checked={editingRenderProfile.subtitle.bold} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, bold: event.target.checked } } : current)} className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20" />
                              <span className="font-medium">Bold text</span>
                            </label>
                          </div>
                        </div>

                        <div className="rounded-2xl border border-slate-200 bg-white p-5">
                          <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Colors & Outline</h3>
                          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Fill Color</label>
                              <div className="flex gap-2">
                                <input type="color" value={editingRenderProfile.subtitle.font_color} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, font_color: event.target.value } } : current)} className="h-10 w-16 rounded-lg border border-slate-200 bg-white" />
                                <input value={editingRenderProfile.subtitle.font_color} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, font_color: event.target.value } } : current)} className="flex-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="#FFFFFF" />
                              </div>
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Outline Color</label>
                              <div className="flex gap-2">
                                <input type="color" value={editingRenderProfile.subtitle.outline_color} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, outline_color: event.target.value } } : current)} className="h-10 w-16 rounded-lg border border-slate-200 bg-white" />
                                <input value={editingRenderProfile.subtitle.outline_color} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, outline_color: event.target.value } } : current)} className="flex-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="#000000" />
                              </div>
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Outline Width</label>
                              <input type="number" value={editingRenderProfile.subtitle.outline_width} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'outline_width', 2)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                            </div>
                          </div>
                        </div>

                        <div className="rounded-2xl border border-slate-200 bg-white p-5">
                          <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Position & Alignment</h3>
                          <p className="mb-4 text-xs text-slate-500">
                            Chế độ <strong>Manual</strong>: tọa độ pixel theo PlayRes ASS (1920×1080), khớp tag{' '}
                            <code className="rounded bg-slate-100 px-1">{'\\pos(x,y)'}</code> khi render.
                          </p>
                          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Position</label>
                              <select
                                value={editingRenderProfile.subtitle.position}
                                onChange={(event) =>
                                  setEditingRenderProfile((current) =>
                                    current
                                      ? {
                                          ...current,
                                          subtitle: {
                                            ...current.subtitle,
                                            position: event.target.value as RenderProfile['subtitle']['position'],
                                          },
                                        }
                                      : current
                                  )
                                }
                                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                              >
                                <option value="bottom">Bottom</option>
                                <option value="top">Top</option>
                                <option value="center">Center</option>
                                <option value="manual">Manual (tọa độ X/Y)</option>
                              </select>
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Alignment</label>
                              <select
                                value={editingRenderProfile.subtitle.alignment}
                                disabled={editingRenderProfile.subtitle.position === 'manual'}
                                onChange={(event) =>
                                  setEditingRenderProfile((current) =>
                                    current
                                      ? {
                                          ...current,
                                          subtitle: {
                                            ...current.subtitle,
                                            alignment: event.target.value as RenderProfile['subtitle']['alignment'],
                                          },
                                        }
                                      : current
                                  )
                                }
                                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20 disabled:cursor-not-allowed disabled:opacity-50"
                              >
                                <option value="center">Center</option>
                                <option value="left">Left</option>
                                <option value="right">Right</option>
                              </select>
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Margin V</label>
                              <input
                                type="number"
                                value={editingRenderProfile.subtitle.margin_v}
                                disabled={editingRenderProfile.subtitle.position === 'manual'}
                                onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'margin_v', 50)}
                                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20 disabled:cursor-not-allowed disabled:opacity-50"
                              />
                            </div>
                          </div>
                          {editingRenderProfile.subtitle.position === 'manual' ? (
                            <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2">
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">X (0–1920)</label>
                                <input
                                  type="number"
                                  min={0}
                                  max={1920}
                                  value={editingRenderProfile.subtitle.x ?? 960}
                                  onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'x', 960)}
                                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                                />
                              </div>
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Y (0–1080)</label>
                                <input
                                  type="number"
                                  min={0}
                                  max={1080}
                                  value={editingRenderProfile.subtitle.y ?? 900}
                                  onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'y', 900)}
                                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                                />
                              </div>
                            </div>
                          ) : (
                            <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2">
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Margin L / R (ASS)</label>
                                <div className="grid grid-cols-2 gap-2">
                                  <input
                                    type="number"
                                    value={editingRenderProfile.subtitle.margin_l}
                                    onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'margin_l', 20)}
                                    className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                                    title="MarginL"
                                  />
                                  <input
                                    type="number"
                                    value={editingRenderProfile.subtitle.margin_r}
                                    onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'margin_r', 20)}
                                    className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                                    title="MarginR"
                                  />
                                </div>
                              </div>
                            </div>
                          )}
                        </div>
                      </>
                    ) : (
                      <div className="rounded-2xl border border-dashed border-slate-300 bg-slate-50 px-6 py-8 text-center text-sm text-slate-500">
                        Subtitles are disabled. Enable them to configure subtitle settings.
                      </div>
                    )}
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'audio' ? (
              <div className="space-y-6">
                <div>
                  <h2 className="mb-4 text-sm font-semibold text-slate-800">Audio & Sync Settings</h2>
                  <div className="space-y-5">
                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Audio Sync</h3>
                      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Pre Slow Ratio</label>
                          <input type="number" step="0.01" value={editingRenderProfile.sync.pre_slow_ratio} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'pre_slow_ratio', 0.9)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Silence Threshold (dB)</label>
                          <input type="number" value={editingRenderProfile.sync.silence_threshold_db} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'silence_threshold_db', -30)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Safe Margin (s)</label>
                          <input type="number" step="0.01" value={editingRenderProfile.sync.safe_margin_seconds} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'safe_margin_seconds', 0.1)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                        </div>
                      </div>
                      <div className="mt-4 grid grid-cols-1 gap-4 md:grid-cols-2">
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Min Additional Speed</label>
                          <input type="number" step="0.01" value={editingRenderProfile.sync.min_additional_speed} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'min_additional_speed', 0.85)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Max Additional Speed</label>
                          <input type="number" step="0.01" value={editingRenderProfile.sync.max_additional_speed} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'max_additional_speed', 1.15)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                        </div>
                      </div>
                    </div>

                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">TTS Settings</h3>
                      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Default Voice ID</label>
                          <select value={editingRenderProfile.tts.voice_id || 'auto'} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, voice_id: event.target.value } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                            <option value="auto">Auto</option>
                            {voices.map((voice) => {
                              const voiceId = voice.voice_id || String(voice.id ?? '');
                              const language = voice.lang || voice.language;
                              return voiceId ? (
                                <option key={voiceId} value={voiceId}>
                                  {voice.name || voiceId}{language ? ` (${language})` : ''}
                                </option>
                              ) : null;
                            })}
                          </select>
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Rate</label>
                          <input value={editingRenderProfile.tts.rate} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, rate: event.target.value } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="e.g. +0%" />
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Volume</label>
                          <input value={editingRenderProfile.tts.volume} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, volume: event.target.value } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="e.g. +0%" />
                        </div>
                      </div>
                      <div className="mt-4 rounded-2xl border border-blue-200 bg-blue-50 p-4 text-sm text-blue-700">
                        <p className="font-semibold">💡 Tip</p>
                        <p className="mt-1">Nếu tạo job với <span className="font-semibold">Voice (TTS) = Auto</span>, hệ thống sẽ dùng default voice của render profile này. Nếu chọn voice cụ thể ở Jobs, lựa chọn đó sẽ override profile.</p>
                      </div>
                    </div>

                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Lip Sync</h3>
                      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                        <label className="flex items-center gap-3 rounded-lg border border-slate-200 bg-slate-50 px-4 py-3 text-sm text-slate-700 transition-all hover:bg-slate-100">
                          <input type="checkbox" checked={editingRenderProfile.lip_sync.enabled} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, lip_sync: { ...current.lip_sync, enabled: event.target.checked } } : current)} className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20" />
                          <span className="font-medium">Enable lip sync</span>
                        </label>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Model</label>
                          <input value={editingRenderProfile.lip_sync.model} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, lip_sync: { ...current.lip_sync, model: event.target.value } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="Lip sync model" />
                        </div>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Resize Factor</label>
                          <input type="number" value={editingRenderProfile.lip_sync.resize_factor} onChange={updateRenderNumberField(setEditingRenderProfile, 'lip_sync', 'resize_factor', 1)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="1" />
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'logo' ? (
              <div className="space-y-6">
                <div>
                  <h2 className="mb-4 text-sm font-semibold text-slate-800">Logo Settings</h2>
                  <div className="space-y-5">
                    <div className="rounded-2xl border border-slate-200 bg-white p-5">
                      <div className="grid grid-cols-1 gap-4 md:grid-cols-[auto_1fr]">
                        <label className="flex items-center gap-3 text-sm text-slate-700">
                          <input type="checkbox" checked={editingRenderProfile.logo.enabled} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, logo: { ...current.logo, enabled: event.target.checked } } : current)} className="h-4 w-4 rounded border-slate-300 text-primary focus:ring-2 focus:ring-primary/20" />
                          <span className="font-semibold">Enable logo</span>
                        </label>
                        <div>
                          <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Logo Path</label>
                          <input value={editingRenderProfile.logo.path} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, logo: { ...current.logo, path: event.target.value } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="e.g. /path/to/logo.png" />
                        </div>
                      </div>
                    </div>

                    {editingRenderProfile.logo.enabled ? (
                      <>
                        <div className="rounded-2xl border border-slate-200 bg-white p-5">
                          <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Position & Appearance</h3>
                          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Position</label>
                              <select value={editingRenderProfile.logo.position} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, logo: { ...current.logo, position: event.target.value as RenderProfile['logo']['position'] } } : current)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
                                <option value="top-right">Top Right</option>
                                <option value="top-left">Top Left</option>
                                <option value="bottom-right">Bottom Right</option>
                                <option value="bottom-left">Bottom Left</option>
                                <option value="manual">Manual</option>
                              </select>
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Scale</label>
                              <input type="number" step="0.1" value={editingRenderProfile.logo.scale} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'scale', 0.4)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="0.4" />
                            </div>
                            <div>
                              <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Opacity</label>
                              <input type="number" step="0.1" min="0" max="1" value={editingRenderProfile.logo.opacity} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'opacity', 0.6)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" placeholder="0.6" />
                            </div>
                          </div>
                        </div>

                        {editingRenderProfile.logo.position === 'manual' ? (
                          <div className="rounded-2xl border border-slate-200 bg-white p-5">
                            <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Manual Position (% from top-left)</h3>
                            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">X Position (%)</label>
                                <input type="number" value={editingRenderProfile.logo.x ?? 10} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'x', 10)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                              </div>
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Y Position (%)</label>
                                <input type="number" value={editingRenderProfile.logo.y ?? 10} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'y', 10)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                              </div>
                            </div>
                          </div>
                        ) : (
                          <div className="rounded-2xl border border-slate-200 bg-white p-5">
                            <h3 className="mb-3 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Margins (px)</h3>
                            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Horizontal Margin</label>
                                <input type="number" value={editingRenderProfile.logo.margin_h} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'margin_h', 20)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                              </div>
                              <div>
                                <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Vertical Margin</label>
                                <input type="number" value={editingRenderProfile.logo.margin_v} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'margin_v', 20)} className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
                              </div>
                            </div>
                          </div>
                        )}
                      </>
                    ) : (
                      <div className="rounded-2xl border border-dashed border-slate-300 bg-slate-50 px-6 py-8 text-center text-sm text-slate-500">
                        Logo is disabled. Enable it to configure logo settings.
                      </div>
                    )}
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'review' ? (
              <div className="space-y-6">
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                  <h2 className="text-sm font-semibold text-slate-800">Review & Summary</h2>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void copyProfileJson()}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 transition-all hover:bg-slate-50"
                    >
                      {jsonCopied ? <Check size={14} className="text-emerald-600" /> : <Copy size={14} />}
                      {jsonCopied ? 'Đã copy' : 'Copy JSON'}
                    </button>
                    <button
                      type="button"
                      onClick={exportProfileJson}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 transition-all hover:bg-slate-50"
                    >
                      <Download size={14} />
                      Export JSON
                    </button>
                    <button
                      type="button"
                      onClick={() => setPreviewExpanded(!previewExpanded)}
                      className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 transition-all hover:bg-slate-50"
                    >
                      {previewExpanded ? <Minimize2 size={14} className="mr-1.5 inline-block" /> : <Maximize2 size={14} className="mr-1.5 inline-block" />}
                      {previewExpanded ? 'Thu nhỏ' : 'Mở rộng'} preview
                    </button>
                  </div>
                </div>

                <div className="rounded-2xl border-2 border-primary/20 bg-gradient-to-br from-primary/5 to-transparent p-6">
                  <div className="mb-4 flex items-center gap-2">
                    <Eye size={18} className="text-primary" />
                    <h3 className="text-base font-bold text-slate-900">{editingRenderProfile.name}</h3>
                  </div>
                  <p className="text-sm text-slate-600">{editingRenderProfile.description || 'No description provided.'}</p>
                </div>

                <div className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
                  <div className="flex flex-wrap items-center gap-3">
                    <div className="rounded-lg bg-slate-900 px-3 py-2 font-mono text-sm font-semibold text-white">
                      {previewOutputPx.label}px
                    </div>
                    <div className="text-sm text-slate-600">
                      <span className="font-medium text-slate-800">{previewOutputPx.aspect}</span>
                      <span className="mx-2 text-slate-300">|</span>
                      Chiều cao/ngang chuẩn theo scale {editingRenderProfile.video.output_scale}p và orientation.
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
                  {[
                    { icon: Film, label: 'Output', value: `${editingRenderProfile.video.output_scale}p • ${editingRenderProfile.video.orientation}`, bgColor: 'bg-blue-100', textColor: 'text-blue-600' },
                    { icon: Wand2, label: 'Default voice', value: editingRenderProfile.tts.voice_id || 'auto', bgColor: 'bg-purple-100', textColor: 'text-purple-600' },
                    { icon: Film, label: 'Subtitle', value: editingRenderProfile.subtitle.enabled ? editingRenderProfile.subtitle.font_family : 'disabled', bgColor: 'bg-emerald-100', textColor: 'text-emerald-600' },
                    { icon: Film, label: 'Effects', value: `${editingRenderProfile.logo.enabled ? 'Logo' : 'No logo'} • ${editingRenderProfile.lip_sync.enabled ? 'Lip sync' : 'No lip sync'}`, bgColor: 'bg-amber-100', textColor: 'text-amber-600' },
                    { icon: Film, label: 'Blur zones', value: String(editingRenderProfile.video.blur_regions.length), bgColor: 'bg-rose-100', textColor: 'text-rose-600' },
                    { icon: Film, label: 'Crop', value: `${editingRenderProfile.video.crop_w ?? 'auto'} × ${editingRenderProfile.video.crop_h ?? 'auto'}`, bgColor: 'bg-cyan-100', textColor: 'text-cyan-600' },
                    { icon: Film, label: 'Target lang', value: editingRenderProfile.translation.target_lang || '-', bgColor: 'bg-indigo-100', textColor: 'text-indigo-600' },
                    { icon: Film, label: 'Status', value: editingRenderProfile.enabled === false ? 'Disabled' : 'Enabled', bgColor: editingRenderProfile.enabled === false ? 'bg-slate-100' : 'bg-emerald-100', textColor: editingRenderProfile.enabled === false ? 'text-slate-600' : 'text-emerald-600' },
                  ].map(({ icon: Icon, label, value, bgColor, textColor }) => (
                    <div key={label} className="group rounded-2xl border border-slate-200 bg-white p-4 transition-all hover:shadow-md">
                      <div className="flex items-center gap-2">
                        <div className={`rounded-lg ${bgColor} p-2`}>
                          <Icon size={16} className={textColor} />
                        </div>
                        <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">{label}</p>
                      </div>
                      <p className="mt-3 text-sm font-semibold text-slate-900">{value}</p>
                    </div>
                  ))}
                </div>

                <div className="rounded-2xl border border-slate-200 bg-app-muted p-5">
                  <h3 className="mb-4 text-xs font-black uppercase tracking-[0.2em] text-slate-500">Technical Details</h3>
                  <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                    {[
                      ['Pre Slow Ratio', editingRenderProfile.sync.pre_slow_ratio],
                      ['Silence Threshold', `${editingRenderProfile.sync.silence_threshold_db} dB`],
                      ['Safe Margin', `${editingRenderProfile.sync.safe_margin_seconds}s`],
                      ['Min Speed', editingRenderProfile.sync.min_additional_speed],
                      ['Max Speed', editingRenderProfile.sync.max_additional_speed],
                      ['Final Speed', editingRenderProfile.final_speed],
                      ['Zoom', editingRenderProfile.video.zoom],
                      ['Background Blur', editingRenderProfile.video.background_blur ? 'Yes' : 'No'],
                      ['Horizontal Flip', editingRenderProfile.video.flip ? 'Yes' : 'No'],
                      ['Subtitle Bold', editingRenderProfile.subtitle.bold ? 'Yes' : 'No'],
                      ['Logo Opacity', editingRenderProfile.logo.opacity],
                      ['Logo Scale', editingRenderProfile.logo.scale],
                    ].map(([label, value]) => (
                      <div key={label} className="flex items-center justify-between rounded-xl border border-slate-200 bg-white px-4 py-2.5 text-sm">
                        <span className="text-slate-600">{label}</span>
                        <span className="font-semibold text-slate-900">{value}</span>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            ) : null}
          </div>

          <aside className={`card bg-app-elevated transition-all ${previewExpanded ? 'p-8' : 'p-6'}`}>
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-sm font-semibold text-slate-800">Live Preview</h2>
                <p className="mt-1 text-xs text-slate-500">
                  Upload video để cắt 1 frame làm nền thật; hoặc nền giả lập — không gửi file lên server.
                </p>
              </div>
              <div className="flex items-center gap-2">
                <span
                  className="max-w-[140px] truncate rounded-full bg-slate-100 px-3 py-1 font-mono text-[11px] font-semibold text-slate-700"
                  title={`${previewOutputPx.label}px`}
                >
                  {previewOutputPx.label}px
                </span>
                <span className="rounded-full bg-slate-100 px-3 py-1 text-xs font-semibold text-slate-600">
                  {editingRenderProfile.video.orientation === 'horizontal' ? '16:9' : '9:16'}
                </span>
                <button
                  type="button"
                  onClick={() => setPreviewExpanded(!previewExpanded)}
                  className="rounded-lg border border-slate-200 bg-white p-2 text-slate-600 transition-all hover:bg-slate-50"
                >
                  {previewExpanded ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
                </button>
              </div>
            </div>

            <div className="mt-4 space-y-3 rounded-xl border border-slate-200 bg-slate-50/90 p-4">
              <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Tùy chọn xem trước</p>

              <div className="rounded-lg border border-slate-200 bg-white p-3 shadow-sm">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <span className="text-xs font-medium text-slate-700">Nền từ video (local)</span>
                  {previewFrameDataUrl ? (
                    <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[10px] font-semibold text-emerald-800">
                      Đang dùng frame thật
                    </span>
                  ) : null}
                </div>
                <input
                  ref={previewVideoInputRef}
                  type="file"
                  accept="video/*"
                  className="hidden"
                  onChange={(e) => void onPreviewVideoFileSelected(e)}
                />
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={previewVideoBusy}
                    onClick={() => previewVideoInputRef.current?.click()}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs font-medium text-slate-800 transition-colors hover:bg-slate-100 disabled:opacity-60"
                  >
                    {previewVideoBusy ? (
                      <LoaderCircle size={14} className="animate-spin" />
                    ) : (
                      <Video size={14} />
                    )}
                    {previewVideoBusy ? 'Đang cắt frame…' : 'Chọn video'}
                  </button>
                  {previewVideoMeta ? (
                    <button
                      type="button"
                      disabled={previewVideoBusy}
                      onClick={() => void captureFrameFromStoredFile(previewCaptureTime)}
                      className="rounded-lg border border-primary/30 bg-primary/5 px-3 py-2 text-xs font-medium text-primary hover:bg-primary/10 disabled:opacity-60"
                    >
                      Lấy frame tại {previewCaptureTime.toFixed(1)}s
                    </button>
                  ) : null}
                  {previewFrameDataUrl ? (
                    <button
                      type="button"
                      onClick={clearPreviewVideoFrame}
                      className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700 hover:bg-rose-100"
                    >
                      Bỏ frame video
                    </button>
                  ) : null}
                </div>
                {previewVideoMeta ? (
                  <div className="mt-3 space-y-2">
                    <p className="truncate text-[11px] text-slate-500" title={previewVideoMeta.fileName}>
                      {previewVideoMeta.fileName} · {previewVideoMeta.w}×{previewVideoMeta.h}px
                      {previewVideoMeta.durationSec > 0
                        ? ` · ${previewVideoMeta.durationSec.toFixed(1)}s`
                        : ''}
                    </p>
                    {previewVideoMeta.durationSec > 0 ? (
                      <div>
                        <label className="mb-1 flex items-center justify-between text-[11px] text-slate-600">
                          <span>Thời điểm cắt (giây)</span>
                          <span className="font-mono">{previewCaptureTime.toFixed(2)}s</span>
                        </label>
                        <input
                          type="range"
                          min={0}
                          max={Math.max(0.05, previewVideoMeta.durationSec - 0.05)}
                          step={0.05}
                          value={Math.min(previewCaptureTime, previewVideoMeta.durationSec - 0.05)}
                          onChange={(e) => setPreviewCaptureTime(Number(e.target.value))}
                          className="w-full accent-primary"
                        />
                      </div>
                    ) : null}
                  </div>
                ) : null}
                {previewVideoErr ? (
                  <div className="mt-2 space-y-2">
                    <p className="text-xs text-rose-600">{previewVideoErr}</p>
                    {previewVideoFileReady ? (
                      <button
                        type="button"
                        disabled={previewVideoBusy}
                        onClick={() => void captureFrameFromStoredFile(previewCaptureTime)}
                        className="rounded-lg border border-rose-200 bg-white px-3 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-60"
                      >
                        Thử lại cắt frame
                      </button>
                    ) : null}
                  </div>
                ) : (
                  <p className="mt-2 text-[11px] leading-relaxed text-slate-500">
                    File chỉ xử lý trong trình duyệt (Canvas). Nên dùng MP4 H.264 để tương thích tốt.
                  </p>
                )}
              </div>

              <div>
                <label className="mb-1 block text-xs font-medium text-slate-600">Phụ đề mẫu (chỉ preview)</label>
                <textarea
                  rows={2}
                  value={previewSubtitleText}
                  onChange={(event) => setPreviewSubtitleText(event.target.value)}
                  className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
                  placeholder="Một hoặc hai dòng để kiểm tra font và viền…"
                />
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">Nền khung hình (khi không dùng frame video)</label>
                  <select
                    value={previewBackdrop}
                    disabled={!!previewFrameDataUrl}
                    onChange={(event) =>
                      setPreviewBackdrop(event.target.value as 'cinema' | 'checker' | 'solid')
                    }
                    className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <option value="cinema">Gradient (điện ảnh)</option>
                    <option value="checker">Ô caro (độ tương phản)</option>
                    <option value="solid">Đen tuyền</option>
                  </select>
                  {previewFrameDataUrl ? (
                    <p className="mt-1 text-[11px] text-slate-500">Bỏ frame video để chỉnh lại nền giả lập.</p>
                  ) : null}
                </div>
                <div className="flex flex-col justify-center gap-2.5 rounded-lg border border-slate-200/80 bg-white px-3 py-2">
                  <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-700">
                    <input
                      type="checkbox"
                      checked={overlaySafeArea}
                      onChange={(event) => setOverlaySafeArea(event.target.checked)}
                      className="rounded border-slate-300 text-primary focus:ring-primary/30"
                    />
                    <Smartphone size={14} className="shrink-0 text-slate-500" />
                    Vùng an toàn (gợi ý Shorts/Reels)
                  </label>
                  <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-700">
                    <input
                      type="checkbox"
                      checked={overlayThirds}
                      onChange={(event) => setOverlayThirds(event.target.checked)}
                      className="rounded border-slate-300 text-primary focus:ring-primary/30"
                    />
                    <Grid3x3 size={14} className="shrink-0 text-slate-500" />
                    Lưới một phần ba
                  </label>
                </div>
              </div>
            </div>

            <div className={`mt-6 overflow-hidden rounded-[28px] border-2 border-primary/20 bg-[radial-gradient(circle_at_top,_rgba(59,130,246,0.18),_transparent_38%),linear-gradient(180deg,_rgba(255,255,255,0.98),_rgba(241,245,249,0.98))] transition-all ${previewExpanded ? 'p-6' : 'p-4'}`}>
              <div className={`rounded-[24px] border border-slate-200 bg-slate-950 text-white transition-all ${previewExpanded ? 'p-6' : 'p-4'}`}>
                <div className="flex items-center justify-between text-[11px] uppercase tracking-[0.2em] text-slate-400">
                  <div className="flex items-center gap-2">
                    <div className="h-2 w-2 animate-pulse rounded-full bg-emerald-400"></div>
                    <span>live preview</span>
                  </div>
                  <span>{editingRenderProfile.video.output_scale}p</span>
                </div>
                <div
                  ref={previewFrameRef}
                  className={`relative mt-4 overflow-hidden rounded-[20px] border border-white/10 bg-black transition-all duration-300 ${editingRenderProfile.video.orientation === 'horizontal' ? 'aspect-video' : previewExpanded ? 'mx-auto aspect-[9/16] max-w-[360px]' : 'mx-auto aspect-[9/16] max-w-[240px]'}`}
                >
                  {/* Lớp nguồn: offset + zoom (giống crop FFmpeg), rồi flip — khớp thứ tự filter */}
                  <div className="absolute inset-0 overflow-hidden">
                    <div className="absolute inset-0" style={previewVideoLayerStyle.outer}>
                      <div className="absolute inset-0" style={previewVideoLayerStyle.innerFlip}>
                        {previewFrameDataUrl ? (
                          <div
                            className="absolute inset-0 bg-black"
                            style={{
                              backgroundImage: `url(${previewFrameDataUrl})`,
                              backgroundSize: 'contain',
                              backgroundPosition: 'center',
                              backgroundRepeat: 'no-repeat',
                              ...previewVideoLayerStyle.clip,
                            }}
                          />
                        ) : (
                          <div
                            className={`absolute inset-0 ${
                              previewBackdrop === 'cinema'
                                ? 'bg-[radial-gradient(circle_at_top,_rgba(244,63,94,0.18),_transparent_38%),linear-gradient(135deg,_#0f172a,_#020617)]'
                                : previewBackdrop === 'checker'
                                  ? 'bg-[repeating-conic-gradient(#475569_0%_25%,#0f172a_0%_50%)] bg-[length:18px_18px]'
                                  : 'bg-black'
                            }`}
                          />
                        )}
                      </div>
                    </div>
                  </div>

                  {editingRenderProfile.video.background_blur ? (
                    <div className="pointer-events-none absolute inset-0 z-[4] bg-[radial-gradient(circle_at_50%_40%,rgba(148,163,184,0.18),transparent_42%)] blur-2xl transition-all duration-300" />
                  ) : null}
                  {editingRenderProfile.video.blur_regions.map((region, index) => (
                    <div
                      key={`preview-blur-${index}`}
                      className="absolute z-[8] rounded border border-dashed border-white/20 bg-white/10 backdrop-blur-md transition-all duration-300"
                      style={{
                        left: `${region.x}%`,
                        top: `${region.y}%`,
                        width: `${region.w}%`,
                        height: `${region.h}%`,
                      }}
                    />
                  ))}
                  {overlayThirds ? (
                    <div
                      className="pointer-events-none absolute inset-0 z-[10] opacity-[0.42]"
                      style={{
                        backgroundImage: `
                          linear-gradient(to right, rgba(255,255,255,0.24) 1px, transparent 1px),
                          linear-gradient(to bottom, rgba(255,255,255,0.24) 1px, transparent 1px)
                        `,
                        backgroundSize: '33.333% 33.333%',
                      }}
                      aria-hidden
                    />
                  ) : null}
                  {overlaySafeArea ? (
                    <div
                      className={`pointer-events-none absolute z-[11] rounded-[14px] border border-dashed border-amber-400/75 ${
                        editingRenderProfile.video.orientation === 'vertical' ? 'inset-[6%]' : 'inset-[4%]'
                      }`}
                      aria-hidden
                    />
                  ) : null}
                  {editingRenderProfile.logo.enabled ? (
                    <div
                      className={`absolute z-20 transition-all duration-300 ${editingRenderProfile.logo.position === 'top-right' ? 'right-4 top-4' : ''} ${editingRenderProfile.logo.position === 'top-left' ? 'left-4 top-4' : ''} ${editingRenderProfile.logo.position === 'bottom-right' ? 'bottom-4 right-4' : ''} ${editingRenderProfile.logo.position === 'bottom-left' ? 'bottom-4 left-4' : ''}`}
                      style={
                        editingRenderProfile.logo.position === 'manual'
                          ? { left: `${editingRenderProfile.logo.x ?? 10}%`, top: `${editingRenderProfile.logo.y ?? 10}%` }
                          : undefined
                      }
                    >
                      <div
                        className="rounded-full border border-white/15 bg-white/15 px-3 py-1 text-[10px] font-semibold uppercase tracking-[0.2em] text-white transition-all duration-300"
                        style={{
                          opacity: editingRenderProfile.logo.opacity,
                          transform: `scale(${editingRenderProfile.logo.scale})`,
                        }}
                      >
                        Logo
                      </div>
                    </div>
                  ) : null}
                  {editingRenderProfile.subtitle.enabled ? (
                    <div
                      className={
                        editingRenderProfile.subtitle.position === 'manual'
                          ? 'absolute z-30 max-h-[42%] max-w-[92%] overflow-y-auto transition-all duration-300'
                          : `absolute left-4 right-4 z-30 max-h-[42%] overflow-y-auto text-center transition-all duration-300 ${
                              editingRenderProfile.subtitle.position === 'top'
                                ? 'top-6'
                                : editingRenderProfile.subtitle.position === 'center'
                                  ? 'top-1/2 -translate-y-1/2'
                                  : 'bottom-6'
                            }`
                      }
                      style={{
                        ...(editingRenderProfile.subtitle.position === 'manual'
                          ? {
                              left: `${((editingRenderProfile.subtitle.x ?? 960) / 1920) * 100}%`,
                              top: `${((editingRenderProfile.subtitle.y ?? 900) / 1080) * 100}%`,
                              transform: 'translate(-50%, -50%)',
                            }
                          : {}),
                        color: editingRenderProfile.subtitle.font_color,
                        fontSize: `${Math.max(editingRenderProfile.subtitle.font_size / (previewExpanded ? 2 : 2.5), 12)}px`,
                        fontFamily: editingRenderProfile.subtitle.font_family,
                        fontWeight: editingRenderProfile.subtitle.bold ? 700 : 500,
                        textAlign: editingRenderProfile.subtitle.alignment,
                        textShadow: `0 0 ${editingRenderProfile.subtitle.outline_width * 2}px ${editingRenderProfile.subtitle.outline_color}`,
                        whiteSpace: 'pre-wrap',
                        wordBreak: 'break-word',
                      }}
                    >
                      {previewSubtitleText}
                    </div>
                  ) : null}
                </div>
              </div>
            </div>

            {!previewExpanded ? (
              <>
                <div className="mt-5 space-y-3">
                  {[
                    ['Default voice', editingRenderProfile.tts.voice_id || 'auto'],
                    ['Sync', `${editingRenderProfile.sync.pre_slow_ratio} / ${editingRenderProfile.sync.silence_threshold_db} dB`],
                    ['Logo', editingRenderProfile.logo.enabled ? editingRenderProfile.logo.position : 'off'],
                    ['Lip sync', editingRenderProfile.lip_sync.enabled ? editingRenderProfile.lip_sync.model : 'off'],
                    ['Target lang', editingRenderProfile.translation.target_lang || '-'],
                    ['Enabled', editingRenderProfile.enabled === false ? 'off' : 'on'],
                  ].map(([label, value]) => (
                    <div key={label} className="flex items-center justify-between rounded-2xl border border-slate-200 bg-app-muted px-4 py-3 text-sm">
                      <span className="text-slate-500">{label}</span>
                      <span className="max-w-[200px] truncate font-semibold text-slate-900">{value}</span>
                    </div>
                  ))}
                </div>

                <button type="button" disabled={saving} onClick={() => void saveRenderProfile()} className="mt-5 w-full flex items-center justify-center gap-2 rounded-lg bg-primary px-4 py-2.5 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-60">
                  {saving ? <LoaderCircle size={16} className="animate-spin" /> : <Wand2 size={16} />}
                  {saving ? 'Saving...' : 'Save Render Profile'}
                </button>
              </>
            ) : null}
          </aside>
        </div>
      </div>
    </div>
  );
};

export const RenderStudioPage: React.FC = () => {
  const { profileId } = useParams<{ profileId: string }>();
  if (profileId) {
    return <RenderStudioEditorPage />;
  }
  return <RenderStudioListPage />;
};
