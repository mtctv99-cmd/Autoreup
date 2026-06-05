import React, { useEffect, useMemo, useState } from 'react';
import { SkeletonTable, SkeletonText } from '../components/ui';
import {
  ChevronDown,
  ChevronUp,
  ExternalLink,
  ListVideo,
  Plus,
  RefreshCw,
  RotateCw,
  Trash2,
  UploadCloud,
} from '../components/icons';
import { apiRequest, toVietnamTime } from '../lib/api';

type PlaylistItem = {
  id: string;
  title?: string;
  url?: string;
  platform?: string;
  profile_id?: string;
  channel_id?: string;
  voice_id?: string;
  active?: boolean;
  auto_process?: boolean;
  series_title_reuse?: boolean;
  video_count?: number | string;
  pending_count?: number | string;
  created_at?: string;
  last_scan?: string;
};

type VideoItem = {
  id: string;
  title?: string;
  translated_title?: string;
  source_url?: string;
  status?: string;
  download_state?: string;
  audio_chunk_state?: string;
  stt_state?: string;
  translate_state?: string;
  tts_state?: string;
  overlay_chunk_state?: string;
  final_concat_state?: string;
  publish_state?: string;
  profile_id?: string;
  channel_id?: string;
  voice_id?: string;
  created_at?: string;
};

type RenderProfile = {
  id?: string | number;
  name?: string;
};

type ChannelItem = {
  id: string;
  name?: string;
};

type VoiceItem = {
  id: string;
  name?: string;
};

type VoicesResponse = VoiceItem[] | { voices: VoiceItem[] };

const toCount = (value: number | string | undefined): number => {
  const count = Number(value ?? 0);
  return Number.isFinite(count) ? count : 0;
};

const pipelineStatus = (video: VideoItem): string => {
  const stages: Array<[string, string | undefined]> = [
    ['download', video.download_state],
    ['audio_chunk', video.audio_chunk_state],
    ['stt', video.stt_state],
    ['translate', video.translate_state],
    ['tts', video.tts_state],
    ['overlay_chunk', video.overlay_chunk_state],
    ['final_concat', video.final_concat_state],
    ['publish', video.publish_state],
  ];
  const activeStage = stages.find(([, state]) => state && state !== 'pending' && state !== 'done');
  if (activeStage) return `${activeStage[0]}: ${activeStage[1]}`;
  const pendingStage = stages.find(([, state]) => state === 'pending');
  if (pendingStage) return `${pendingStage[0]}: pending`;
  return video.status || 'unknown';
};

