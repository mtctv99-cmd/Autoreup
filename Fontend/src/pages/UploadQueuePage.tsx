import React, { useMemo, useState } from 'react';
import {
  ExternalLink,
  LoaderCircle,
  RefreshCw,
  Search,
  Trash2,
  UploadCloud,
} from 'lucide-react';
import { API_BASE_URL, apiRequest, getApiKey, statusClassName, toVietnamTime } from '../lib/api';
import { useInvalidateQuery, useQuery } from '../lib/query';

type QueueEntry = {
  job_id?: string;
  title?: string;
  translated_title?: string;
  source_url?: string;
  channel_id?: string;
  channel_name?: string;
  platform?: string;
  created_at?: string;
  updated_at?: string;
  scheduled_time?: string | null;
  queue_status?: string;
  uploaded_video_url?: string;
  channel_url?: string;
};

type QueueStats = {
  totals?: Record<string, number>;
} | null;

type BrowserProfile = {
  id: string;
  name?: string;
  platform?: string;
  facebook_role?: string;
  fanpage_ready?: boolean;
  page_ready?: boolean;
  schedule?: {
    times?: string[];
    max_per_day?: number;
  } | null;
};

type CompletedJob = {
  id: string;
  title?: string;
  translated_title?: string;
  video_url?: string;
  url?: string;
  created_at?: string;
};

type ActiveTab = 'all' | 'pending' | 'uploading' | 'done' | 'failed' | 'completed';
type DisplayEntry = QueueEntry & {
  kind: 'queue' | 'completed';
};

