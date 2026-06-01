import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { SkeletonCards } from '../../components/ui';
import { Globe, LoaderCircle, Plus, RefreshCw } from '../../components/icons';
import { apiRequest, statusClassName, toVietnamTime } from '../../lib/api';
import { BilibiliLoginCard } from '../../components/BilibiliLoginCard';
import {
  fetchBrowserProfiles,
  initialBrowserForm,
  type BrowserProfile,
  type BrowserProfilePayload,
} from './types';

export const BrowserIdentityListPage: React.FC<{
  onSelectProfile?: (id: string) => void;
}> = ({ onSelectProfile }) => {
  const navigate = useNavigate();
  const [uploadProfiles, setUploadProfiles] = useState<BrowserProfile[]>([]);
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

  const identityStats = useMemo(
    () => ({
      total: uploadProfiles.length,
      healthy: uploadProfiles.filter((profile) => profile.cookies_valid || profile.health === 'healthy').length,
    }),
    [uploadProfiles]
  );

  const platformGroups = useMemo(() => {
    const labels: Record<string, string> = {
      youtube: 'YouTube',
      tiktok: 'TikTok',
      facebook: 'Facebook',
      bilibili: 'Bilibili',
    };

    return Object.entries(labels).map(([platform, title]) => ({
      platform,
      title,
      subtitle: platform === 'facebook' ? 'Accounts đăng nhập và Page upload targets' : undefined,
      profiles: uploadProfiles.filter((profile) => profile.platform === platform),
    }));
  }, [uploadProfiles]);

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
    <div className="space-y-4">
      <div className="flex justify-end">
        <button
          type="button"
          onClick={() => void loadProfiles()}
          className="flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content transition-all hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
        >
          <RefreshCw size={15} />
          Refresh
        </button>
      </div>

      {error ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {error}
        </div>
      ) : null}

      {message ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
          {message}
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-[360px_minmax(0,1fr)]">
        <form onSubmit={createBrowserProfile} className="card space-y-4">
          <div className="flex items-center gap-2">
            <Plus size={16} className="text-primary" />
            <div>
              <h2 className="text-sm font-semibold text-content">New Browser Identity</h2>
              <p className="text-xs text-content-subtle">Tạo profile trước, mở web đăng nhập, rồi đặt tên trong trang riêng.</p>
            </div>
          </div>


          <div>
            <label htmlFor="browser-profile-platform" className="mb-1.5 block text-[13px] font-medium text-content">Platform</label>
            <select
              id="browser-profile-platform"
              value={browserForm.platform}
              onChange={(event) =>
                setBrowserForm((current) => ({
                  ...current,
                  platform: event.target.value,
                  type: 'upload',
                  page_target: event.target.value === 'facebook' ? current.page_target : '',
                }))
              }
              className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
            >
              <option value="youtube">YouTube</option>
              <option value="tiktok">TikTok</option>
              <option value="facebook">Facebook</option>
              <option value="bilibili">Bilibili</option>
            </select>
          </div>

          {browserForm.platform === 'facebook' ? (
            <div>
              <label htmlFor="browser-profile-page-target" className="mb-1.5 block text-[13px] font-medium text-content">Page Target</label>
              <input
                id="browser-profile-page-target"
                value={browserForm.page_target}
                onChange={(event) =>
                  setBrowserForm((current) => ({ ...current, page_target: event.target.value }))
                }
                placeholder="Facebook page ID or URL"
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm shadow-sm"
              />
            </div>
          ) : null}

          <button
            type="submit"
            disabled={saving}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary disabled:opacity-70"
          >
            {saving ? <LoaderCircle size={16} className="animate-spin" /> : <Globe size={16} />}
            Create Identity
          </button>
        </form>

        <div className="space-y-6">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            {[
              ['Total', identityStats.total],
              ['Platforms', platformGroups.filter((group) => group.profiles.length > 0).length],
              ['Healthy', identityStats.healthy],
            ].map(([label, value]) => (
              <div key={label} className="card px-4 py-3">
                <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">{label}</p>
                <p className="mt-2 text-xl font-semibold text-content">{value}</p>
              </div>
            ))}
          </div>

          <BilibiliLoginCard />

          {platformGroups.map(({ platform, title, subtitle, profiles }) => (
            <div key={platform} className="card p-0">
              <div className="border-b border-border px-4 py-3">
                <div className="flex items-center justify-between">
                  <div>
                    <h3 className="text-sm font-semibold text-content">{title}</h3>
                    {subtitle ? <p className="mt-0.5 text-xs text-content-subtle">{subtitle}</p> : null}
                  </div>
                  <span className="rounded-full bg-surface-muted px-2 py-0.5 text-[11px] font-semibold text-content-subtle">
                    {profiles.length}
                  </span>
                </div>
              </div>

              {loading ? (
                <SkeletonCards count={3} className="px-3 pb-3" />
              ) : profiles.length === 0 ? (
                <div className="px-6 py-8 text-sm text-content-subtle">Chưa có profile upload cho platform này.</div>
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
                      className="rounded-2xl border border-border bg-surface p-4 text-left shadow-sm transition-all hover:-translate-y-0.5 hover:border-border-strong hover:bg-surface-muted"
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div>
                          <p className="text-sm font-semibold text-content">{profile.name || profile.id}</p>
                          <p className="mt-1 text-[11px] uppercase tracking-[0.18em] text-content-subtle">
                            {profile.platform} • {profile.facebook_role === 'login' ? 'login' : profile.facebook_role === 'page' ? 'page upload' : 'upload'}
                          </p>
                        </div>
                        <span
                          className={`rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${statusClassName(
                            profile.health
                          )}`}
                        >
                          {profile.health || 'unknown'}
                        </span>
                      </div>

                      <div className="mt-4 flex items-center justify-between text-xs text-content-subtle">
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