export const PlaylistsPage: React.FC = () => {
  const [playlists, setPlaylists] = useState<PlaylistItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [videos, setVideos] = useState<VideoItem[]>([]);
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [channels, setChannels] = useState<ChannelItem[]>([]);
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadingVideos, setLoadingVideos] = useState(false);
  const [saving, setSaving] = useState(false);
  const [reupVideoId, setReupVideoId] = useState<string | null>(null);
  const [selectedReupChannels, setSelectedReupChannels] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [showAddForm, setShowAddForm] = useState(false);
  const [addLinkUrl, setAddLinkUrl] = useState('');
  const [addLinkProfileId, setAddLinkProfileId] = useState('');
  const [addLinkChannelId, setAddLinkChannelId] = useState('');
  const [addLinkSeriesReuse, setAddLinkSeriesReuse] = useState(false);
  const [addLinkSourceType, setAddLinkSourceType] = useState('playlist');
  const [addLinkSubmitting, setAddLinkSubmitting] = useState(false);

  const selectedPlaylist = useMemo(
    () => playlists.find((playlist) => playlist.id === selectedId) || null,
    [playlists, selectedId]
  );

  const loadMetadata = async () => {
    const [profilesData, channelsData, voicesData] = await Promise.all([
      apiRequest<{ profiles: RenderProfile[] }>('/api/render-profiles/'),
      apiRequest<{ upload_profiles: ChannelItem[] }>('/api/profiles/browser?type=upload'),
      apiRequest<VoicesResponse>('/api/profiles/voices'),
    ]);

    const nextChannels = channelsData.upload_profiles || [];
    const nextRenderProfiles = profilesData.profiles || [];
    setRenderProfiles(nextRenderProfiles);
    setChannels(nextChannels);
    setAddLinkProfileId((current) => current || String(nextRenderProfiles[0]?.id ?? ''));
    setAddLinkChannelId((current) => current || nextChannels[0]?.id || '');
    setVoices(Array.isArray(voicesData) ? voicesData : voicesData.voices || []);
  };

  const loadPlaylists = async () => {
    const response = await apiRequest<{ playlists: PlaylistItem[] }>('/api/v2/playlists');
    const nextPlaylists = response.playlists || [];
    setPlaylists(nextPlaylists);
    setSelectedId((current) => current || nextPlaylists[0]?.id || null);
  };

  const loadPlaylistVideos = async (playlistId: string) => {
    setLoadingVideos(true);
    try {
      const result = await apiRequest<{ videos: VideoItem[] }>(`/api/v2/playlists/${playlistId}/videos?limit=1000`);
      setVideos(result.videos || []);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load playlist videos');
    } finally {
      setLoadingVideos(false);
    }
  };

  const refreshAll = async () => {
    setLoading(true);
    setError(null);

    try {
      await Promise.all([loadMetadata(), loadPlaylists()]);
    } catch (fetchError) {
      setError(fetchError instanceof Error ? fetchError.message : 'Failed to load playlists');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void refreshAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!selectedId) return;
    void loadPlaylistVideos(selectedId);
  }, [selectedId]);

  const togglePlaylist = async (playlist: PlaylistItem) => {
    try {
      await apiRequest(`/api/v2/playlists/${playlist.id}`, {
        method: 'PATCH',
        body: { active: !playlist.active },
      });
      await loadPlaylists();
    } catch (toggleError) {
      setError(toggleError instanceof Error ? toggleError.message : 'Failed to update playlist');
    }
  };

  const rescanPlaylist = async (playlistId: string) => {
    try {
      await apiRequest(`/api/v2/playlists/${playlistId}/rescan`, { method: 'POST' });
      setMessage('Playlist rescan requested.');
      await loadPlaylists();
    } catch (rescanError) {
      setError(rescanError instanceof Error ? rescanError.message : 'Failed to rescan playlist');
    }
  };

  const deletePlaylist = async (playlistId: string) => {
    const confirmed = window.confirm(`Delete playlist ${playlistId}?`);
    if (!confirmed) return;

    try {
      await apiRequest(`/api/v2/playlists/${playlistId}`, { method: 'DELETE' });
      setMessage('Playlist deleted successfully.');
      setSelectedId(null);
      setVideos([]);
      await loadPlaylists();
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete playlist');
    }
  };

  const updateVideoConfig = async (videoId: string, config: Record<string, string>) => {
    if (!selectedId) return;
    try {
      await apiRequest(`/api/v2/playlists/${selectedId}/videos/${videoId}`, {
        method: 'PATCH',
        body: config,
      });
      await loadPlaylistVideos(selectedId);
    } catch (updateError) {
      setError(updateError instanceof Error ? updateError.message : 'Failed to update video config');
    }
  };

  const moveVideo = async (videoId: string, direction: -1 | 1) => {
    if (!selectedId) return;
    const index = videos.findIndex((video) => video.id === videoId);
    const targetIndex = index + direction;
    if (index < 0 || targetIndex < 0 || targetIndex >= videos.length) return;

    const nextOrder = [...videos];
    const [item] = nextOrder.splice(index, 1);
    nextOrder.splice(targetIndex, 0, item);

    try {
      await apiRequest(`/api/v2/playlists/${selectedId}/reorder`, {
        method: 'POST',
        body: { video_ids: nextOrder.map((video) => video.id) },
      });
      setVideos(nextOrder);
    } catch (reorderError) {
      setError(reorderError instanceof Error ? reorderError.message : 'Failed to reorder videos');
    }
  };

  const removeVideo = async (videoId: string) => {
    if (!selectedId) return;
    const confirmed = window.confirm(`Remove video ${videoId} from playlist queue?`);
    if (!confirmed) return;

    try {
      await apiRequest(`/api/v2/playlists/${selectedId}/videos/${videoId}`, { method: 'DELETE' });
      await loadPlaylistVideos(selectedId);
    } catch (removeError) {
      setError(removeError instanceof Error ? removeError.message : 'Failed to remove video');
    }
  };

  const toggleReupChannel = (channelId: string) => {
    setSelectedReupChannels((current) =>
      current.includes(channelId)
        ? current.filter((item) => item !== channelId)
        : [...current, channelId]
    );
  };

  const submitReup = async () => {
    if (!selectedId || !reupVideoId || selectedReupChannels.length === 0) {
      return;
    }

    setSaving(true);
    setError(null);

    try {
      await apiRequest(`/api/v2/playlists/${selectedId}/videos/${reupVideoId}/reup`, {
        method: 'POST',
        body: {
          target_channels: selectedReupChannels,
        },
      });
      setMessage('Reup job created successfully.');
      setReupVideoId(null);
      setSelectedReupChannels([]);
    } catch (reupError) {
      setError(reupError instanceof Error ? reupError.message : 'Failed to reup video');
    } finally {
      setSaving(false);
    }
  };

  const handleAddLink = async (e: React.FormEvent) => {
    e.preventDefault();
    const url = addLinkUrl.trim();
    if (!url || url.length < 10) {
      setError('URL không hợp lệ');
      return;
    }
    if (!addLinkProfileId) {
      setError('Vui lòng tạo render profile trước khi thêm playlist.');
      return;
    }

    setAddLinkSubmitting(true);
    setError(null);

    const isShortFilm = addLinkSourceType === 'short_film';
    const endpoint = isShortFilm ? '/api/v2/short-films' : '/api/v2/playlists';
    const payload = isShortFilm 
      ? {
          url,
          render_profile_id: addLinkProfileId,
          target_channels: addLinkChannelId ? [addLinkChannelId] : [],
        }
      : {
          url,
          profile_id: addLinkProfileId,
          target_channels: addLinkChannelId ? [addLinkChannelId] : [],
          auto_process: true,
          options: {
            series_title_reuse: addLinkSeriesReuse,
          },
        };

    try {
      await apiRequest(endpoint, {
        method: 'POST',
        body: payload,
      });
      setMessage(isShortFilm ? 'Short Film đã thêm thành công.' : 'Playlist đã thêm thành công.');
      setAddLinkUrl('');
      setAddLinkSeriesReuse(false);
      setShowAddForm(false);
      await loadPlaylists();
    } catch (addError) {
      setError(addError instanceof Error ? addError.message : 'Không thể thêm link');
    } finally {
      setAddLinkSubmitting(false);
    }
  };

  const totalVideos = playlists.reduce((sum, playlist) => sum + toCount(playlist.video_count), 0);
  const pendingVideos = playlists.reduce((sum, playlist) => sum + toCount(playlist.pending_count), 0);
  const activePlaylists = playlists.filter((playlist) => playlist.active).length;
  const headerStats = [
    {
      label: 'Playlists',
      value: loading ? '...' : String(playlists.length),
      tone: 'text-content bg-surface border-border',
    },
    {
      label: 'Active',
      value: loading ? '...' : String(activePlaylists),
      tone: 'text-emerald-600 dark:text-emerald-300 bg-emerald-500/10 border-emerald-500/40',
    },
    {
      label: 'Videos',
      value: loading ? '...' : String(totalVideos),
      tone: 'text-sky-600 dark:text-sky-300 bg-sky-500/10 border-sky-500/40',
    },
    {
      label: 'Pending',
      value: loading ? '...' : String(pendingVideos),
      tone: 'text-amber-600 dark:text-amber-300 bg-amber-500/10 border-amber-500/40',
    },
  ];

  return (
    <div className="flex min-h-0 flex-col space-y-4">
      <div className="flex flex-col gap-3 rounded-card border border-border bg-surface px-4 py-3 shadow-diffuse sm:flex-row sm:items-center sm:justify-between">
        <div className="flex min-w-0 flex-wrap gap-2">
            {headerStats.map(({ label, value, tone }) => (
              <div
                key={label}
                className={`inline-flex items-center gap-2 rounded-full border px-3 py-1.5 text-xs shadow-sm ${tone}`}
              >
                <span className="font-medium">{label}</span>
                <span className="rounded-full bg-surface/80 px-2 py-0.5 font-mono text-[11px] font-semibold text-content">
                  {value}
                </span>
              </div>
            ))}
        </div>
        <button
          type="button"
          onClick={() => void refreshAll()}
          className="flex shrink-0 items-center gap-2 self-start rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content transition-all hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 sm:self-auto"
        >
          <RefreshCw size={15} /> Refresh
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
        <div className="space-y-6">
          <div className="card p-0">
            <div className="flex items-center justify-between border-b border-border px-4 py-3">
              <div>
                <div className="text-sm font-medium text-content">Playlist Sources</div>
                <div className="mt-1 text-xs text-content-subtle">
                  Chọn một playlist để chỉnh queue video và cấu hình reup cho từng item.
                </div>
              </div>
              <button
                type="button"
                onClick={() => setShowAddForm((v) => !v)}
                className="flex items-center gap-1.5 rounded-lg border border-primary/40 bg-primary/10 px-3 py-1.5 text-xs font-semibold text-primary transition-colors hover:bg-primary/20"
              >
                <Plus size={14} /> {showAddForm ? 'Đóng' : 'Add Playlist Source'}
              </button>
            </div>
            {showAddForm ? (
              <form onSubmit={handleAddLink} className="border-b border-border bg-surface-muted p-4">
                <div className="space-y-3">
                  <div>
                    <label className="mb-1 block text-xs font-medium text-content-muted">Loại hình</label>
                    <div className="flex gap-2 mb-3">
                      <button
                        type="button"
                        onClick={() => setAddLinkSourceType('playlist')}
                        className={`flex-1 rounded border py-1.5 text-xs font-semibold ${addLinkSourceType === 'playlist' ? 'bg-primary/10 border-primary text-primary' : 'bg-surface border-border text-content-subtle'}`}
                      >
                        Playlist/Video
                      </button>
                      <button
                        type="button"
                        onClick={() => setAddLinkSourceType('short_film')}
                        className={`flex-1 rounded border py-1.5 text-xs font-semibold ${addLinkSourceType === 'short_film' ? 'bg-primary/10 border-primary text-primary' : 'bg-surface border-border text-content-subtle'}`}
                      >
                        Short Film
                      </button>
                    </div>
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-medium text-content-muted">URL</label>
                    <input
                      type="url"
                      value={addLinkUrl}
                      onChange={(e) => setAddLinkUrl(e.target.value)}
                      placeholder="https://space.bilibili.com/.../seriesdetail?sid=..."
                      className="w-full rounded border border-border px-2.5 py-2 text-sm"
                      required
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-medium text-content-muted">Profile</label>
                    <select
                      value={addLinkProfileId}
                      onChange={(e) => setAddLinkProfileId(e.target.value)}
                      className="w-full rounded border border-border px-2.5 py-2 text-sm"
                    >
                      {renderProfiles.length === 0 ? (
                        <option value="">Chưa có render profile</option>
                      ) : (
                        renderProfiles.map((p) => (
                          <option key={p.id} value={String(p.id)}>
                            {p.name || p.id}
                          </option>
                        ))
                      )}
                    </select>
                  </div>
                  <div>
                    <label className="mb-1 block text-xs font-medium text-content-muted">Upload channel</label>
                    <select
                      value={addLinkChannelId}
                      onChange={(e) => setAddLinkChannelId(e.target.value)}
                      className="w-full rounded border border-border px-2.5 py-2 text-sm"
                    >
                      {channels.length === 0 ? (
                        <option value="">Chưa có kênh upload</option>
                      ) : (
                        channels.map((channel) => (
                          <option key={channel.id} value={channel.id}>
                            {channel.name || channel.id}
                          </option>
                        ))
                      )}
                    </select>
                  </div>
                  <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-sm text-content">
                    <input
                      type="checkbox"
                      checked={addLinkSeriesReuse}
                      onChange={(e) => setAddLinkSeriesReuse(e.target.checked)}
                      className="mt-0.5 h-4 w-4 rounded border-border-strong text-primary"
                    />
                    <span>
                      <span className="font-medium">Seri — dịch tiêu đề một lần</span>
                      <span className="mt-0.5 block text-xs text-content-subtle">
                        Các tập sau chỉ dùng lại tiêu đề đã dịch; số tập do hệ thống khi đăng (TikTok/YouTube).
                      </span>
                    </span>
                  </label>
                  <button
                    type="submit"
                    disabled={addLinkSubmitting || !addLinkUrl.trim() || !addLinkProfileId}
                    className="w-full rounded-lg bg-primary px-3 py-2 text-sm font-semibold text-white transition-colors hover:bg-primary/90 disabled:opacity-50"
                  >
                    {addLinkSubmitting ? 'Đang xử lý...' : 'Thêm Playlist'}
                  </button>
                </div>
              </form>
            ) : null}
            {loading ? (
              <div className="space-y-2 p-3"><SkeletonText lines={6} /></div>
            ) : (
              <div className="space-y-1 p-2">
                {playlists.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-border bg-surface px-4 py-8 text-center text-sm text-content-subtle">
                    <p className="font-semibold text-content">Chưa có playlist nào</p>
                    <p className="mt-1">Thêm playlist source để hệ thống quét video và đưa vào queue xử lý.</p>
                  </div>
                ) : null}
                {playlists.map((playlist) => (
                  <button
                    key={playlist.id}
                    type="button"
                    onClick={() => setSelectedId(playlist.id)}
                    className={`flex w-full items-center gap-3 rounded-xl border p-3 text-left transition-all ${
                      playlist.id === selectedId
                        ? 'border-primary/40 bg-surface shadow-sm ring-1 ring-primary/10'
                        : 'border-transparent bg-transparent hover:bg-surface-muted/60'
                    }`}
                  >
                    <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-indigo-100 text-indigo-500 outline outline-1 outline-indigo-200">
                      <ListVideo size={20} />
                    </div>
                    <div className="min-w-0 flex-1">
                      <h4 className="truncate text-sm font-medium text-content">
                        {playlist.title || playlist.url || playlist.id}
                      </h4>
                      <p className="mt-0.5 text-[11px] text-content-subtle">
                        {toCount(playlist.video_count)} videos • {toCount(playlist.pending_count)} pending
                      </p>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>

        <div className="card flex min-h-[320px] flex-col overflow-hidden border border-border p-0 shadow-sm">
          <div className="flex flex-col gap-4 border-b border-border bg-surface p-4 md:flex-row md:items-center md:justify-between">
            <div className="flex items-start gap-3">
              <div className="flex h-12 w-12 items-center justify-center rounded-xl border border-indigo-100/50 bg-indigo-500/10 text-indigo-500 shadow-sm">
                <ListVideo size={24} />
              </div>
              <div>
                <h2 className="text-base font-bold text-content">
                  {selectedPlaylist?.title || selectedPlaylist?.url || (playlists.length === 0 ? 'Chưa có playlist nào' : 'Select a playlist')}
                </h2>
                <div className="mt-1 flex flex-wrap items-center gap-3 text-xs font-medium text-content-subtle">
                  {selectedPlaylist?.url ? (
                    <a
                      href={selectedPlaylist.url}
                      target="_blank"
                      rel="noreferrer"
                      className="flex items-center gap-1 transition-colors hover:text-primary"
                    >
                      <ExternalLink size={12} /> View Source
                    </a>
                  ) : null}
                  {selectedPlaylist?.last_scan ? (
                    <span>Last scan: {toVietnamTime(selectedPlaylist.last_scan)}</span>
                  ) : null}
                </div>
              </div>
            </div>
            {selectedPlaylist ? (
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => void togglePlaylist(selectedPlaylist)}
                  className="rounded-lg border border-border bg-surface-muted px-4 py-2 text-xs font-semibold uppercase tracking-wide text-content transition-colors hover:bg-surface-muted"
                >
                  {selectedPlaylist.active ? 'Disable' : 'Enable'}
                </button>
                <button
                  type="button"
                  onClick={() => void rescanPlaylist(selectedPlaylist.id)}
                  className="rounded-lg border border-border bg-surface-muted px-4 py-2 text-xs font-semibold uppercase tracking-wide text-content transition-colors hover:bg-surface-muted"
                >
                  <RotateCw size={12} className="mr-1 inline-block" /> Rescan
                </button>
                <button
                  type="button"
                  onClick={() => void deletePlaylist(selectedPlaylist.id)}
                  className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2 text-xs font-semibold uppercase tracking-wide text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/15"
                >
                  <Trash2 size={12} className="mr-1 inline-block" /> Delete
                </button>
              </div>
            ) : null}
          </div>

          <div className="flex-1 overflow-y-auto bg-surface-muted">
            {loadingVideos ? (
              <SkeletonTable rows={6} cols={5} />
            ) : selectedPlaylist ? (
              <div className="w-full overflow-x-auto">
                <table className="w-full min-w-[980px] border-collapse text-left">
                  <thead className="sticky top-0 z-10 bg-surface shadow-[0_1px_0px_rgba(0,0,0,0.05)]">
                    <tr>
                      <th className="border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Order
                      </th>
                      <th className="border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Video
                      </th>
                      <th className="border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Render Profile
                      </th>
                      <th className="border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Channel
                      </th>
                      <th className="border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Voice
                      </th>
                      <th className="border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Status
                      </th>
                      <th className="border-b border-border px-4 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                        Actions
                      </th>
                    </tr>
                  </thead>
                  <tbody className="bg-surface">
                    {videos.map((video, index) => (
                      <tr key={video.id} className="border-b border-border last:border-0">
                        <td className="px-4 py-3.5">
                          <div className="flex items-center gap-1">
                            <button
                              type="button"
                              disabled={index === 0}
                              onClick={() => void moveVideo(video.id, -1)}
                              className="rounded border border-border p-1 text-content-subtle hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-40"
                            >
                              <ChevronUp size={12} />
                            </button>
                            <button
                              type="button"
                              disabled={index === videos.length - 1}
                              onClick={() => void moveVideo(video.id, 1)}
                              className="rounded border border-border p-1 text-content-subtle hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-40"
                            >
                              <ChevronDown size={12} />
                            </button>
                            <span className="ml-2 text-xs font-mono text-content-subtle">#{index + 1}</span>
                          </div>
                        </td>
                        <td className="px-4 py-3.5">
                          <div className="max-w-[280px]">
                            <p className="truncate text-sm font-medium text-content">
                              {video.translated_title || video.title || video.id}
                            </p>
                            <p className="mt-0.5 font-mono text-[11px] text-content-subtle">
                              {video.id} • {toVietnamTime(video.created_at)}
                            </p>
                          </div>
                        </td>
                        <td className="px-4 py-3.5">
                          <select
                            value={video.profile_id || ''}
                            onChange={(event) =>
                              void updateVideoConfig(video.id, { profile_id: event.target.value })
                            }
                            className="w-full max-w-[150px] rounded border border-border bg-surface px-2 py-1 text-xs shadow-sm"
                          >
                            {renderProfiles.map((profile) => (
                              <option key={String(profile.id ?? profile.name)} value={String(profile.id ?? '')}>
                                {profile.name || profile.id}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td className="px-4 py-3.5">
                          <select
                            value={video.channel_id || ''}
                            onChange={(event) =>
                              void updateVideoConfig(video.id, { channel_id: event.target.value })
                            }
                            className="w-full max-w-[150px] rounded border border-border bg-surface px-2 py-1 text-xs shadow-sm"
                          >
                            <option value="">Select...</option>
                            {channels.map((channel) => (
                              <option key={channel.id} value={channel.id}>
                                {channel.name || channel.id}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td className="px-4 py-3.5">
                          <select
                            value={video.voice_id || 'auto'}
                            onChange={(event) =>
                              void updateVideoConfig(video.id, { voice_id: event.target.value })
                            }
                            className="w-full max-w-[150px] rounded border border-border bg-surface px-2 py-1 text-xs shadow-sm"
                          >
                            <option value="auto">Auto</option>
                            {voices.map((voice) => (
                              <option key={voice.id} value={voice.id}>
                                {voice.name || voice.id}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td className="px-4 py-3.5 text-sm">
                          <span className="rounded border border-border bg-surface-muted px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wider text-content-muted">
                            {pipelineStatus(video)}
                          </span>
                        </td>
                        <td className="px-4 py-3.5 text-right">
                          <div className="inline-flex items-center gap-2">
                            <button
                              type="button"
                              onClick={() => {
                                setReupVideoId(video.id);
                                setSelectedReupChannels([]);
                              }}
                              className="rounded border border-emerald-500/30 bg-emerald-500/10 px-2 py-1 text-xs font-semibold text-emerald-600 dark:text-emerald-300 transition-colors hover:bg-emerald-500/15"
                            >
                              <UploadCloud size={12} className="inline-block" /> Reup
                            </button>
                            <button
                              type="button"
                              onClick={() => void removeVideo(video.id)}
                              className="rounded border border-rose-500/30 bg-rose-500/10 px-2 py-1 text-xs font-semibold text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/15"
                            >
                              <Trash2 size={12} className="inline-block" /> Remove
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
                    {videos.length === 0 ? (
                      <tr>
                        <td colSpan={7} className="px-4 py-12 text-center text-sm text-content-subtle">
                          Playlist queue is empty.
                        </td>
                      </tr>
                    ) : null}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="flex flex-col items-center justify-center px-6 py-16 text-center text-sm text-content-subtle">
                <p className="font-semibold text-content">{playlists.length === 0 ? 'Chưa có playlist nào' : 'Select a playlist'}</p>
                <p className="mt-1">{playlists.length === 0 ? 'Thêm playlist source để hệ thống quét video và đưa vào queue xử lý.' : 'Select a playlist to inspect and manage its queued videos.'}</p>
              </div>
            )}
          </div>
        </div>
      </div>

      {reupVideoId ? (
        <div className="card">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <h2 className="text-base font-semibold text-content">Reup Video To Channels</h2>
              <p className="mt-1 text-sm text-content-subtle">
                Tạo upload execution mới cho video đã chọn. Video ID: {reupVideoId}
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                setReupVideoId(null);
                setSelectedReupChannels([]);
              }}
              className="rounded-lg border border-border px-3 py-2 text-xs font-semibold text-content"
            >
              Close
            </button>
          </div>

          <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
            {channels.map((channel) => {
              const selected = selectedReupChannels.includes(channel.id);
              return (
                <button
                  key={channel.id}
                  type="button"
                  onClick={() => toggleReupChannel(channel.id)}
                  className={`rounded-xl border px-4 py-3 text-left transition-all ${
                    selected
                      ? 'border-primary bg-primary/10 text-primary'
                      : 'border-border bg-surface text-content hover:bg-surface-muted'
                  }`}
                >
                  <div className="flex items-center justify-between gap-3">
                    <span className="font-semibold">{channel.name || channel.id}</span>
                    <span className="text-xs uppercase">{selected ? 'selected' : 'idle'}</span>
                  </div>
                </button>
              );
            })}
          </div>

          <div className="mt-5 flex items-center justify-between">
            <p className="text-sm text-content-subtle">
              Selected: {selectedReupChannels.length} channel(s)
            </p>
            <button
              type="button"
              disabled={saving || selectedReupChannels.length === 0}
              onClick={() => void submitReup()}
              className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-60"
            >
              {saving ? 'Creating...' : 'Create Reup Job'}
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
};
