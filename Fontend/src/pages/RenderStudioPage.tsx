import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { SkeletonCards, SkeletonPanel } from '../components/ui';
import {
  ArrowLeft,
  Film,
  Plus,
  RefreshCw,
  Save,
  Trash2,
} from '../components/icons';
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
import {
  STROKE_PRESETS,
  strokePresetPx,
  activeStrokePreset,
} from '../lib/subtitleStrokePresets';
import { useRenderCropEditor } from './render-studio/useRenderCropEditor';

type VoiceItem = {
  id?: string | number;
  voice_id?: string;
  name?: string;
  lang?: string;
  language?: string;
  provider?: string;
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
    <div className="space-y-4">
      <div className="flex justify-end">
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
            className="rounded-lg border border-border bg-surface px-4 py-2 text-sm font-medium text-content shadow-sm transition-all hover:bg-surface-muted"
          >
            <RefreshCw size={14} className="mr-2 inline-block" />
            Refresh
          </button>
        </div>
      </div>

      {error ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {error}
        </div>
      ) : null}

      {loading ? (
        <SkeletonCards count={6} />
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {renderProfiles.length === 0 ? (
            <div className="card col-span-full border-dashed p-8 text-center">
              <p className="text-base font-semibold text-content">Chưa có render profile</p>
              <p className="mt-2 text-sm text-content-subtle">Tạo profile trước để Dashboard có cấu hình render khi chạy job.</p>
              <div className="mt-5 flex flex-wrap justify-center gap-2">
                <button type="button" onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')} className="rounded-lg border border-border bg-surface px-4 py-2 text-sm font-semibold text-content hover:bg-surface-muted">Create Default Profile</button>
                <button type="button" onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')} className="rounded-lg border border-primary/30 bg-primary/10 px-4 py-2 text-sm font-semibold text-primary hover:bg-primary/20">Create TikTok 9:16 Profile</button>
                <button type="button" onClick={() => onNewProfile ? onNewProfile() : navigate('/render-studio/new')} className="rounded-lg border border-border bg-surface px-4 py-2 text-sm font-semibold text-content hover:bg-surface-muted">Create YouTube 16:9 Profile</button>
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
                  <p className="text-base font-semibold text-content">{profile.name}</p>
                  <p className="mt-1 text-xs uppercase tracking-[0.18em] text-content-subtle">
                    {profile.video.output_scale}p • {profile.video.orientation}
                  </p>
                </div>
                <Film size={18} className="text-content-subtle" />
              </div>
              <div className="mt-4 space-y-2 text-sm text-content-muted">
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
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const previewSubtitleText = 'Đây là dòng phụ đề mẫu — kiểm tra độ dài và độ tương phản trên nền video.';
  const previewBackdrop: 'cinema' | 'checker' | 'solid' = 'cinema';
  const [cropEditMode, setCropEditMode] = useState(false);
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
  const previewVideoFileRef = useRef<File | null>(null);
  const previewVideoInputRef = useRef<HTMLInputElement | null>(null);
  const cropEditorFrameDataUrl = previewFrameDataUrl ?? 'data:image/gif;base64,R0lGODlhAQABAAAAACw=';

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



  const {
    previewFrameRef,
    previewBox,
    cropPreviewInfo,
    previewFrameImageStyle,
    cropEditorGeometry,
    cropEditorImageStyle,
    cropEditorBoxStyle,
    cropEditorFrameRef,
    startCropDrag,
    moveCropDrag,
    stopCropDrag,
  } = useRenderCropEditor({
    editingRenderProfile,
    setEditingRenderProfile,
    previewVideoMeta,
    previewOutputPx,
    loading,
  });


  const logoManualStyle = useMemo((): React.CSSProperties | undefined => {
    if (!editingRenderProfile || editingRenderProfile.logo.position !== 'manual') {
      return undefined;
    }
    return {
      left: `${((editingRenderProfile.logo.x ?? 10) / previewOutputPx.w) * 100}%`,
      top: `${((editingRenderProfile.logo.y ?? 10) / previewOutputPx.h) * 100}%`,
    };
  }, [editingRenderProfile, previewOutputPx.h, previewOutputPx.w]);

  const subtitleManualStyle = useMemo((): React.CSSProperties => {
    if (!editingRenderProfile || editingRenderProfile.subtitle.position !== 'manual') {
      return {};
    }
    return {
      left: previewOutputPx.w > 0 ? `${((editingRenderProfile.subtitle.x ?? 960) / previewOutputPx.w) * 100}%` : '50%',
      top: previewOutputPx.h > 0 ? `${((editingRenderProfile.subtitle.y ?? 900) / previewOutputPx.h) * 100}%` : '50%',
      transform: 'translate(-50%, -50%)',
    };
  }, [editingRenderProfile, previewOutputPx.h, previewOutputPx.w]);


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


    const outer: React.CSSProperties = {
      transform: `translate(${txPx}px, ${tyPx}px) scale(${scale})`,
      transformOrigin: 'center center',
      willChange: 'transform',
    };
    const innerFlip: React.CSSProperties = v.flip
      ? { transform: 'scaleX(-1)', transformOrigin: 'center center' }
      : {};
    const clip: React.CSSProperties = {};

    return { outer, innerFlip, clip };
  }, [
    editingRenderProfile,
    previewOutputPx.w,
    previewOutputPx.h,
    previewBox.w,
    previewBox.h,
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

  const applyCropPreset = (preset: '9:16' | '16:9' | '1:1' | 'clear') => {
    setEditingRenderProfile((current) => {
      if (!current) return current;
      const outputScale = current.video.output_scale || 1080;
      if (preset === 'clear') {
        return { ...current, video: { ...current.video, crop_w: null, crop_h: null, crop_x: null, crop_y: null } };
      }
      const dimensions = preset === '9:16'
        ? { crop_w: Math.round((outputScale * 9) / 16), crop_h: outputScale, crop_x: 0, crop_y: 0 }
        : preset === '16:9'
          ? { crop_w: outputScale, crop_h: Math.round((outputScale * 9) / 16), crop_x: 0, crop_y: 0 }
          : { crop_w: outputScale, crop_h: outputScale, crop_x: 0, crop_y: 0 };
      return { ...current, video: { ...current.video, ...dimensions } };
    });
  };

  const applyShortfilmSubtitlePreset = () => {
    setEditingRenderProfile((current) => current ? {
      ...current,
      subtitle: {
        ...current.subtitle,
        enabled: true,
        font_family: current.subtitle.font_family || 'Arial',
        font_size: 56,
        font_color: '#FFFFFF',
        outline_color: '#000000',
        outline_width: 5,
        shadow: 2,
        bold: true,
        position: 'bottom',
        alignment: 'center',
        margin_l: 30,
        margin_r: 30,
        margin_v: 90,
      },
    } : current);
  };

  const saveRenderProfile = async () => {
    if (!editingRenderProfile) {
      return;
    }
    setSaving(true);
    setMessage(null);
    setError(null);
    const payload = ensureTierConfigs(editingRenderProfile);
    const { id, name, enabled, config: _config, ...config } = payload as RenderProfile & { config?: unknown };
    void _config;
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
      if (onBack) { onBack(); } else { navigate('/render-studio'); }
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
    event.target.value = '';
    await captureFrameFromStoredFile(previewCaptureTime);
  };

  const clearPreviewVideoFrame = () => {
    previewVideoFileRef.current = null;
    setPreviewFrameDataUrl(null);
    setPreviewVideoMeta(null);
    setPreviewVideoErr(null);
  };

  if (loading || !editingRenderProfile) {
    return (
      <SkeletonPanel lines={8} />
    );
  }

  return (
    <div className="flex h-[calc(100vh-96px)] min-h-[720px] flex-col overflow-hidden">
      <div className="mb-4 flex shrink-0 flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <button
            type="button"
            onClick={() => navigate('/render-studio')}
            className="mb-2 inline-flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm font-medium text-content shadow-sm transition-all hover:bg-surface-muted"
          >
            <ArrowLeft size={16} />
            Back to Render Studio
          </button>
          <h1 className="heading-1">{editingRenderProfile.name}</h1>
          <p className="mt-1 text-sm text-content-subtle">Chỉnh thiết lập bên trái và xem preview cố định bên phải.</p>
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
              className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2 text-sm font-medium text-rose-600 dark:text-rose-300 transition-all hover:bg-rose-500/15"
            >
              <Trash2 size={14} className="mr-2 inline-block" />
              Delete
            </button>
          ) : null}
        </div>
      </div>

      {error ? <div className="mb-3 shrink-0 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">{error}</div> : null}
      {message ? <div className="mb-3 shrink-0 rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">{message}</div> : null}

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-6 overflow-hidden xl:grid-cols-[40fr_60fr]">
        <section className="card min-h-0 overflow-hidden p-0">
          <div className="border-b border-border px-5 py-4">
            <p className="text-xs font-black uppercase tracking-[0.2em] text-content-subtle">Settings</p>
            <h2 className="mt-1 text-base font-semibold text-content">Render profile controls</h2>
          </div>
          <div className="h-full space-y-4 overflow-y-auto px-5 py-5 pb-24">
            <div className="rounded-2xl border border-border bg-surface p-5">
              <h3 className="mb-4 text-sm font-bold text-content">General</h3>
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Profile Name</label>
                  <input value={editingRenderProfile.name} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, name: event.target.value } : current)} className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm" />
                </div>
                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Target Language</label>
                  <input value={editingRenderProfile.translation.target_lang} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, translation: { ...current.translation, target_lang: event.target.value } } : current)} className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm" />
                </div>
                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Final Speed</label>
                  <input type="number" step="0.1" value={editingRenderProfile.final_speed} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, final_speed: Number(event.target.value) || 1 } : current)} className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm" />
                </div>
                <label className="flex items-center gap-3 rounded-lg border border-border bg-surface-muted px-4 py-3 text-sm text-content">
                  <input type="checkbox" checked={editingRenderProfile.enabled ?? true} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, enabled: event.target.checked } : current)} className="h-4 w-4 rounded border-border-strong text-primary" />
                  <span className="font-medium">Profile enabled</span>
                </label>
              </div>
              <textarea value={editingRenderProfile.description || ''} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, description: event.target.value } : current)} className="mt-4 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm" rows={2} placeholder="Description" />
            </div>

            <div className="rounded-2xl border border-border bg-surface p-5">
              <div className="mb-4 flex items-center justify-between gap-3">
                <h3 className="text-sm font-bold text-content">Output & Crop</h3>
                <button type="button" onClick={() => applyCropPreset('clear')} className="text-xs font-semibold text-content-subtle hover:text-content">Clear crop</button>
              </div>
              <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Output Scale</label>
                  <select value={editingRenderProfile.video.output_scale} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'output_scale', 720)} className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm">
                    <option value={480}>480p</option><option value={720}>720p</option><option value={1080}>1080p</option>
                  </select>
                </div>
                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Orientation</label>
                  <select value={editingRenderProfile.video.orientation} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, orientation: event.target.value as 'horizontal' | 'vertical' } } : current)} className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm">
                    <option value="horizontal">Horizontal 16:9</option><option value="vertical">Vertical 9:16</option>
                  </select>
                </div>
                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-content">Zoom</label>
                  <input type="number" step="0.1" value={editingRenderProfile.video.zoom} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'zoom', 1)} className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm" />
                </div>
              </div>
              <div className="mt-4 grid grid-cols-4 gap-2">
                {(['9:16', '16:9', '1:1'] as const).map((preset) => <button key={preset} type="button" onClick={() => applyCropPreset(preset)} className="rounded-lg border border-border bg-surface-muted px-2 py-2 text-xs font-bold text-content hover:bg-surface-muted">{preset}</button>)}
                <button type="button" onClick={() => applyCropPreset('clear')} className="rounded-lg border border-border bg-surface px-2 py-2 text-xs font-bold text-content-subtle hover:bg-surface-muted">Auto</button>
              </div>
              <div className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-4">
                <div><label className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-content-subtle">Crop W</label><input type="number" value={editingRenderProfile.video.crop_w ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_w', 0)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" placeholder="auto" /></div>
                <div><label className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-content-subtle">Crop H</label><input type="number" value={editingRenderProfile.video.crop_h ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_h', 0)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" placeholder="auto" /></div>
                <div><label className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-content-subtle">Crop X</label><input type="number" value={editingRenderProfile.video.crop_x ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_x', 0)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" placeholder="0" /></div>
                <div><label className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-content-subtle">Crop Y</label><input type="number" value={editingRenderProfile.video.crop_y ?? ''} onChange={updateRenderNumberField(setEditingRenderProfile, 'video', 'crop_y', 0)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" placeholder="0" /></div>
              </div>
              <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-3">
                <label className="flex items-center gap-2 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.video.flip} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, flip: event.target.checked } } : current)} /> Flip</label>
                <label className="flex items-center gap-2 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.video.background_blur} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, background_blur: event.target.checked } } : current)} /> Background blur</label>
              </div>
            </div>

            <div className="rounded-2xl border border-border bg-surface p-5">
              <div className="mb-4 flex items-center justify-between gap-3">
                <h3 className="text-sm font-bold text-content">Blur zones</h3>
                <button type="button" onClick={() => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, blur_regions: [...current.video.blur_regions, { x: 10, y: 10, w: 30, h: 10, sigma: 14 }] } } : current)} className="rounded-lg border border-orange-500/30 bg-orange-500/10 px-3 py-1.5 text-xs font-semibold text-orange-700 dark:text-orange-300 hover:bg-orange-100">Add blur zone</button>
              </div>
              <div className="space-y-3">
                {editingRenderProfile.video.blur_regions.length === 0 ? <p className="rounded-xl border border-dashed border-border-strong bg-surface-muted px-4 py-4 text-center text-sm text-content-subtle">Chưa có blur zone.</p> : null}
                {editingRenderProfile.video.blur_regions.map((region, index) => (
                  <div key={`blur-${index}`} className="rounded-xl border border-border bg-surface-muted p-3">
                    <div className="mb-2 flex items-center justify-between"><span className="text-xs font-bold text-content-muted">Zone {index + 1}</span><button type="button" onClick={() => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, blur_regions: current.video.blur_regions.filter((_, regionIndex) => regionIndex !== index) } } : current)} className="text-xs font-semibold text-rose-600 dark:text-rose-300">Remove</button></div>
                    <div className="grid grid-cols-5 gap-2">{(['x', 'y', 'w', 'h', 'sigma'] as const).map((field) => <input key={field} type="number" aria-label={`Blur ${field}`} value={region[field]} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, video: { ...current.video, blur_regions: current.video.blur_regions.map((item, regionIndex) => regionIndex === index ? { ...item, [field]: Number(event.target.value) || 0 } : item) } } : current)} className="w-full rounded-lg border border-border bg-surface px-2 py-2 text-xs shadow-sm" />)}</div>
                  </div>
                ))}
              </div>
            </div>

            <div className="rounded-2xl border border-border bg-surface p-5">
              <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                <h3 className="text-sm font-bold text-content">Subtitle</h3>
                <button type="button" onClick={applyShortfilmSubtitlePreset} className="rounded-lg border border-primary bg-primary px-3 py-2 text-xs font-bold text-white shadow-sm hover:bg-primary">Shortfilm bold outline</button>
              </div>
              <label className="mb-4 flex items-center gap-3 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.subtitle.enabled} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, enabled: event.target.checked } } : current)} /> <span className="font-semibold">Enable subtitles</span></label>
              {editingRenderProfile.subtitle.enabled ? <div className="space-y-4">
                <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Font</label><input value={editingRenderProfile.subtitle.font_family} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, font_family: event.target.value } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Size</label><input type="number" value={editingRenderProfile.subtitle.font_size} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'font_size', 24)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <label className="flex items-center gap-2 pt-6 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.subtitle.bold} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, bold: event.target.checked } } : current)} /> Bold</label>
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Fill</label><input type="color" value={editingRenderProfile.subtitle.font_color} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, font_color: event.target.value } } : current)} className="h-10 w-full rounded-lg border border-border" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Outline</label><input type="color" value={editingRenderProfile.subtitle.outline_color} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, outline_color: event.target.value } } : current)} className="h-10 w-full rounded-lg border border-border" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Outline Width</label><input type="number" value={editingRenderProfile.subtitle.outline_width} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'outline_width', 2)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Shadow</label><input type="number" value={editingRenderProfile.subtitle.shadow ?? 2} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'shadow', 2)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-[13px] font-medium text-content">Stroke preset</span>
                  {STROKE_PRESETS.map((preset) => {
                    const fontSize = editingRenderProfile.subtitle.font_size || 24;
                    const isActive =
                      activeStrokePreset(editingRenderProfile.subtitle.outline_width ?? 0, fontSize) === preset.id;
                    const className = isActive
                      ? 'rounded-lg border border-primary bg-primary px-3 py-2 text-xs font-bold text-white shadow-sm'
                      : 'rounded-lg border border-border bg-surface px-3 py-2 text-xs font-semibold text-content hover:bg-surface-muted';
                    return (
                      <button
                        key={preset.id}
                        type="button"
                        aria-pressed={isActive}
                        className={className}
                        onClick={() =>
                          setEditingRenderProfile((current) =>
                            current
                              ? {
                                  ...current,
                                  subtitle: {
                                    ...current.subtitle,
                                    outline_width: strokePresetPx(
                                      preset.id,
                                      current.subtitle.font_size || 24,
                                    ),
                                  },
                                }
                              : current,
                          )
                        }
                      >
                        {preset.label}
                      </button>
                    );
                  })}
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Position</label><select value={editingRenderProfile.subtitle.position} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, position: event.target.value as RenderProfile['subtitle']['position'] } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm"><option value="bottom">Bottom</option><option value="top">Top</option><option value="center">Center</option><option value="manual">Manual</option></select></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Align</label><select value={editingRenderProfile.subtitle.alignment} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, alignment: event.target.value as RenderProfile['subtitle']['alignment'] } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm"><option value="center">Center</option><option value="left">Left</option><option value="right">Right</option></select></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">X</label><input type="number" value={editingRenderProfile.subtitle.x ?? 960} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'x', 960)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Y</label><input type="number" value={editingRenderProfile.subtitle.y ?? 900} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'y', 900)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-5">
                  <label className="flex items-center gap-2 pt-6 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.subtitle.italic ?? false} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, italic: event.target.checked } } : current)} /> Italic</label>
                  <label className="flex items-center gap-2 pt-6 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.subtitle.underline ?? false} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, underline: event.target.checked } } : current)} /> Underline</label>
                  <label className="flex items-center gap-2 pt-6 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.subtitle.strikeout ?? false} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, strikeout: event.target.checked } } : current)} /> Strikeout</label>
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Secondary Color</label><input type="color" value={editingRenderProfile.subtitle.secondary_color ?? '#000000'} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, secondary_color: event.target.value } } : current)} className="h-10 w-full rounded-lg border border-border" /></div>
                  <div className="space-y-1">
                    <label className="mb-1.5 block text-[13px] font-medium text-content">Back Color & Opacity</label>
                    <div className="flex gap-2 items-center">
                      <input 
                        type="color" 
                        value={(() => {
                          const c = editingRenderProfile.subtitle.back_color ?? '#80000000';
                          if (c.startsWith('#') && c.length === 9) {
                            return '#' + c.slice(3);
                          }
                          return c.slice(0, 7) || '#000000';
                        })()} 
                        onChange={(event) => setEditingRenderProfile((current) => {
                          if (!current) return current;
                          const currentBack = current.subtitle.back_color ?? '#80000000';
                          const alpha = currentBack.startsWith('#') && currentBack.length === 9 ? currentBack.slice(1, 3) : '80';
                          return { 
                            ...current, 
                            subtitle: { 
                              ...current.subtitle, 
                              back_color: `#${alpha}${event.target.value.slice(1)}` 
                            } 
                          };
                        })} 
                        className="h-10 w-16 shrink-0 rounded-lg border border-border" 
                      />
                      <div className="flex-1 flex flex-col justify-center">
                        <input 
                          type="range" 
                          min="0" 
                          max="255" 
                          value={(() => {
                            const c = editingRenderProfile.subtitle.back_color ?? '#80000000';
                            if (c.startsWith('#') && c.length === 9) {
                              return parseInt(c.slice(1, 3), 16);
                            }
                            return 128;
                          })()} 
                          onChange={(event) => setEditingRenderProfile((current) => {
                            if (!current) return current;
                            const c = current.subtitle.back_color ?? '#80000000';
                            const rgb = c.startsWith('#') && c.length === 9 ? c.slice(3) : (c.startsWith('#') ? c.slice(1) : '000000');
                            const newAlpha = Number(event.target.value).toString(16).padStart(2, '0').toUpperCase();
                            return {
                              ...current,
                              subtitle: {
                                ...current.subtitle,
                                back_color: `#${newAlpha}${rgb}`
                              }
                            };
                          })} 
                          className="h-1.5 w-full cursor-pointer appearance-none rounded-lg bg-surface-muted" 
                        />
                        <span className="text-[10px] text-content-subtle mt-1">
                          Opacity: {Math.round(((() => {
                            const c = editingRenderProfile.subtitle.back_color ?? '#80000000';
                            if (c.startsWith('#') && c.length === 9) {
                              return parseInt(c.slice(1, 3), 16);
                            }
                            return 128;
                          })() / 255) * 100)}%
                        </span>
                      </div>
                    </div>
                  </div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Border Style</label><select value={editingRenderProfile.subtitle.border_style ?? 1} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, subtitle: { ...current.subtitle, border_style: Number(event.target.value) || 1 } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm"><option value={1}>Outline</option><option value={3}>Opaque box</option><option value={4}>Opaque box + outline</option></select></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Encoding</label><input type="number" value={editingRenderProfile.subtitle.encoding ?? 1} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'encoding', 1)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Scale X</label><input type="number" step="1" value={editingRenderProfile.subtitle.scale_x ?? 100} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'scale_x', 100)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Scale Y</label><input type="number" step="1" value={editingRenderProfile.subtitle.scale_y ?? 100} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'scale_y', 100)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Spacing</label><input type="number" step="0.1" value={editingRenderProfile.subtitle.spacing ?? 0} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'spacing', 0)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                  <div><label className="mb-1.5 block text-[13px] font-medium text-content">Angle</label><input type="number" step="0.1" value={editingRenderProfile.subtitle.angle ?? 0} onChange={updateRenderNumberField(setEditingRenderProfile, 'subtitle', 'angle', 0)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                </div>
              </div> : <p className="rounded-xl border border-dashed border-border-strong bg-surface-muted px-4 py-4 text-sm text-content-subtle">Subtitles are disabled.</p>}
            </div>

            <div className="rounded-2xl border border-border bg-surface p-5">
              <h3 className="mb-4 text-sm font-bold text-content">Audio & Sync</h3>
              <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Workflow</label><select aria-label="Workflow" value={editingRenderProfile.workflow.mode} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, workflow: { mode: event.target.value as RenderProfile['workflow']['mode'] } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm"><option value="tts_dubbed">Lồng tiếng TTS</option><option value="subtitle_only">Chỉ phụ đề</option></select></div>
                {editingRenderProfile.workflow.mode === 'subtitle_only' ? <p className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 md:col-span-2">Workflow Chỉ phụ đề sẽ bỏ qua TTS/QC, giữ âm thanh gốc của clip và chỉ burn phụ đề dịch vào video.</p> : null}
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">TTS Engine</label><select aria-label="TTS Engine" disabled={editingRenderProfile.workflow.mode === 'subtitle_only'} value={editingRenderProfile.tts.engine || 'tiktok'} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, engine: event.target.value as RenderProfile['tts']['engine'] } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm disabled:bg-surface-muted disabled:text-content-subtle"><option value="tiktok">TikTok</option><option value="edge">Edge</option><option value="gtts">gTTS</option><option value="f5">F5</option></select></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Default Voice</label><select aria-label="Default Voice" disabled={editingRenderProfile.workflow.mode === 'subtitle_only'} value={editingRenderProfile.tts.voice_id || 'auto'} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, voice_id: event.target.value } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm disabled:bg-surface-muted disabled:text-content-subtle"><option value="auto">Auto</option>{voices.map((voice) => { const voiceId = voice.voice_id || String(voice.id ?? ''); const language = voice.lang || voice.language; return voiceId ? <option key={voiceId} value={voiceId}>{voice.name || voiceId}{language ? ` (${language})` : ''}</option> : null; })}</select></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Rate</label><input aria-label="Rate" disabled={editingRenderProfile.workflow.mode === 'subtitle_only'} value={editingRenderProfile.tts.rate} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, rate: event.target.value } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm disabled:bg-surface-muted disabled:text-content-subtle" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Volume</label><input aria-label="Volume" disabled={editingRenderProfile.workflow.mode === 'subtitle_only'} value={editingRenderProfile.tts.volume} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, tts: { ...current.tts, volume: event.target.value } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm disabled:bg-surface-muted disabled:text-content-subtle" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Pre Slow</label><input type="number" step="0.01" value={editingRenderProfile.sync.pre_slow_ratio} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'pre_slow_ratio', 0.9)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Silence dB</label><input type="number" value={editingRenderProfile.sync.silence_threshold_db} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'silence_threshold_db', -30)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Safe Margin</label><input type="number" step="0.01" value={editingRenderProfile.sync.safe_margin_seconds} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'safe_margin_seconds', 0.1)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Min Speed</label><input type="number" step="0.01" value={editingRenderProfile.sync.min_additional_speed} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'min_additional_speed', 0.85)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Max Speed</label><input type="number" step="0.01" value={editingRenderProfile.sync.max_additional_speed} onChange={updateRenderNumberField(setEditingRenderProfile, 'sync', 'max_additional_speed', 1.15)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
              </div>
              <label className="mt-4 flex items-center gap-3 text-sm text-content"><input type="checkbox" disabled={editingRenderProfile.workflow.mode === 'subtitle_only'} checked={editingRenderProfile.lip_sync.enabled} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, lip_sync: { ...current.lip_sync, enabled: event.target.checked } } : current)} /> Enable lip sync</label>
            </div>

            <div className="rounded-2xl border border-border bg-surface p-5">
              <h3 className="mb-4 text-sm font-bold text-content">Logo</h3>
              <label className="mb-4 flex items-center gap-3 text-sm text-content"><input type="checkbox" checked={editingRenderProfile.logo.enabled} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, logo: { ...current.logo, enabled: event.target.checked } } : current)} /> Enable logo</label>
              <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                <div className="md:col-span-3"><label className="mb-1.5 block text-[13px] font-medium text-content">Logo Path</label><input value={editingRenderProfile.logo.path} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, logo: { ...current.logo, path: event.target.value } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Position</label><select value={editingRenderProfile.logo.position} onChange={(event) => setEditingRenderProfile((current) => current ? { ...current, logo: { ...current.logo, position: event.target.value as RenderProfile['logo']['position'] } } : current)} className="w-full rounded-lg border border-border px-3 py-2 text-sm"><option value="top-right">Top Right</option><option value="top-left">Top Left</option><option value="bottom-right">Bottom Right</option><option value="bottom-left">Bottom Left</option><option value="manual">Manual</option></select></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Scale</label><input type="number" step="0.1" value={editingRenderProfile.logo.scale} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'scale', 0.4)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Opacity</label><input type="number" step="0.1" value={editingRenderProfile.logo.opacity} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'opacity', 0.6)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">X</label><input type="number" value={editingRenderProfile.logo.x ?? 10} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'x', 10)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
                <div><label className="mb-1.5 block text-[13px] font-medium text-content">Y</label><input type="number" value={editingRenderProfile.logo.y ?? 10} onChange={updateRenderNumberField(setEditingRenderProfile, 'logo', 'y', 10)} className="w-full rounded-lg border border-border px-3 py-2 text-sm" /></div>
              </div>
            </div>

            <div className="rounded-2xl border border-border bg-surface p-5">
              <div className="mb-3 flex items-center justify-between gap-3">
                <h3 className="text-sm font-bold text-content">Advanced</h3>
                <div className="flex gap-2"><button type="button" onClick={() => void copyProfileJson()} className="rounded-lg border border-border bg-surface px-3 py-2 text-xs font-medium text-content">{jsonCopied ? 'Đã copy' : 'Copy JSON'}</button><button type="button" onClick={exportProfileJson} className="rounded-lg border border-border bg-surface px-3 py-2 text-xs font-medium text-content">Export JSON</button></div>
              </div>
              <p className="text-xs text-content-subtle">Thông số kỹ thuật và JSON để kiểm tra khi cần.</p>
            </div>
          </div>
        </section>

        <section className="card flex min-h-0 flex-col overflow-hidden p-0">
          <div className="flex shrink-0 items-center justify-between border-b border-border px-5 py-4">
            <div>
              <p className="text-xs font-black uppercase tracking-[0.2em] text-content-subtle">Live Preview</p>
              <h2 className="mt-1 text-base font-semibold text-content">Video frame review</h2>
            </div>
            <div className="flex items-center gap-2">
              <input ref={previewVideoInputRef} type="file" accept="video/*" className="hidden" onChange={(e) => void onPreviewVideoFileSelected(e)} />
              <button type="button" disabled={previewVideoBusy} onClick={() => previewVideoInputRef.current?.click()} className="rounded-lg border border-border bg-surface px-3 py-2 text-xs font-semibold text-content hover:bg-surface-muted disabled:opacity-60">{previewVideoBusy ? 'Đang cắt…' : 'Upload video'}</button>
              {previewFrameDataUrl ? <button type="button" onClick={clearPreviewVideoFrame} className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs font-semibold text-rose-600 dark:text-rose-300">Bỏ frame</button> : null}
            </div>
          </div>

          <div className="min-h-0 flex-1 overflow-hidden bg-primary p-5">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-3 text-xs text-primary-contrast">
              <div className="flex flex-wrap items-center gap-2">
                <span className="rounded-full bg-surface/10 px-3 py-1 font-semibold">{previewOutputPx.label}px</span>
                <span className="rounded-full bg-surface/10 px-3 py-1 font-semibold">{previewOutputPx.aspect}</span>
                <span className="rounded-full bg-sky-500/20 px-3 py-1 font-semibold text-sky-100">{cropPreviewInfo.label}</span>
                <span className="rounded-full bg-sky-500/20 px-3 py-1 font-semibold text-sky-100">{cropPreviewInfo.note}</span>
                {cropEditMode ? <span className="rounded-full bg-amber-500/20 px-3 py-1 font-semibold text-amber-100">Crop edit mode</span> : null}
                {previewVideoMeta ? <span className="max-w-[260px] truncate rounded-full bg-emerald-500/20 px-3 py-1 font-semibold text-emerald-100" title={previewVideoMeta.fileName}>{previewVideoMeta.fileName}</span> : null}
              </div>
              <div className="flex items-center gap-3">
                <button type="button" onClick={() => setCropEditMode((value) => !value)} className="rounded-full bg-surface/10 px-3 py-1 font-semibold text-white hover:bg-surface/15">
                  {cropEditMode ? 'Review output' : 'Edit crop'}
                </button>
                <label className="flex items-center gap-1"><input type="checkbox" checked={overlaySafeArea} onChange={(event) => setOverlaySafeArea(event.target.checked)} /> Safe</label>
                <label className="flex items-center gap-1"><input type="checkbox" checked={overlayThirds} onChange={(event) => setOverlayThirds(event.target.checked)} /> Grid</label>
              </div>
            </div>
            {previewVideoMeta && previewVideoMeta.durationSec > 0 ? (
              <div className="mb-3 flex items-center gap-3 text-xs text-primary-contrast">
                <span className="shrink-0">Frame {previewCaptureTime.toFixed(2)}s</span>
                <input type="range" min={0} max={Math.max(0.05, previewVideoMeta.durationSec - 0.05)} step={0.05} value={Math.min(previewCaptureTime, previewVideoMeta.durationSec - 0.05)} onChange={(e) => setPreviewCaptureTime(Number(e.target.value))} className="w-full accent-primary" />
                <button type="button" disabled={previewVideoBusy} onClick={() => void captureFrameFromStoredFile(previewCaptureTime)} className="shrink-0 rounded-lg bg-surface/10 px-3 py-1 font-semibold text-white disabled:opacity-60">Lấy frame</button>
              </div>
            ) : null}
            {previewVideoErr ? <p className="mb-3 rounded-lg bg-rose-500/10 px-3 py-2 text-xs text-rose-100">{previewVideoErr}</p> : null}

            <div className="flex h-[calc(100%-52px)] min-h-[420px] items-center justify-center overflow-hidden rounded-3xl border border-white/10 bg-black p-4">
              <div
                ref={previewFrameRef}
                className={`relative max-h-full overflow-hidden rounded-[24px] border border-white/10 bg-black shadow-2xl ${editingRenderProfile.video.orientation === 'horizontal' ? 'aspect-video w-full max-w-[920px]' : 'aspect-[9/16] h-full max-h-[760px]'}`}
              >
                <div className="absolute inset-0 overflow-hidden">
                  <div className="absolute inset-0" style={cropEditMode ? undefined : previewVideoLayerStyle.outer}>
                    <div className="absolute inset-0" style={cropEditMode ? undefined : previewVideoLayerStyle.innerFlip}>
                      {cropEditMode && cropEditorGeometry ? (
                        <div
                          ref={cropEditorFrameRef}
                          className="absolute inset-0 bg-black"
                          data-crop-editor-frame
                          onPointerMove={moveCropDrag}
                          onPointerUp={stopCropDrag}
                          onPointerCancel={stopCropDrag}
                        >
                          <img src={cropEditorFrameDataUrl} alt="Crop source frame" className="absolute" style={cropEditorImageStyle} />
                          <div className="pointer-events-none absolute inset-0 bg-black/35" />
                          <div className="absolute z-20" style={cropEditorBoxStyle}>
                            <div
                              aria-label="Drag crop box"
                              role="button"
                              tabIndex={0}
                              className="absolute cursor-move rounded-lg border-2 border-sky-300 bg-sky-400/10 shadow-[0_0_0_9999px_rgba(0,0,0,0.35)]"
                              style={{ ...cropEditorGeometry.boxStyle, pointerEvents: 'auto' }}
                            onPointerDown={startCropDrag('move')}
                            onPointerMove={moveCropDrag}
                            onPointerUp={stopCropDrag}
                            onPointerCancel={stopCropDrag}
                          >
                            <span
                              aria-label="Resize crop top left"
                              className="absolute -left-2 -top-2 h-4 w-4 rounded-full border border-white bg-sky-400"
                              onPointerDown={(event) => {
                                event.stopPropagation();
                                startCropDrag('tl')(event);
                              }}
                              onPointerMove={moveCropDrag}
                              onPointerUp={stopCropDrag}
                              onPointerCancel={stopCropDrag}
                            />
                            <span
                              aria-label="Resize crop top right"
                              className="absolute -right-2 -top-2 h-4 w-4 rounded-full border border-white bg-sky-400"
                              onPointerDown={(event) => {
                                event.stopPropagation();
                                startCropDrag('tr')(event);
                              }}
                              onPointerMove={moveCropDrag}
                              onPointerUp={stopCropDrag}
                              onPointerCancel={stopCropDrag}
                            />
                            <span
                              aria-label="Resize crop bottom left"
                              className="absolute -bottom-2 -left-2 h-4 w-4 rounded-full border border-white bg-sky-400"
                              onPointerDown={(event) => {
                                event.stopPropagation();
                                startCropDrag('bl')(event);
                              }}
                              onPointerMove={moveCropDrag}
                              onPointerUp={stopCropDrag}
                              onPointerCancel={stopCropDrag}
                            />
                              <span
                                aria-label="Resize crop bottom right"
                                className="absolute -bottom-2 -right-2 h-4 w-4 rounded-full border border-white bg-sky-400"
                                onPointerDown={(event) => {
                                  event.stopPropagation();
                                  startCropDrag('br')(event);
                                }}
                                onPointerMove={moveCropDrag}
                                onPointerUp={stopCropDrag}
                                onPointerCancel={stopCropDrag}
                              />
                            </div>
                          </div>
                        </div>
                      ) : previewFrameDataUrl ? (
                        <div className="absolute inset-0 overflow-hidden bg-black" style={previewVideoLayerStyle.clip}>
                          <img src={previewFrameDataUrl} alt="Preview frame" className="absolute" style={previewFrameImageStyle} />
                        </div>
                      ) : (
                        <div className={`absolute inset-0 ${previewBackdrop === 'cinema' ? 'bg-[radial-gradient(circle_at_top,_rgba(244,63,94,0.18),_transparent_38%),linear-gradient(135deg,_#0f172a,_#020617)]' : previewBackdrop === 'checker' ? 'bg-[repeating-conic-gradient(#475569_0%_25%,#0f172a_0%_50%)] bg-[length:18px_18px]' : 'bg-black'}`} />
                      )}
                    </div>
                  </div>
                </div>
                {editingRenderProfile.video.blur_regions.map((region, index) => <div key={`preview-blur-${index}`} className="absolute z-[8] rounded border-2 border-orange-400 bg-orange-500/15 backdrop-blur-sm" style={{ left: `${region.x}%`, top: `${region.y}%`, width: `${region.w}%`, height: `${region.h}%` }} />)}
                {overlayThirds ? <div className="pointer-events-none absolute inset-0 z-[10] opacity-[0.42]" style={{ backgroundImage: `linear-gradient(to right, rgba(255,255,255,0.24) 1px, transparent 1px), linear-gradient(to bottom, rgba(255,255,255,0.24) 1px, transparent 1px)`, backgroundSize: '33.333% 33.333%' }} /> : null}
                {overlaySafeArea ? <div className={`pointer-events-none absolute z-[11] rounded-[14px] border border-dashed border-amber-400/75 ${editingRenderProfile.video.orientation === 'vertical' ? 'inset-[6%]' : 'inset-[4%]'}`} /> : null}
                {editingRenderProfile.logo.enabled ? <div className={`absolute z-20 ${editingRenderProfile.logo.position === 'top-right' ? 'right-4 top-4' : ''} ${editingRenderProfile.logo.position === 'top-left' ? 'left-4 top-4' : ''} ${editingRenderProfile.logo.position === 'bottom-right' ? 'bottom-4 right-4' : ''} ${editingRenderProfile.logo.position === 'bottom-left' ? 'bottom-4 left-4' : ''}`} style={logoManualStyle}><div className="rounded-full border border-white/15 bg-surface/15 px-3 py-1 text-[10px] font-semibold uppercase tracking-[0.2em] text-white" style={{ opacity: editingRenderProfile.logo.opacity, transform: `scale(${editingRenderProfile.logo.scale})` }}>Logo</div></div> : null}
                {editingRenderProfile.subtitle.enabled ? (
                  <div
                    className={editingRenderProfile.subtitle.position === 'manual' ? 'absolute z-30 max-w-[92%] text-center' : `absolute left-4 right-4 z-30 text-center ${editingRenderProfile.subtitle.position === 'top' ? 'top-6' : editingRenderProfile.subtitle.position === 'center' ? 'top-1/2 -translate-y-1/2' : 'bottom-6'}`}
                    style={{
                      ...subtitleManualStyle,
                      color: editingRenderProfile.subtitle.font_color,
                      fontSize: `${Math.max(editingRenderProfile.subtitle.font_size / 2, 14)}px`,
                      fontFamily: editingRenderProfile.subtitle.font_family,
                      fontWeight: editingRenderProfile.subtitle.bold ? 800 : 500,
                      fontStyle: editingRenderProfile.subtitle.italic ? 'italic' : 'normal',
                      textDecoration: editingRenderProfile.subtitle.underline ? 'underline' : editingRenderProfile.subtitle.strikeout ? 'line-through' : 'none',
                      textAlign: editingRenderProfile.subtitle.alignment,
                      WebkitTextStroke: (editingRenderProfile.subtitle.border_style === 1 || editingRenderProfile.subtitle.border_style === 4) && editingRenderProfile.subtitle.outline_width > 0 
                        ? `${Math.max(1, editingRenderProfile.subtitle.outline_width / 2)}px ${editingRenderProfile.subtitle.outline_color}` 
                        : 'none',
                      textShadow: (editingRenderProfile.subtitle.border_style === 1 || editingRenderProfile.subtitle.border_style === 4)
                        ? `0 0 ${editingRenderProfile.subtitle.shadow ?? 2}px ${editingRenderProfile.subtitle.outline_color}`
                        : 'none',
                      letterSpacing: `${(editingRenderProfile.subtitle.spacing ?? 0) / 10}px`,
                      transform: `${editingRenderProfile.subtitle.position === 'manual' ? 'translate(-50%, -50%) ' : ''}rotate(${editingRenderProfile.subtitle.angle ?? 0}deg) scale(${editingRenderProfile.subtitle.scale_x ? editingRenderProfile.subtitle.scale_x / 100 : 1}, ${editingRenderProfile.subtitle.scale_y ? editingRenderProfile.subtitle.scale_y / 100 : 1})`,
                      transformOrigin: 'center center',
                      whiteSpace: 'pre-wrap',
                      wordBreak: 'break-word',
                    }}
                  >
                    {editingRenderProfile.subtitle.border_style === 3 || editingRenderProfile.subtitle.border_style === 4 ? (
                      <span
                        style={{
                          display: 'inline-block',
                          padding: '4px 12px',
                          backgroundColor: (() => {
                            const c = editingRenderProfile.subtitle.back_color ?? '#80000000';
                            if (c.startsWith('#') && c.length === 9) {
                              const alpha = c.slice(1, 3);
                              const rgb = c.slice(3);
                              return `#${rgb}${alpha}`;
                            }
                            return c;
                          })(),
                          borderRadius: '4px',
                        }}
                      >
                        {previewSubtitleText}
                      </span>
                    ) : (
                      previewSubtitleText
                    )}
                  </div>
                ) : null}
              </div>
            </div>
          </div>

          <div className="shrink-0 border-t border-border px-5 py-3">
            <p className="mb-2 text-xs font-black uppercase tracking-[0.2em] text-content-subtle">Applied settings</p>
            <div className="flex flex-wrap gap-2 text-xs text-content-muted">
              <span className="rounded-full bg-surface-muted px-3 py-1">{previewOutputPx.label} • {previewOutputPx.aspect}</span>
              <span className="rounded-full bg-surface-muted px-3 py-1">Crop {editingRenderProfile.video.crop_w && editingRenderProfile.video.crop_h ? `${editingRenderProfile.video.crop_w}×${editingRenderProfile.video.crop_h}` : 'auto'}</span>
              <span className="rounded-full bg-surface-muted px-3 py-1">Blur {editingRenderProfile.video.blur_regions.length}</span>
              <span className="rounded-full bg-surface-muted px-3 py-1">Sub {editingRenderProfile.subtitle.enabled ? `${editingRenderProfile.subtitle.outline_width}px outline` : 'off'}</span>
              <span className="rounded-full bg-surface-muted px-3 py-1">Logo {editingRenderProfile.logo.enabled ? editingRenderProfile.logo.position : 'off'}</span>
            </div>
          </div>
        </section>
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