export const UploadQueuePage: React.FC = () => {
  const [activeTab, setActiveTab] = useState<ActiveTab>('all');
  const [channelFilter, setChannelFilter] = useState('');
  const [selectedChannels, setSelectedChannels] = useState<string[]>([]);
  const [requeueJobId, setRequeueJobId] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const invalidateQuery = useInvalidateQuery();

  const uploadQueueQuery = useQuery(
    'upload-queue:bootstrap',
    async () => {
      const [statsData, entriesData, jobsData, profilesData] = await Promise.all([
        apiRequest<QueueStats>('/api/upload-queue/stats'),
        apiRequest<{ entries: QueueEntry[] }>('/api/upload-queue/entries'),
        apiRequest<{ items: CompletedJob[] }>(
          '/api/v2/jobs?status=completed&status=published&status=publish_failed&limit=500'
        ),
        apiRequest<{ upload_profiles: BrowserProfile[] }>('/api/profiles/browser?type=upload'),
      ]);

      const queueEntries = entriesData.entries || [];
      const doneOrQueuedIds = new Set(queueEntries.map((entry) => entry.job_id).filter(Boolean));
      const completedOnly = (jobsData.items || []).filter((job) => !doneOrQueuedIds.has(job.id));

      return {
        stats: statsData,
        entries: queueEntries,
        completedJobs: completedOnly,
        uploadProfiles: profilesData.upload_profiles || [],
      };
    },
    { staleTime: 10_000, initialData: { stats: null, entries: [], completedJobs: [], uploadProfiles: [] } }
  );

  const stats = uploadQueueQuery.data?.stats || null;
  const entries = useMemo(
    () => uploadQueueQuery.data?.entries || [],
    [uploadQueueQuery.data?.entries]
  );
  const completedJobs = useMemo(
    () => uploadQueueQuery.data?.completedJobs || [],
    [uploadQueueQuery.data?.completedJobs]
  );
  const uploadProfiles = useMemo(
    () => (uploadQueueQuery.data?.uploadProfiles || []).filter((profile) => !(profile.platform === 'facebook' && profile.facebook_role === 'login')),
    [uploadQueueQuery.data?.uploadProfiles]
  );
  const loading = uploadQueueQuery.isLoading;

  const allEntriesCount = entries.length + completedJobs.length;

  const channelList = useMemo(() => {
    const seen = new Map<string, { id: string; name: string; platform?: string }>();
    entries.forEach((entry) => {
      if (entry.channel_id && !seen.has(entry.channel_id)) {
        seen.set(entry.channel_id, {
          id: entry.channel_id,
          name: entry.channel_name || entry.channel_id,
          platform: entry.platform,
        });
      }
    });
    return Array.from(seen.values());
  }, [entries]);

  const filteredEntries = useMemo<DisplayEntry[]>(() => {
    const keyword = search.trim().toLowerCase();
    const queueEntries = entries.filter((entry) => {
      if (activeTab === 'pending' && entry.queue_status !== 'pending') return false;
      if (activeTab === 'uploading' && entry.queue_status !== 'uploading') return false;
      if (activeTab === 'done' && entry.queue_status !== 'done') return false;
      if (activeTab === 'failed' && entry.queue_status !== 'failed') return false;
      if (channelFilter && entry.channel_id !== channelFilter) return false;

      if (!keyword) return true;
      return [
        entry.title,
        entry.translated_title,
        entry.channel_name,
        entry.channel_id,
        entry.job_id,
        entry.source_url,
      ]
        .filter(Boolean)
        .some((value) => String(value).toLowerCase().includes(keyword));
    });

    if (activeTab !== 'completed' && activeTab !== 'all') {
      return queueEntries.map((entry) => ({ ...entry, kind: 'queue' as const }));
    }

    const completedEntries: DisplayEntry[] =
      activeTab === 'all' || activeTab === 'completed'
        ? completedJobs
            .filter((job) => {
              if (!keyword) return true;
              return [job.id, job.title, job.translated_title, job.video_url]
                .filter(Boolean)
                .some((value) => String(value).toLowerCase().includes(keyword));
            })
            .map((job) => ({
              job_id: job.id,
              title: job.translated_title || job.title,
              translated_title: job.translated_title,
              source_url: job.video_url,
              created_at: job.created_at,
              queue_status: 'completed',
              kind: 'completed' as const,
            }))
        : [];

    if (activeTab === 'completed') {
      return completedEntries;
    }

    return [...queueEntries.map((entry) => ({ ...entry, kind: 'queue' as const })), ...completedEntries];
  }, [activeTab, channelFilter, completedJobs, entries, search]);

  const executionEntries = useMemo(
    () => filteredEntries.filter((entry) => entry.kind === 'queue'),
    [filteredEntries]
  );
  const readyToRequeueEntries = useMemo(
    () => filteredEntries.filter((entry) => entry.kind === 'completed'),
    [filteredEntries]
  );

  const openVideo = async (entry: QueueEntry) => {
    if (!entry.channel_id || !entry.job_id) {
      return;
    }

    try {
      const response = await fetch(
        `${API_BASE_URL}/api/upload-queue/open/${entry.channel_id}/${entry.job_id}`,
        {
          headers: {
            'X-API-Key': getApiKey() || '',
          },
        }
      );
      if (!response.ok) {
        setError(`Không thể mở video: ${response.status} ${response.statusText}`);
        return;
      }
      const blob = await response.blob();
      const blobUrl = URL.createObjectURL(blob);
      window.open(blobUrl, '_blank', 'noopener,noreferrer');
      setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không thể mở video');
    }
  };

  const retryUpload = async (entry: QueueEntry) => {
    if (!entry.channel_id || !entry.job_id) return;
    try {
      await apiRequest(`/api/upload-queue/retry/${entry.channel_id}/${entry.job_id}`, {
        method: 'POST',
      });
      setMessage('Upload re-queued successfully.');
      invalidateQuery('upload-queue:bootstrap');
      await uploadQueueQuery.refetch();
    } catch (retryError) {
      setError(retryError instanceof Error ? retryError.message : 'Failed to retry upload');
    }
  };

  const cancelUpload = async (entry: QueueEntry) => {
    if (!entry.channel_id || !entry.job_id) return;
    const confirmed = window.confirm(`Cancel pending upload ${entry.job_id}?`);
    if (!confirmed) return;

    try {
      await apiRequest(`/api/upload-queue/cancel/${entry.channel_id}/${entry.job_id}`, {
        method: 'DELETE',
      });
      setMessage('Upload cancelled.');
      invalidateQuery('upload-queue:bootstrap');
      await uploadQueueQuery.refetch();
    } catch (cancelError) {
      setError(cancelError instanceof Error ? cancelError.message : 'Failed to cancel upload');
    }
  };

  const deleteUpload = async (entry: QueueEntry) => {
    if (!entry.channel_id || !entry.job_id) return;
    const confirmed = window.confirm(`Delete upload video ${entry.job_id}?`);
    if (!confirmed) return;

    try {
      await apiRequest(`/api/upload-queue/delete/${entry.channel_id}/${entry.job_id}`, {
        method: 'DELETE',
      });
      setMessage('Upload video deleted.');
      invalidateQuery('upload-queue:bootstrap');
      await uploadQueueQuery.refetch();
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Failed to delete upload video');
    }
  };

  const submitRequeue = async () => {
    if (!requeueJobId || selectedChannels.length === 0) {
      return;
    }

    const invalidFacebookSelections = selectedChannels.filter((profileId) => {
      const profile = uploadProfiles.find((item) => item.id === profileId);
      return profile?.platform === 'facebook' && !profile.fanpage_ready && !profile.page_ready;
    });

    if (invalidFacebookSelections.length > 0) {
      setError('Có profile Facebook chưa cấu hình page_target. Vui lòng cập nhật trong Browser Identities.');
      return;
    }

    setSaving(true);
    try {
      await apiRequest('/api/upload-queue/requeue', {
        method: 'POST',
        body: {
          job_id: requeueJobId,
          channel_ids: selectedChannels,
        },
      });
      setMessage('Created upload queue entries successfully.');
      setRequeueJobId(null);
      setSelectedChannels([]);
      invalidateQuery('upload-queue:bootstrap');
      await uploadQueueQuery.refetch();
    } catch (requeueError) {
      setError(requeueError instanceof Error ? requeueError.message : 'Failed to requeue job');
    } finally {
      setSaving(false);
    }
  };

  const toggleSelectedChannel = (profileId: string) => {
    setSelectedChannels((current) =>
      current.includes(profileId) ? current.filter((item) => item !== profileId) : [...current, profileId]
    );
  };

  const pendingCount = stats?.totals?.pending || 0;
  const uploadingCount = stats?.totals?.uploading || 0;
  const successCount = stats?.totals?.done || 0;
  const failedCount = stats?.totals?.failed || 0;
  const completedJobsCount = completedJobs.length;
  const headerStats = [
    {
      label: 'Pending',
      value: loading ? '...' : String(pendingCount),
      tone: 'text-amber-700 bg-amber-50/70 border-amber-200/70',
    },
    {
      label: 'Uploading',
      value: loading ? '...' : String(uploadingCount),
      tone: 'text-blue-700 bg-blue-50/70 border-blue-200/70',
    },
    {
      label: 'Done',
      value: loading ? '...' : String(successCount),
      tone: 'text-emerald-700 bg-emerald-50/70 border-emerald-200/70',
    },
    {
      label: 'Failed',
      value: loading ? '...' : String(failedCount),
      tone: 'text-rose-700 bg-rose-50/70 border-rose-200/70',
    },
    {
      label: 'Sẵn sàng tạo lượt upload',
      value: loading ? '...' : String(completedJobsCount),
      tone: 'text-violet-700 bg-violet-50/70 border-violet-200/70',
    },
  ];
  const showExecutionSection = activeTab !== 'completed';
  const showReadySection = activeTab === 'all' || activeTab === 'completed';

  const renderExecutionTable = (items: DisplayEntry[]) => (
    <div className="card overflow-hidden p-0">
      <div className="flex flex-col gap-3 border-b border-slate-100 bg-white p-4 lg:flex-row lg:items-center lg:justify-between">
        <div>
          <div className="text-sm font-medium text-slate-700">
            {loading ? 'Syncing upload tasks...' : `${items.length} upload task(s)`}
          </div>
          <div className="mt-1 text-xs text-slate-500">
            Retry, cancel và mở local output chỉ áp dụng cho các execution entry đang có trong queue.
          </div>
        </div>
        <div className="relative">
          <label htmlFor="queue-search" className="sr-only">
            Search titles or IDs
          </label>
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
          <input
            id="queue-search"
            type="text"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search upload execution..."
            className="w-full rounded-lg border border-slate-200 bg-white py-1.5 pl-9 pr-4 text-sm shadow-inner transition-all outline-none focus:border-primary/50 focus:ring-2 focus:ring-primary/20 sm:w-72"
          />
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center px-6 py-12 text-sm text-slate-500">
          <LoaderCircle size={18} className="mr-2 animate-spin" />
          Loading queue entries...
        </div>
      ) : (
        <div className="w-full overflow-x-auto">
          <table className="w-full min-w-[980px] border-collapse text-left">
            <thead>
              <tr className="bg-slate-50/50">
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Video / Title
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Channel
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Status
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Schedule
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Time
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Actions
                </th>
              </tr>
            </thead>
            <tbody className="bg-white">
              {items.map((entry) => {
                const title = entry.translated_title || entry.title || 'Untitled upload';
                const status = entry.queue_status || 'unknown';
                return (
                  <tr
                    key={`${entry.kind}-${entry.channel_id || 'none'}-${entry.job_id}`}
                    className="group border-b border-slate-100 transition-colors last:border-0 hover:bg-primary/5"
                  >
                    <td className="px-5 py-3.5">
                      <div className="flex flex-col">
                        <span className="font-mono text-xs text-blue-500">{entry.job_id}</span>
                        <span className="max-w-[320px] truncate text-sm font-medium text-slate-800">
                          {title}
                        </span>
                        {entry.source_url ? (
                          <a
                            href={entry.source_url}
                            target="_blank"
                            rel="noreferrer"
                            className="truncate text-xs text-slate-500 hover:text-primary"
                          >
                            {entry.source_url}
                          </a>
                        ) : null}
                      </div>
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-600">
                      {entry.channel_name || entry.channel_id || 'No channel selected'}
                    </td>
                    <td className="px-5 py-3.5">
                      <span
                        className={`inline-flex items-center rounded border px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wider ${statusClassName(status)}`}
                      >
                        {status}
                      </span>
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-500">
                      {entry.scheduled_time
                        ? toVietnamTime(entry.scheduled_time)
                        : entry.channel_name
                          ? 'Immediate'
                          : '—'}
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-500">
                      {toVietnamTime(entry.created_at || entry.updated_at)}
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      <div className="inline-flex items-center gap-1">
                        {entry.channel_id ? (
                          <button
                            type="button"
                            onClick={() => openVideo(entry)}
                            className="rounded-md p-1.5 text-slate-400 transition-colors hover:bg-primary/10 hover:text-primary"
                            title="Open local video"
                          >
                            <ExternalLink size={16} />
                          </button>
                        ) : null}
                        {status === 'failed' ? (
                          <button
                            type="button"
                            onClick={() => void retryUpload(entry)}
                            className="rounded-md p-1.5 text-amber-500 transition-colors hover:bg-amber-50"
                            title="Retry upload"
                          >
                            <RefreshCw size={16} />
                          </button>
                        ) : null}
                        {status === 'pending' ? (
                          <button
                            type="button"
                            onClick={() => void cancelUpload(entry)}
                            className="rounded-md p-1.5 text-rose-500 transition-colors hover:bg-rose-50"
                            title="Cancel upload"
                          >
                            <Trash2 size={16} />
                          </button>
                        ) : null}
                        {status === 'done' && entry.job_id ? (
                          <button
                            type="button"
                            onClick={() => {
                              setRequeueJobId(entry.job_id || null);
                              setSelectedChannels([]);
                            }}
                            className="rounded-md p-1.5 text-emerald-600 transition-colors hover:bg-emerald-50"
                            title="Requeue to channels"
                          >
                            <UploadCloud size={16} />
                          </button>
                        ) : null}
                        {entry.channel_id && entry.job_id ? (
                          <button
                            type="button"
                            onClick={() => void deleteUpload(entry)}
                            className="rounded-md p-1.5 text-rose-600 transition-colors hover:bg-rose-50"
                            title="Delete upload video"
                            aria-label="Delete upload video"
                          >
                            <Trash2 size={16} />
                          </button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                );
              })}
              {items.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-5 py-10 text-center text-sm text-slate-500">
                    Không có upload task phù hợp filter hiện tại.
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );

  const renderReadyToRequeueTable = (items: DisplayEntry[]) => (
    <div className="card overflow-hidden p-0">
      <div className="flex flex-col gap-3 border-b border-slate-100 bg-white p-4 lg:flex-row lg:items-center lg:justify-between">
        <div>
          <div className="text-sm font-medium text-slate-700">
            {loading ? 'Syncing ready jobs...' : `${items.length} job(s) ready to requeue`}
          </div>
          <div className="mt-1 text-xs text-slate-500">
            Đây là các job đã xử lý xong nhưng chưa có upload execution tương ứng trong queue hiện tại.
          </div>
        </div>
        <div className="relative">
          <label htmlFor="requeue-search" className="sr-only">
            Search completed jobs
          </label>
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
          <input
            id="requeue-search"
            type="text"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search ready jobs..."
            className="w-full rounded-lg border border-slate-200 bg-white py-1.5 pl-9 pr-4 text-sm shadow-inner transition-all outline-none focus:border-primary/50 focus:ring-2 focus:ring-primary/20 sm:w-72"
          />
        </div>
      </div>

      {loading ? (
        <div className="flex items-center justify-center px-6 py-12 text-sm text-slate-500">
          <LoaderCircle size={18} className="mr-2 animate-spin" />
          Loading ready jobs...
        </div>
      ) : (
        <div className="w-full overflow-x-auto">
          <table className="w-full min-w-[860px] border-collapse text-left">
            <thead>
              <tr className="bg-slate-50/50">
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Job / Title
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Source
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Completed At
                </th>
                <th className="border-b border-slate-200 px-5 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  Actions
                </th>
              </tr>
            </thead>
            <tbody className="bg-white">
              {items.map((entry) => {
                const title = entry.translated_title || entry.title || 'Untitled job';
                return (
                  <tr
                    key={`${entry.kind}-${entry.job_id}`}
                    className="group border-b border-slate-100 transition-colors last:border-0 hover:bg-primary/5"
                  >
                    <td className="px-5 py-3.5">
                      <div className="flex flex-col">
                        <span className="font-mono text-xs text-blue-500">{entry.job_id}</span>
                        <span className="max-w-[420px] truncate text-sm font-medium text-slate-800">
                          {title}
                        </span>
                      </div>
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-500">
                      {entry.source_url ? (
                        <a
                          href={entry.source_url}
                          target="_blank"
                          rel="noreferrer"
                          className="truncate text-xs text-slate-500 hover:text-primary"
                        >
                          {entry.source_url}
                        </a>
                      ) : (
                        '—'
                      )}
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-500">
                      {toVietnamTime(entry.created_at || entry.updated_at)}
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      {entry.job_id ? (
                        <button
                          type="button"
                          onClick={() => {
                            setRequeueJobId(entry.job_id || null);
                            setSelectedChannels([]);
                          }}
                          className="rounded-md p-1.5 text-emerald-600 transition-colors hover:bg-emerald-50"
                          title="Requeue to channels"
                        >
                          <UploadCloud size={16} />
                        </button>
                      ) : null}
                    </td>
                  </tr>
                );
              })}
              {items.length === 0 ? (
                <tr>
                  <td colSpan={4} className="px-5 py-10 text-center text-sm text-slate-500">
                    No completed jobs are waiting for requeue.
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-3">
          <div>
          <h1 className="heading-1">Upload Queue</h1>
          <p className="mt-1 text-sm text-slate-500">
            Theo dõi và điều khiển upload execution: retry, cancel, open local output, và requeue job đã xử lý xong sang channel khác.
          </p>
          </div>
          <div className="flex flex-wrap gap-2">
            {headerStats.map(({ label, value, tone }) => (
              <div
                key={label}
                className={`inline-flex items-center gap-2 rounded-full border px-3 py-2 text-sm shadow-sm ${tone}`}
              >
                <span className="font-medium">{label}</span>
                <span className="rounded-full bg-white/80 px-2 py-0.5 text-xs font-semibold text-slate-900">
                  {value}
                </span>
              </div>
            ))}
          </div>
        </div>
        <button
          type="button"
          onClick={() => void uploadQueueQuery.refetch()}
          className="flex items-center gap-2 self-start rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
        >
          <RefreshCw size={16} />
          Refresh
        </button>
      </div>

      {error || uploadQueueQuery.isError ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error || uploadQueueQuery.error?.message || 'Failed to load upload queue'}
        </div>
      ) : null}

      {message ? (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
          {message}
        </div>
      ) : null}

      <div className="flex flex-wrap gap-2">
        {[
          ['all', 'All', allEntriesCount],
          ['pending', 'Pending', pendingCount],
          ['uploading', 'Uploading', uploadingCount],
          ['done', 'Done', successCount],
          ['failed', 'Failed', failedCount],
          ['completed', 'Sẵn sàng tạo lượt upload', completedJobsCount],
        ].map(([key, label, count]) => (
          <button
            key={key}
            type="button"
            onClick={() => setActiveTab(key as ActiveTab)}
            className={`rounded-lg px-4 py-2 text-sm font-medium transition-colors ${
              activeTab === key ? 'bg-primary text-white' : 'bg-white text-slate-600 hover:bg-slate-100'
            }`}
          >
            {label} <span className="ml-1 text-xs opacity-80">{count}</span>
          </button>
        ))}
      </div>

      {showExecutionSection && channelList.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm text-slate-500">Filter channel:</span>
          <button
            type="button"
            onClick={() => setChannelFilter('')}
            className={`rounded-lg px-3 py-1 text-xs ${
              channelFilter === '' ? 'bg-primary text-white' : 'bg-white text-slate-600'
            }`}
          >
            All
          </button>
          {channelList.map((channel) => (
            <button
              key={channel.id}
              type="button"
              onClick={() => setChannelFilter(channel.id)}
              className={`rounded-lg px-3 py-1 text-xs ${
                channelFilter === channel.id ? 'bg-primary text-white' : 'bg-white text-slate-600'
              }`}
            >
              {channel.name}
            </button>
          ))}
        </div>
      ) : null}

      {showExecutionSection ? renderExecutionTable(executionEntries) : null}

      {showReadySection ? renderReadyToRequeueTable(readyToRequeueEntries) : null}

      {requeueJobId ? (
        <div className="card">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-base font-semibold text-slate-800">Requeue To Channels</h2>
              <p className="mt-1 text-sm text-slate-500">
                Tạo upload execution mới từ job đã hoàn tất. Job ID: {requeueJobId}
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                setRequeueJobId(null);
                setSelectedChannels([]);
              }}
              className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-700"
            >
              Close
            </button>
          </div>

          <div className="mt-4 grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-3">
            {uploadProfiles.map((profile) => {
              const selected = selectedChannels.includes(profile.id);
              const disabled = profile.platform === 'facebook' && !profile.fanpage_ready && !profile.page_ready;
              return (
                <button
                  key={profile.id}
                  type="button"
                  disabled={disabled}
                  onClick={() => toggleSelectedChannel(profile.id)}
                  className={`rounded-xl border px-4 py-3 text-left transition-all ${
                    selected
                      ? 'border-primary bg-primary/10 text-primary'
                      : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50'
                  } ${disabled ? 'cursor-not-allowed opacity-50' : ''}`}
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold">{profile.name || profile.id}</span>
                    <span className="text-xs uppercase">{profile.platform}</span>
                  </div>
                  {profile.schedule?.times?.length ? (
                    <div className="mt-1 text-xs text-slate-500">
                      {profile.schedule.times.join(', ')}
                      {profile.schedule.max_per_day ? ` (max ${profile.schedule.max_per_day}/day)` : ''}
                    </div>
                  ) : null}
                  {profile.platform === 'facebook' ? (
                    <div
                      className={`mt-1 text-[10px] ${
                        profile.fanpage_ready ? 'text-emerald-600' : 'text-rose-600'
                      }`}
                    >
                      {profile.fanpage_ready ? 'Fanpage-ready' : 'Thiếu page_target'}
                    </div>
                  ) : null}
                </button>
              );
            })}
          </div>

          <div className="mt-5 flex items-center justify-between">
            <p className="text-sm text-slate-500">Selected: {selectedChannels.length} channel(s)</p>
            <button
              type="button"
              disabled={saving || selectedChannels.length === 0}
              onClick={() => void submitRequeue()}
              className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-white shadow-sm transition-all hover:bg-primary/90 disabled:opacity-60"
            >
              {saving ? 'Creating...' : 'Create Upload Entries'}
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
};
