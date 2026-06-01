import React, { useMemo, useState } from 'react';
import { SkeletonTable } from '../components/ui';
import {
  ExternalLink,
  RefreshCw,
  Search,
  Trash2,
  UploadCloud,
} from '../components/icons';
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
      tone: 'text-amber-600 dark:text-amber-300 bg-amber-500/10 border-amber-500/40',
    },
    {
      label: 'Uploading',
      value: loading ? '...' : String(uploadingCount),
      tone: 'text-sky-600 dark:text-sky-300 bg-sky-500/10 border-sky-500/40',
    },
    {
      label: 'Done',
      value: loading ? '...' : String(successCount),
      tone: 'text-emerald-600 dark:text-emerald-300 bg-emerald-500/10 border-emerald-500/40',
    },
    {
      label: 'Failed',
      value: loading ? '...' : String(failedCount),
      tone: 'text-rose-600 dark:text-rose-300 bg-rose-500/10 border-rose-500/40',
    },
    {
      label: 'Sẵn sàng tạo lượt upload',
      value: loading ? '...' : String(completedJobsCount),
      tone: 'text-violet-700 dark:text-violet-300 bg-violet-500/10 border-violet-200/70',
    },
  ];
  const showExecutionSection = activeTab !== 'completed';
  const showReadySection = activeTab === 'all' || activeTab === 'completed';

  const renderExecutionTable = (items: DisplayEntry[]) => (
    <div className="card overflow-hidden p-0">
      <div className="flex flex-col gap-3 border-b border-border bg-surface p-4 lg:flex-row lg:items-center lg:justify-between">
        <div>
          <div className="text-sm font-medium text-content">
            {loading ? 'Syncing upload tasks...' : `${items.length} upload task(s)`}
          </div>
          <div className="mt-1 text-xs text-content-subtle">
            Retry, cancel và mở local output chỉ áp dụng cho các execution entry đang có trong queue.
          </div>
        </div>
        <div className="relative">
          <label htmlFor="queue-search" className="sr-only">
            Search titles or IDs
          </label>
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-content-subtle" />
          <input
            id="queue-search"
            type="text"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search upload execution..."
            className="w-full rounded-lg border border-border bg-surface py-1.5 pl-9 pr-4 text-sm shadow-inner transition-all outline-none focus:border-primary/50 focus:ring-2 focus:ring-primary/20 sm:w-72"
          />
        </div>
      </div>

      {loading ? (
        <SkeletonTable rows={6} cols={6} />
      ) : (
        <div className="w-full">
          <table className="w-full table-fixed border-collapse text-left">
            <thead>
              <tr className="bg-surface-muted">
                <th className="w-[38%] border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Video / Title
                </th>
                <th className="w-[17%] border-b border-border px-3 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Channel
                </th>
                <th className="w-[12%] border-b border-border px-3 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Status
                </th>
                <th className="w-[21%] border-b border-border px-3 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Timing
                </th>
                <th className="w-[12%] border-b border-border px-3 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Actions
                </th>
              </tr>
            </thead>
            <tbody className="bg-surface">
              {items.map((entry) => {
                const title = entry.translated_title || entry.title || 'Untitled upload';
                const status = entry.queue_status || 'unknown';
                return (
                  <tr
                    key={`${entry.kind}-${entry.channel_id || 'none'}-${entry.job_id}`}
                    className="group border-b border-border transition-colors last:border-0 hover:bg-primary/5"
                  >
                    <td className="px-4 py-3.5 align-top">
                      <div className="min-w-0 space-y-1">
                        <span className="block font-mono text-xs text-sky-500">{entry.job_id}</span>
                        <span className="block overflow-hidden text-ellipsis whitespace-nowrap text-sm font-medium text-content" title={title}>
                          {title}
                        </span>
                        {entry.source_url ? (
                          <a
                            href={entry.source_url}
                            target="_blank"
                            rel="noreferrer"
                            className="block overflow-hidden text-ellipsis whitespace-nowrap text-xs text-content-subtle hover:text-primary"
                            title={entry.source_url}
                          >
                            {entry.source_url}
                          </a>
                        ) : null}
                      </div>
                    </td>
                    <td className="px-3 py-3.5 align-top text-sm text-content-muted">
                      <span className="line-clamp-2 break-words" title={entry.channel_name || entry.channel_id || 'No channel selected'}>
                        {entry.channel_name || entry.channel_id || 'No channel selected'}
                      </span>
                    </td>
                    <td className="px-3 py-3.5 align-top">
                      <span
                        className={`inline-flex max-w-full items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${statusClassName(status)}`}
                      >
                        {status}
                      </span>
                    </td>
                    <td className="px-3 py-3.5 align-top text-xs text-content-subtle">
                      <div className="space-y-1">
                        <div>
                          <span className="text-content-muted">Schedule: </span>
                          {entry.scheduled_time
                            ? toVietnamTime(entry.scheduled_time)
                            : entry.channel_name
                              ? 'Immediate'
                              : '—'}
                        </div>
                        <div>
                          <span className="text-content-muted">Created: </span>
                          {toVietnamTime(entry.created_at || entry.updated_at)}
                        </div>
                      </div>
                    </td>
                    <td className="px-3 py-3.5 text-right align-top">
                      <div className="inline-flex items-center gap-1">
                        {entry.channel_id ? (
                          <button
                            type="button"
                            onClick={() => openVideo(entry)}
                            className="rounded-md p-1.5 text-content-subtle transition-colors hover:bg-primary/10 hover:text-primary"
                            title="Open local video"
                          >
                            <ExternalLink size={16} />
                          </button>
                        ) : null}
                        {status === 'failed' ? (
                          <button
                            type="button"
                            onClick={() => void retryUpload(entry)}
                            className="rounded-md p-1.5 text-amber-500 transition-colors hover:bg-amber-500/10"
                            title="Retry upload"
                          >
                            <RefreshCw size={16} />
                          </button>
                        ) : null}
                        {status === 'pending' ? (
                          <button
                            type="button"
                            onClick={() => void cancelUpload(entry)}
                            className="rounded-md p-1.5 text-rose-500 transition-colors hover:bg-rose-500/10"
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
                            className="rounded-md p-1.5 text-emerald-600 dark:text-emerald-300 transition-colors hover:bg-emerald-500/10"
                            title="Requeue to channels"
                          >
                            <UploadCloud size={16} />
                          </button>
                        ) : null}
                        {entry.channel_id && entry.job_id ? (
                          <button
                            type="button"
                            onClick={() => void deleteUpload(entry)}
                            className="rounded-md p-1.5 text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/10"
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
                  <td colSpan={5} className="px-5 py-10 text-center text-sm text-content-subtle">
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
      <div className="flex flex-col gap-3 border-b border-border bg-surface p-4 lg:flex-row lg:items-center lg:justify-between">
        <div>
          <div className="text-sm font-medium text-content">
            {loading ? 'Syncing ready jobs...' : `${items.length} job(s) ready to requeue`}
          </div>
          <div className="mt-1 text-xs text-content-subtle">
            Đây là các job đã xử lý xong nhưng chưa có upload execution tương ứng trong queue hiện tại.
          </div>
        </div>
        <div className="relative">
          <label htmlFor="requeue-search" className="sr-only">
            Search completed jobs
          </label>
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-content-subtle" />
          <input
            id="requeue-search"
            type="text"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search ready jobs..."
            className="w-full rounded-lg border border-border bg-surface py-1.5 pl-9 pr-4 text-sm shadow-inner transition-all outline-none focus:border-primary/50 focus:ring-2 focus:ring-primary/20 sm:w-72"
          />
        </div>
      </div>

      {loading ? (
        <SkeletonTable rows={5} cols={5} />
      ) : (
        <div className="w-full">
          <table className="w-full table-fixed border-collapse text-left">
            <thead>
              <tr className="bg-surface-muted">
                <th className="w-[42%] border-b border-border px-4 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Job / Title
                </th>
                <th className="w-[34%] border-b border-border px-3 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Source
                </th>
                <th className="w-[16%] border-b border-border px-3 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Completed
                </th>
                <th className="w-[8%] border-b border-border px-3 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                  Act
                </th>
              </tr>
            </thead>
            <tbody className="bg-surface">
              {items.map((entry) => {
                const title = entry.translated_title || entry.title || 'Untitled job';
                return (
                  <tr
                    key={`${entry.kind}-${entry.job_id}`}
                    className="group border-b border-border transition-colors last:border-0 hover:bg-primary/5"
                  >
                    <td className="px-4 py-3.5 align-top">
                      <div className="min-w-0 space-y-1">
                        <span className="block font-mono text-xs text-sky-500">{entry.job_id}</span>
                        <span className="block overflow-hidden text-ellipsis whitespace-nowrap text-sm font-medium text-content" title={title}>
                          {title}
                        </span>
                      </div>
                    </td>
                    <td className="px-3 py-3.5 align-top text-sm text-content-subtle">
                      {entry.source_url ? (
                        <a
                          href={entry.source_url}
                          target="_blank"
                          rel="noreferrer"
                          className="block overflow-hidden text-ellipsis whitespace-nowrap text-xs text-content-subtle hover:text-primary"
                        >
                          {entry.source_url}
                        </a>
                      ) : (
                        '—'
                      )}
                    </td>
                    <td className="px-3 py-3.5 align-top text-xs text-content-subtle">
                      {toVietnamTime(entry.created_at || entry.updated_at)}
                    </td>
                    <td className="px-3 py-3.5 text-right align-top">
                      {entry.job_id ? (
                        <button
                          type="button"
                          onClick={() => {
                            setRequeueJobId(entry.job_id || null);
                            setSelectedChannels([]);
                          }}
                          className="rounded-md p-1.5 text-emerald-600 dark:text-emerald-300 transition-colors hover:bg-emerald-500/10"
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
                  <td colSpan={4} className="px-5 py-10 text-center text-sm text-content-subtle">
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
    <div className="space-y-4">
      <div className="flex flex-col gap-3 rounded-card border border-border bg-surface px-4 py-3 shadow-diffuse lg:flex-row lg:items-center lg:justify-between">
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
          onClick={() => void uploadQueueQuery.refetch()}
          className="flex shrink-0 items-center gap-2 self-start rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content transition-all hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 lg:self-auto"
        >
          <RefreshCw size={15} />
          Refresh
        </button>
      </div>

      {error || uploadQueueQuery.isError ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {error || uploadQueueQuery.error?.message || 'Failed to load upload queue'}
        </div>
      ) : null}

      {message ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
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
              activeTab === key ? 'bg-primary text-white' : 'bg-surface text-content-muted hover:bg-surface-muted'
            }`}
          >
            {label} <span className="ml-1 text-xs opacity-80">{count}</span>
          </button>
        ))}
      </div>

      {showExecutionSection && channelList.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm text-content-subtle">Filter channel:</span>
          <button
            type="button"
            onClick={() => setChannelFilter('')}
            className={`rounded-lg px-3 py-1 text-xs ${
              channelFilter === '' ? 'bg-primary text-white' : 'bg-surface text-content-muted'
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
                channelFilter === channel.id ? 'bg-primary text-white' : 'bg-surface text-content-muted'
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
              <h2 className="text-base font-semibold text-content">Requeue To Channels</h2>
              <p className="mt-1 text-sm text-content-subtle">
                Tạo upload execution mới từ job đã hoàn tất. Job ID: {requeueJobId}
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                setRequeueJobId(null);
                setSelectedChannels([]);
              }}
              className="rounded-lg border border-border px-3 py-2 text-xs font-semibold text-content"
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
                      : 'border-border bg-surface text-content hover:bg-surface-muted'
                  } ${disabled ? 'cursor-not-allowed opacity-50' : ''}`}
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold">{profile.name || profile.id}</span>
                    <span className="text-xs uppercase">{profile.platform}</span>
                  </div>
                  {profile.schedule?.times?.length ? (
                    <div className="mt-1 text-xs text-content-subtle">
                      {profile.schedule.times.join(', ')}
                      {profile.schedule.max_per_day ? ` (max ${profile.schedule.max_per_day}/day)` : ''}
                    </div>
                  ) : null}
                  {profile.platform === 'facebook' ? (
                    <div
                      className={`mt-1 text-[10px] ${
                        profile.fanpage_ready ? 'text-emerald-600 dark:text-emerald-300' : 'text-rose-600 dark:text-rose-300'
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
            <p className="text-sm text-content-subtle">Selected: {selectedChannels.length} channel(s)</p>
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
