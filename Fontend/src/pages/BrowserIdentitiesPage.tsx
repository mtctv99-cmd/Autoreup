import React, { useEffect, useMemo, useState } from 'react';
import {
  ArrowLeft,
  CheckCircle2,
  ExternalLink,
  Globe,
  LoaderCircle,
  Plus,
  RefreshCw,
  Save,
  ShieldCheck,
  Trash2,
} from 'lucide-react';
import { useNavigate, useParams } from 'react-router-dom';
import { apiRequest, statusClassName, toVietnamTime } from '../lib/api';
import { BilibiliLoginCard } from '../components/BilibiliLoginCard';

type ScheduleSettings = {
  mode: 'daily' | 'weekly';
  times: string[];
  days: string[];
  max_per_day: number;
};

type BrowserProfile = {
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
};

type BrowserProfilePayload = {
  platform: string;
  type: 'upload' | 'system';
  page_target?: string;
};

type BrowserProfilesResponse = {
  upload_profiles: BrowserProfile[];
  system_profiles: BrowserProfile[];
};

type FacebookReadinessResponse = {
  status: string;
  logged_in: boolean;
  page_target_configured?: boolean;
  page_ready: boolean;
  message?: string;
};

type FacebookPageCandidate = {
  page_id: string;
  page_name: string;
  page_url: string;
  page_target: string;
};

type FacebookPageScanResponse = {
  status: string;
  message?: string;
  pages: FacebookPageCandidate[];
};

type IdentityEditorTab = 'general' | 'schedule' | 'publishing' | 'health';

const weekdayOptions = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const defaultScheduleTimes = ['10:00', '18:00'];

const initialBrowserForm: BrowserProfilePayload = {
  platform: 'youtube',
  type: 'upload',
  page_target: '',
};

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

function ensureSchedule(schedule?: ScheduleSettings | null): ScheduleSettings {
  return {
    mode: schedule?.mode || 'daily',
    times: schedule?.times?.length ? schedule.times : defaultScheduleTimes,
    days: schedule?.days?.length ? schedule.days : weekdayOptions,
    max_per_day: schedule?.max_per_day || 2,
  };
}

async function fetchBrowserProfiles(): Promise<BrowserProfilesResponse> {
  const browserData = await apiRequest<BrowserProfilesResponse>('/api/profiles/browser');
  return {
    upload_profiles: (browserData.upload_profiles || []).map((item) => ({ ...item, type: 'upload' })),
    system_profiles: (browserData.system_profiles || []).map((item) => ({ ...item, type: 'system' })),
  };
}

export const BrowserIdentityListPage: React.FC<{
  onSelectProfile?: (id: string) => void;
}> = ({ onSelectProfile }) => {
  const navigate = useNavigate();
  const [uploadProfiles, setUploadProfiles] = useState<BrowserProfile[]>([]);
  const [systemProfiles, setSystemProfiles] = useState<BrowserProfile[]>([]);
  const [browserForm, setBrowserForm] = useState<BrowserProfilePayload>(initialBrowserForm);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const loadProfiles = async () => {
    setLoading(true);
    setError(null);

    try {
      const browserData = await fetchBrowserProfiles();
      setUploadProfiles(browserData.upload_profiles);
      setSystemProfiles(browserData.system_profiles);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load browser identities');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadProfiles();
  }, []);

  const loadProfilesRef = React.useRef(loadProfiles);
  loadProfilesRef.current = loadProfiles;
  useEffect(() => {
    const handleRefresh = () => void loadProfilesRef.current();
    window.addEventListener('browser-identities:refresh', handleRefresh);
    return () => window.removeEventListener('browser-identities:refresh', handleRefresh);
  }, []);

  const allProfiles = useMemo(
    () => [...uploadProfiles, ...systemProfiles],
    [uploadProfiles, systemProfiles]
  );

  const identityStats = useMemo(
    () => ({
      total: allProfiles.length,
      upload: uploadProfiles.length,
      system: systemProfiles.length,
      healthy: allProfiles.filter((profile) => profile.cookies_valid || profile.health === 'healthy').length,
    }),
    [allProfiles, systemProfiles, uploadProfiles]
  );

  const facebookLoginProfiles = uploadProfiles.filter(
    (profile) => profile.platform === 'facebook' && profile.facebook_role === 'login'
  );
  const facebookPageProfiles = uploadProfiles.filter(
    (profile) => profile.platform === 'facebook' && profile.facebook_role === 'page'
  );
  const otherUploadProfiles = uploadProfiles.filter(
    (profile) => !(profile.platform === 'facebook' && (profile.facebook_role === 'login' || profile.facebook_role === 'page'))
  );

  const profileGroups: Array<{ key: string; title: string; subtitle?: string; profiles: BrowserProfile[]; type: 'upload' | 'system' }> = [
    { key: 'facebook-accounts', title: 'Facebook Accounts', subtitle: 'Login identity, not an upload target', profiles: facebookLoginProfiles, type: 'upload' },
    { key: 'facebook-pages', title: 'Facebook Pages', subtitle: 'Upload targets', profiles: facebookPageProfiles, type: 'upload' },
    { key: 'upload', title: 'Upload Profiles', profiles: otherUploadProfiles, type: 'upload' },
    { key: 'system', title: 'System Profiles', profiles: systemProfiles, type: 'system' },
  ];

  const createBrowserProfile = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSaving(true);
    setMessage(null);
    setError(null);

    try {
      const response = await apiRequest<{ id: string }>('/api/profiles/browser', {
        method: 'POST',
        body: {
          platform: browserForm.platform,
          type: browserForm.type,
          page_target: browserForm.platform === 'facebook' && browserForm.page_target
            ? browserForm.page_target
            : null,
        },
      });
      setBrowserForm(initialBrowserForm);
      setMessage('Browser identity created successfully.');
      
      if (onSelectProfile && response?.id) {
        onSelectProfile(response.id);
      } else {
        await loadProfiles();
      }
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to create browser identity');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="heading-1">Browser Identities</h1>
          <p className="mt-1 text-sm text-slate-500">
            Quản lý tài khoản upload/system, schedule và publishing target. Chọn một profile để mở màn hình cấu hình riêng.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void loadProfiles()}
          className="flex items-center gap-2 self-start rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
        >
          <RefreshCw size={16} />
          Refresh
        </button>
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

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[360px_minmax(0,1fr)]">
        <form onSubmit={createBrowserProfile} className="card space-y-4">
          <div className="flex items-center gap-2">
            <Plus size={16} className="text-primary" />
            <div>
              <h2 className="text-sm font-semibold text-slate-800">New Browser Identity</h2>
              <p className="text-xs text-slate-500">Tạo profile trước, mở web đăng nhập, rồi đặt tên trong trang riêng.</p>
            </div>
          </div>


          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="browser-profile-platform" className="mb-1.5 block text-[13px] font-medium text-slate-700">Platform</label>
              <select
                id="browser-profile-platform"
                value={browserForm.platform}
                onChange={(event) =>
                  setBrowserForm((current) => ({
                    ...current,
                    platform: event.target.value,
                    page_target: event.target.value === 'facebook' ? current.page_target : '',
                  }))
                }
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
              >
                <option value="youtube">YouTube</option>
                <option value="tiktok">TikTok</option>
                <option value="facebook">Facebook</option>
                <option value="bilibili">Bilibili</option>
              </select>
            </div>
            <div>
              <label htmlFor="browser-profile-type" className="mb-1.5 block text-[13px] font-medium text-slate-700">Type</label>
              <select
                id="browser-profile-type"
                value={browserForm.type}
                onChange={(event) =>
                  setBrowserForm((current) => ({
                    ...current,
                    type: event.target.value as BrowserProfilePayload['type'],
                  }))
                }
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
              >
                <option value="upload">Upload</option>
                <option value="system">System</option>
              </select>
            </div>
          </div>

          {browserForm.platform === 'facebook' ? (
            <div>
              <label htmlFor="browser-profile-page-target" className="mb-1.5 block text-[13px] font-medium text-slate-700">Page Target</label>
              <input
                id="browser-profile-page-target"
                value={browserForm.page_target}
                onChange={(event) =>
                  setBrowserForm((current) => ({ ...current, page_target: event.target.value }))
                }
                placeholder="Facebook page ID or URL"
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
              />
            </div>
          ) : null}

          <button
            type="submit"
            disabled={saving}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-slate-900 px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-slate-800 disabled:opacity-70"
          >
            {saving ? <LoaderCircle size={16} className="animate-spin" /> : <Globe size={16} />}
            Create Identity
          </button>
        </form>

        <div className="space-y-6">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            {[
              ['Total', identityStats.total],
              ['Upload', identityStats.upload],
              ['System', identityStats.system],
              ['Healthy', identityStats.healthy],
            ].map(([label, value]) => (
              <div key={label} className="card px-4 py-3">
                <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">{label}</p>
                <p className="mt-2 text-xl font-semibold text-slate-900">{value}</p>
              </div>
            ))}
          </div>

          <BilibiliLoginCard />

          {profileGroups.map(({ key, title, subtitle, profiles, type }) => (
            <div key={key} className="card p-0">
              <div className="border-b border-slate-100 px-4 py-3">
                <div className="flex items-center justify-between">
                  <div>
                    <h3 className="text-sm font-semibold text-slate-800">{title}</h3>
                    {subtitle ? <p className="mt-0.5 text-xs text-slate-500">{subtitle}</p> : null}
                  </div>
                  <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-500">
                    {profiles.length}
                  </span>
                </div>
              </div>

              {loading ? (
                <div className="flex items-center justify-center px-6 py-10 text-sm text-slate-500">
                  <LoaderCircle size={18} className="mr-2 animate-spin" />
                  Loading identities...
                </div>
              ) : (
                <div className="grid grid-cols-1 gap-3 p-3 md:grid-cols-2 xl:grid-cols-3">
                  {profiles.map((profile) => (
                    <button
                      key={profile.id}
                      type="button"
                      onClick={() =>
                        onSelectProfile
                          ? onSelectProfile(profile.id)
                          : navigate(`/browser-identities/${profile.id}`)
                      }
                      className="rounded-2xl border border-slate-200 bg-white p-4 text-left shadow-sm transition-all hover:-translate-y-0.5 hover:border-slate-300 hover:bg-slate-50"
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div>
                          <p className="text-sm font-semibold text-slate-900">{profile.name || profile.id}</p>
                          <p className="mt-1 text-[11px] uppercase tracking-[0.18em] text-slate-500">
                            {profile.platform} • {profile.facebook_role === 'login' ? 'login' : profile.facebook_role === 'page' ? 'page upload' : type}
                          </p>
                        </div>
                        {type === 'upload' ? (
                          <span
                            className={`rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${statusClassName(
                              profile.health
                            )}`}
                          >
                            {profile.health || 'unknown'}
                          </span>
                        ) : (
                          <CheckCircle2
                            size={16}
                            className={profile.cookies_valid ? 'text-emerald-500' : 'text-slate-300'}
                          />
                        )}
                      </div>

                      <div className="mt-4 flex items-center justify-between text-xs text-slate-500">
                        <span>
                          {profile.platform === 'tiktok' && profile.tts_profile_id
                            ? `TTS #${profile.tts_profile_id}`
                            : profile.platform === 'facebook' && profile.facebook_role === 'login'
                              ? 'login identity'
                              : profile.page_name
                                ? profile.page_name
                                : profile.page_target
                                  ? 'page target set'
                                  : 'no page target'}
                        </span>
                        <span>{toVietnamTime(profile.last_used)}</span>
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};

export const BrowserIdentityEditorPage: React.FC<{
  profileId?: string;
  onBack?: () => void;
}> = ({ profileId: propProfileId, onBack }) => {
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
  const [facebookPageCandidates, setFacebookPageCandidates] = useState<FacebookPageCandidate[]>([]);
  const [scanningFacebookPages, setScanningFacebookPages] = useState(false);
  const [creatingFacebookPageTarget, setCreatingFacebookPageTarget] = useState<string | null>(null);

  const loadProfiles = async () => {
    setLoading(true);
    setError(null);

    try {
      const browserData = await fetchBrowserProfiles();
      setUploadProfiles(browserData.upload_profiles);
      setSystemProfiles(browserData.system_profiles);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load browser identities');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadProfiles();
  }, [profileId]);

  const selectedProfile = useMemo(() => {
    const allProfiles = [...uploadProfiles, ...systemProfiles];
    return allProfiles.find((profile) => profile.id === profileId) || null;
  }, [profileId, systemProfiles, uploadProfiles]);

  const existingFacebookPageTargets = useMemo(
    () => new Set(uploadProfiles
      .filter((profile) => profile.platform === 'facebook' && profile.facebook_role === 'page')
      .map((profile) => profile.page_target)
      .filter(Boolean)),
    [uploadProfiles]
  );

  useEffect(() => {
    if (!selectedProfile) {
      setEditingProfile(null);
      return;
    }

    setEditingProfile({
      ...clone(selectedProfile),
      schedule: ensureSchedule(selectedProfile.schedule),
    });
  }, [selectedProfile]);

  const saveBrowserProfile = async () => {
    if (!editingProfile?.id) {
      return;
    }

    setSaving(true);
    setMessage(null);
    setError(null);

    try {
      await apiRequest(`/api/profiles/browser/${editingProfile.id}`, {
        method: 'PUT',
        body: {
          name: editingProfile.name,
          channel_name: editingProfile.channel_name || null,
          page_target: editingProfile.page_target || null,
          schedule: ensureSchedule(editingProfile.schedule),
        },
      });
      setMessage('Browser identity updated successfully.');
      await loadProfiles();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to update browser identity');
    } finally {
      setSaving(false);
    }
  };

  const deleteBrowserProfile = async (currentProfileId: string) => {
    try {
      await apiRequest(`/api/profiles/browser/${currentProfileId}`, { method: 'DELETE' });
      if (onBack) {
        onBack();
      } else {
        navigate('/browser-identities');
      }
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete browser identity');
    }
  };

  const openBrowserProfile = async (currentProfileId: string) => {
    try {
      const res = await apiRequest<{ message?: string }>(
        `/api/profiles/browser/${currentProfileId}/open`,
        { method: 'POST' }
      );
      setMessage(res?.message ?? 'Browser opened. Close it when done — cookies will auto-sync.');
    } catch (openError) {
      setError(openError instanceof Error ? openError.message : 'Failed to open browser');
    }
  };

  const checkBrowserHealth = async (currentProfileId: string) => {
    try {
      const result = await apiRequest<{
        health: string;
        has_cookies: boolean;
        cookies_valid: boolean;
      }>(`/api/profiles/browser/${currentProfileId}/health`);
      setMessage(
        `Health: ${result.health} | cookies: ${
          result.cookies_valid ? 'valid' : result.has_cookies ? 'present' : 'missing'
        }`
      );
      await loadProfiles();
    } catch (healthError) {
      setError(healthError instanceof Error ? healthError.message : 'Failed to check identity health');
    }
  };

  const checkFacebookReadiness = async (currentProfileId: string) => {
    try {
      const result = await apiRequest<FacebookReadinessResponse>(
        `/api/profiles/browser/${currentProfileId}/facebook-readiness`,
        { method: 'POST' }
      );
      setMessage(result.message || `Facebook Page status: ${result.status}`);
      await loadProfiles();
    } catch (readinessError) {
      setError(
        readinessError instanceof Error
          ? readinessError.message
          : 'Failed to check Facebook Page readiness'
      );
    }
  };

  const scanFacebookPages = async (currentProfileId: string) => {
    setScanningFacebookPages(true);
    setMessage(null);
    setError(null);
    try {
      const result = await apiRequest<FacebookPageScanResponse>(
        `/api/profiles/browser/${currentProfileId}/facebook-pages/scan`,
        { method: 'POST' }
      );
      setFacebookPageCandidates(result.pages || []);
      setMessage(result.message || `Facebook Page scan: ${result.status}`);
    } catch (scanError) {
      setFacebookPageCandidates([]);
      setError(scanError instanceof Error ? scanError.message : 'Failed to scan Facebook Pages');
    } finally {
      setScanningFacebookPages(false);
    }
  };

  const createFacebookPageTarget = async (candidate: FacebookPageCandidate) => {
    if (!editingProfile?.id) return;
    setCreatingFacebookPageTarget(candidate.page_target);
    setMessage(null);
    setError(null);
    try {
      await apiRequest('/api/profiles/browser', {
        method: 'POST',
        body: {
          platform: 'facebook',
          type: 'upload',
          name: candidate.page_name,
          channel_name: candidate.page_name,
          facebook_role: 'page',
          parent_profile_id: editingProfile.id,
          page_id: candidate.page_id,
          page_name: candidate.page_name,
          page_url: candidate.page_url,
          page_target: candidate.page_target,
        },
      });
      setMessage(`Created Facebook Page upload target: ${candidate.page_name}`);
      await loadProfiles();
    } catch (createError) {
      setError(createError instanceof Error ? createError.message : 'Failed to create Facebook Page target');
    } finally {
      setCreatingFacebookPageTarget(null);
    }
  };

  const editorTabs: Array<{ key: IdentityEditorTab; label: string; description: string }> = [
    { key: 'general', label: 'General', description: 'Tên, loại profile, nền tảng, hoạt động gần nhất.' },
    { key: 'schedule', label: 'Schedule', description: 'Khung giờ, ngày chạy và giới hạn mỗi ngày.' },
    { key: 'publishing', label: 'Publishing', description: 'Channel name và page target khi upload.' },
    { key: 'health', label: 'Cookies & Health', description: 'Tình trạng cookies, fanpage, quick actions.' },
  ];

  if (loading) {
    return (
      <div className="card flex items-center justify-center py-12 text-sm text-slate-500">
        <LoaderCircle size={18} className="mr-2 animate-spin" />
        Loading browser identity...
      </div>
    );
  }

  if (!editingProfile) {
    return (
      <div className="space-y-6">
        <button
          type="button"
          onClick={() => (onBack ? onBack() : navigate('/browser-identities'))}
          className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
        >
          <ArrowLeft size={16} />
          Back to Browser Identities
        </button>
        <div className="card px-6 py-10 text-sm text-slate-500">Profile not found.</div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <button
            type="button"
            onClick={() => (onBack ? onBack() : navigate('/browser-identities'))}
            className="mb-3 inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
          >
            <ArrowLeft size={16} />
            Back to Browser Identities
          </button>
          <h1 className="heading-1">{editingProfile.name || editingProfile.id}</h1>
          <p className="mt-1 text-sm text-slate-500">
            Trang thiết lập riêng cho profile, với panel tab bên trái và review bên phải.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => void openBrowserProfile(editingProfile.id)}
            className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
          >
            <ExternalLink size={14} className="mr-2 inline-block" />
            Open
          </button>
          <button
            type="button"
            onClick={() => void checkBrowserHealth(editingProfile.id)}
            className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
          >
            <ShieldCheck size={14} className="mr-2 inline-block" />
            Health
          </button>
          {editingProfile.platform === 'facebook' ? (
            <button
              type="button"
              onClick={() => void checkFacebookReadiness(editingProfile.id)}
              className="rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
            >
              <CheckCircle2 size={14} className="mr-2 inline-block" />
              Check Page
            </button>
          ) : null}
          <button
            type="button"
            disabled={saving}
            onClick={() => void saveBrowserProfile()}
            className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-70"
          >
            <Save size={14} className="mr-2 inline-block" />
            Save
          </button>
          <button
            type="button"
            onClick={() => void deleteBrowserProfile(editingProfile.id)}
            className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-2 text-sm font-medium text-rose-700 transition-all hover:bg-rose-100"
          >
            <Trash2 size={14} className="mr-2 inline-block" />
            Delete
          </button>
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

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[320px_minmax(0,1fr)]">
        <div className="card space-y-3">
          {editorTabs.map((tab) => (
            <button
              key={tab.key}
              type="button"
              onClick={() => setActiveTab(tab.key)}
              className={`w-full rounded-2xl border px-4 py-4 text-left transition-all ${
                activeTab === tab.key
                  ? 'border-primary/30 bg-primary/10 shadow-sm'
                  : 'border-slate-200 bg-white hover:bg-slate-50'
              }`}
            >
              <div className="text-sm font-semibold text-slate-800">{tab.label}</div>
              <div className="mt-1 text-xs leading-5 text-slate-500">{tab.description}</div>
            </button>
          ))}
        </div>

        <div className="grid grid-cols-1 gap-6 2xl:grid-cols-[minmax(0,1.05fr)_380px]">
          <div className="card">
            {activeTab === 'general' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-slate-800">General</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Name</label>
                    <input
                      value={editingProfile.name || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, name: event.target.value } : current
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Channel Name</label>
                    <input
                      value={editingProfile.channel_name || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, channel_name: event.target.value } : current
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                </div>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
                  <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Platform</p>
                    <p className="mt-2 text-sm font-semibold text-slate-900">{editingProfile.platform || '-'}</p>
                  </div>
                  <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Type</p>
                    <p className="mt-2 text-sm font-semibold text-slate-900">{editingProfile.type || '-'}</p>
                  </div>
                  <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Last Used</p>
                    <p className="mt-2 text-sm font-semibold text-slate-900">{toVietnamTime(editingProfile.last_used)}</p>
                  </div>
                  {editingProfile.platform === 'tiktok' ? (
                    <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                      <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">TTS Profile</p>
                      <p className="mt-2 text-sm font-semibold text-slate-900">
                        {editingProfile.tts_profile_id ? `TTS #${editingProfile.tts_profile_id}` : 'not linked'}
                      </p>
                    </div>
                  ) : null}
                </div>
              </div>
            ) : null}

            {activeTab === 'schedule' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-slate-800">Schedule</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Mode</label>
                    <select
                      value={editingProfile.schedule?.mode || 'daily'}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current
                            ? {
                                ...current,
                                schedule: ensureSchedule({
                                  ...ensureSchedule(current.schedule),
                                  mode: event.target.value as ScheduleSettings['mode'],
                                }),
                              }
                            : current
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    >
                      <option value="daily">Daily</option>
                      <option value="weekly">Weekly</option>
                    </select>
                  </div>
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Max / day</label>
                    <input
                      type="number"
                      min={1}
                      max={10}
                      value={editingProfile.schedule?.max_per_day || 2}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current
                            ? {
                                ...current,
                                schedule: ensureSchedule({
                                  ...ensureSchedule(current.schedule),
                                  max_per_day: Number(event.target.value) || 2,
                                }),
                              }
                            : current
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                </div>

                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Times</label>
                  <div className="space-y-2">
                    {(editingProfile.schedule?.times?.length ? editingProfile.schedule.times : defaultScheduleTimes).map(
                      (t, idx) => (
                        <div key={idx} className="flex items-center gap-2">
                          <input
                            type="time"
                            value={t}
                            onChange={(event) => {
                              const val = event.target.value;
                              if (!val) return;
                              setEditingProfile((current) => {
                                if (!current) return current;
                                const times = [...(current.schedule?.times?.length ? current.schedule.times : defaultScheduleTimes)];
                                times[idx] = val;
                                return {
                                  ...current,
                                  schedule: ensureSchedule({
                                    ...ensureSchedule(current.schedule),
                                    times,
                                  }),
                                };
                              });
                            }}
                            className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                          />
                          <button
                            type="button"
                            onClick={() =>
                              setEditingProfile((current) => {
                                if (!current) return current;
                                const times = (current.schedule?.times || []).filter((_, i) => i !== idx);
                                return {
                                  ...current,
                                  schedule: ensureSchedule({
                                    ...ensureSchedule(current.schedule),
                                    times: times.length ? times : defaultScheduleTimes,
                                  }),
                                };
                              })
                            }
                            className="rounded-lg border border-slate-200 px-2 py-1.5 text-xs text-slate-500 hover:bg-slate-100"
                          >
                            Xóa
                          </button>
                        </div>
                      )
                    )}
                    <button
                      type="button"
                      onClick={() =>
                        setEditingProfile((current) => {
                          if (!current) return current;
                          const times = [...(current.schedule?.times?.length ? current.schedule.times : defaultScheduleTimes), '12:00'];
                          return {
                            ...current,
                            schedule: ensureSchedule({
                              ...ensureSchedule(current.schedule),
                              times,
                            }),
                          };
                        })
                      }
                      className="rounded-lg border border-dashed border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50"
                    >
                      + Thêm khung giờ
                    </button>
                  </div>
                </div>

                <div>
                  <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Days</label>
                  <div className="flex flex-wrap gap-2">
                    {weekdayOptions.map((day) => {
                      const selected = editingProfile.schedule?.days?.includes(day);
                      return (
                        <button
                          key={day}
                          type="button"
                          onClick={() =>
                            setEditingProfile((current) => {
                              if (!current) {
                                return current;
                              }

                              const days = current.schedule?.days || [];
                              const nextDays = selected
                                ? days.filter((item) => item !== day)
                                : [...days, day];

                              return {
                                ...current,
                                schedule: ensureSchedule({
                                  ...ensureSchedule(current.schedule),
                                  days: nextDays,
                                }),
                              };
                            })
                          }
                          className={`rounded-lg border px-3 py-1.5 text-xs font-semibold ${
                            selected
                              ? 'border-primary bg-primary/10 text-primary'
                              : 'border-slate-200 bg-white text-slate-600'
                          }`}
                        >
                          {day}
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
            ) : null}

            {activeTab === 'publishing' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-slate-800">Publishing</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Channel Name</label>
                    <input
                      value={editingProfile.channel_name || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, channel_name: event.target.value } : current
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                  <div>
                    <label className="mb-1.5 block text-[13px] font-medium text-slate-700">Page Target</label>
                    <input
                      value={editingProfile.page_target || ''}
                      onChange={(event) =>
                        setEditingProfile((current) =>
                          current ? { ...current, page_target: event.target.value } : current
                        )
                      }
                      className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm shadow-sm"
                    />
                  </div>
                </div>
                <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-4 text-sm text-slate-600">
                  Với Facebook upload profile, `page_target` nên được điền trước khi dùng ở `Jobs`.
                </div>
              </div>
            ) : null}

            {activeTab === 'health' ? (
              <div className="space-y-4">
                <h2 className="text-sm font-semibold text-slate-800">Cookies & Health</h2>
                <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
                  <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Health</p>
                    <p className="mt-2 text-sm font-semibold text-slate-900">{editingProfile.health || 'unknown'}</p>
                  </div>
                  <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Cookies</p>
                    <p className="mt-2 text-sm font-semibold text-slate-900">
                      {editingProfile.cookies_valid
                        ? 'valid'
                        : editingProfile.has_cookies
                          ? 'present'
                          : 'missing'}
                    </p>
                  </div>
                  <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                    <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">Fanpage</p>
                    <p className="mt-2 text-sm font-semibold text-slate-900">
                      {editingProfile.fanpage_ready ? 'ready' : 'not ready'}
                    </p>
                  </div>
                </div>
                <div className="rounded-2xl border border-slate-200 bg-white p-4">
                  <div className="flex flex-wrap gap-3">
                    <button
                      type="button"
                      onClick={() => void openBrowserProfile(editingProfile.id)}
                      className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50"
                    >
                      Open Browser
                    </button>
                    <button
                      type="button"
                      onClick={() => void checkBrowserHealth(editingProfile.id)}
                      className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50"
                    >
                      Run Health Check
                    </button>
                    {editingProfile.platform === 'facebook' ? (
                      <button
                        type="button"
                        onClick={() => void checkFacebookReadiness(editingProfile.id)}
                        className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50"
                      >
                        Check Facebook Page
                      </button>
                    ) : null}
                  </div>
                </div>
                {editingProfile.platform === 'facebook' && editingProfile.facebook_role === 'login' ? (
                  <div className="rounded-2xl border border-slate-200 bg-white p-4">
                    <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                      <div>
                        <h3 className="text-sm font-semibold text-slate-800">Facebook Pages</h3>
                        <p className="mt-1 text-xs leading-5 text-slate-500">
                          Scan Page từ browser account đang mở, rồi tạo upload target riêng cho từng Page.
                        </p>
                      </div>
                      <button
                        type="button"
                        disabled={scanningFacebookPages}
                        onClick={() => void scanFacebookPages(editingProfile.id)}
                        className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50 disabled:opacity-70"
                      >
                        {scanningFacebookPages ? 'Scanning...' : 'Scan Pages'}
                      </button>
                    </div>

                    {facebookPageCandidates.length > 0 ? (
                      <div className="mt-4 space-y-2">
                        {facebookPageCandidates.map((candidate) => {
                          const exists = existingFacebookPageTargets.has(candidate.page_target);
                          return (
                            <div key={candidate.page_target} className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-app-muted px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
                              <div>
                                <p className="text-sm font-semibold text-slate-900">{candidate.page_name}</p>
                                <p className="mt-1 text-xs text-slate-500">{candidate.page_url}</p>
                              </div>
                              <button
                                type="button"
                                disabled={exists || creatingFacebookPageTarget === candidate.page_target}
                                onClick={() => void createFacebookPageTarget(candidate)}
                                className="rounded-lg bg-slate-900 px-3 py-2 text-xs font-semibold text-white transition-colors hover:bg-slate-800 disabled:bg-slate-300"
                              >
                                {exists ? 'Already added' : creatingFacebookPageTarget === candidate.page_target ? 'Creating...' : 'Create upload target'}
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      <p className="mt-4 rounded-xl border border-dashed border-slate-200 px-4 py-3 text-xs text-slate-500">
                        Chưa có Page candidate. Mở browser, vào khu vực Pages/switch profile của Facebook, rồi bấm Scan Pages.
                      </p>
                    )}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>

          <aside className="card bg-app-elevated">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-sm font-semibold text-slate-800">Review</h2>
                <p className="mt-1 text-xs text-slate-500">Nhìn nhanh trạng thái profile trước khi lưu.</p>
              </div>
              <span
                className={`rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${statusClassName(
                  editingProfile.health
                )}`}
              >
                {editingProfile.health || 'unknown'}
              </span>
            </div>

            <div className="mt-5 overflow-hidden rounded-[28px] border border-slate-200 bg-[radial-gradient(circle_at_top,_rgba(59,130,246,0.16),_transparent_42%),linear-gradient(180deg,_rgba(255,255,255,0.98),_rgba(241,245,249,0.98))] p-4">
              <div className="rounded-[24px] border border-slate-200/80 bg-slate-950 p-4 text-white">
                <div className="flex items-center justify-between text-[11px] uppercase tracking-[0.2em] text-slate-400">
                  <span>{editingProfile.platform || 'platform'}</span>
                  <span>{editingProfile.type || 'profile'}</span>
                </div>
                <div className="mt-4 aspect-video rounded-[20px] border border-white/10 bg-[radial-gradient(circle_at_top,_rgba(244,63,94,0.18),_transparent_38%),linear-gradient(135deg,_#0f172a,_#020617)] p-5">
                  <div className="flex h-full flex-col justify-between">
                    <div className="rounded-full border border-white/10 bg-white/10 px-3 py-1 text-[11px] font-semibold uppercase tracking-[0.18em] text-white/80">
                      {(editingProfile.name || editingProfile.id).slice(0, 32)}
                    </div>
                    <div className="space-y-2">
                      <div className="rounded-2xl border border-white/10 bg-white/10 px-4 py-3">
                        <p className="text-[11px] uppercase tracking-[0.18em] text-white/60">Publishing</p>
                        <p className="mt-2 text-sm font-semibold text-white">
                          {editingProfile.channel_name || 'No channel name'}
                        </p>
                        <p className="mt-1 text-xs text-white/70">
                          {editingProfile.page_target || 'No page target'}
                        </p>
                      </div>
                      <div className="grid grid-cols-2 gap-2">
                        <div className="rounded-2xl border border-white/10 bg-white/10 px-3 py-3">
                          <p className="text-[10px] uppercase tracking-[0.18em] text-white/60">Cookies</p>
                          <p className="mt-2 text-sm font-semibold text-white">
                            {editingProfile.cookies_valid
                              ? 'Valid'
                              : editingProfile.has_cookies
                                ? 'Present'
                                : 'Missing'}
                          </p>
                        </div>
                        <div className="rounded-2xl border border-white/10 bg-white/10 px-3 py-3">
                          <p className="text-[10px] uppercase tracking-[0.18em] text-white/60">Schedule</p>
                          <p className="mt-2 text-sm font-semibold text-white">
                            {editingProfile.schedule?.times?.length || 0} slots
                          </p>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <div className="mt-5 space-y-3">
              {[
                ['Platform', editingProfile.platform || '-'],
                ['Type', editingProfile.type || '-'],
                ['Last used', toVietnamTime(editingProfile.last_used)],
                ['Page target', editingProfile.page_target || 'not set'],
              ].map(([label, value]) => (
                <div
                  key={label}
                  className="flex items-center justify-between rounded-2xl border border-slate-200 bg-app-muted px-4 py-3 text-sm"
                >
                  <span className="text-slate-500">{label}</span>
                  <span className="font-semibold text-slate-900">{value}</span>
                </div>
              ))}
            </div>
          </aside>
        </div>
      </div>
    </div>
  );
};

export const BrowserIdentitiesPage: React.FC = () => {
  const { profileId } = useParams<{ profileId: string }>();

  if (profileId) {
    return <BrowserIdentityEditorPage />;
  }

  return <BrowserIdentityListPage />;
};
