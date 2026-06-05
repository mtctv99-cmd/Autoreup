import React, { useEffect, useMemo, useState } from 'react';
import { SkeletonTable } from '../components/ui';
import { Trash2, Plus, ExternalLink, RefreshCw, ChevronDown, ChevronUp } from '../components/icons';
import { apiRequest, toVietnamTime } from '../lib/api';

type ShortFilmJob = {
  job_id: string;
  episode_number?: number | null;
  title?: string;
  translated_title?: string;
  source_url?: string;
  status?: string;
  download_state?: string;
  watermark_state?: string;
  audio_chunk_state?: string;
  stt_state?: string;
  translate_state?: string;
  tts_state?: string;
  overlay_chunk_state?: string;
  final_concat_state?: string;
  publish_state?: string;
  final_video_path?: string;
  full_series_video_path?: string;
  queued_for_upload?: string;
  upload_state?: string;
  upload_error?: string;
  error_code?: string;
  error_message?: string;
  recovery_terminal_reason?: string;
  updated_at?: string;
};

type ShortFilmProgress = {
  total: number;
  running: number;
  failed: number;
  interrupted: number;
  final: number;
  queued_for_upload: number;
  uploaded: number;
};

type ShortFilmItem = {
  id: string;
  url: string;
  name: string;
  status: string;
  render_profile_id?: string;
  voice_id?: string | null;
  target_channels?: string[];
  full_series_video_path?: string | null;
  created_at: string;
  updated_at?: string;
  jobs?: ShortFilmJob[];
  progress?: ShortFilmProgress;
};

const STAGE_ORDER: Array<[keyof ShortFilmJob, string]> = [
  ['download_state', 'download'],
  ['watermark_state', 'watermark'],
  ['audio_chunk_state', 'audio'],
  ['stt_state', 'stt'],
  ['translate_state', 'dịch'],
  ['tts_state', 'tts'],
  ['overlay_chunk_state', 'overlay'],
  ['final_concat_state', 'final'],
  ['publish_state', 'publish'],
];

function currentStage(job: ShortFilmJob): string {
  if (job.status === 'failed') return 'failed';
  if (job.status === 'uploaded') return 'uploaded';
  for (const [key, label] of [...STAGE_ORDER].reverse()) {
    const value = String(job[key] || '');
    if (value && value !== 'pending' && value !== 'done') return `${label}: ${value}`;
  }
  const pending = STAGE_ORDER.find(([key]) => job[key] === 'pending');
  return pending ? `${pending[1]}: pending` : (job.status || 'unknown');
}

function statusTone(status?: string): string {
  const value = String(status || '').toLowerCase();
  if (value.includes('fail') || value.includes('terminal')) return 'bg-rose-500/10 text-rose-700 border-rose-500/20 dark:text-rose-300';
  if (value.includes('done') || value.includes('uploaded') || value.includes('ready')) return 'bg-emerald-500/10 text-emerald-700 border-emerald-500/20 dark:text-emerald-300';
  if (value.includes('running') || value.includes('retry') || value.includes('uploading')) return 'bg-amber-500/10 text-amber-700 border-amber-500/20 dark:text-amber-300';
  return 'bg-surface-muted text-content-muted border-border';
}

function progressOf(film: ShortFilmItem): ShortFilmProgress {
  return film.progress || {
    total: film.jobs?.length || 0,
    running: film.jobs?.filter((job) => job.status === 'running').length || 0,
    failed: film.jobs?.filter((job) => job.status === 'failed').length || 0,
    interrupted: film.jobs?.filter((job) => job.status === 'interrupted').length || 0,
    final: film.jobs?.filter((job) => Boolean(job.final_video_path)).length || 0,
    queued_for_upload: film.jobs?.filter((job) => String(job.queued_for_upload).toLowerCase() === 'true').length || 0,
    uploaded: film.jobs?.filter((job) => job.status === 'uploaded').length || 0,
  };
}

export const ShortFilmsPage: React.FC = () => {
  const [films, setFilms] = useState<ShortFilmItem[]>([]);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [addUrl, setAddUrl] = useState('');
  const [adding, setAdding] = useState(false);

  const totals = useMemo(() => films.reduce((acc, film) => {
    const progress = progressOf(film);
    acc.sources += 1;
    acc.jobs += progress.total;
    acc.final += progress.final;
    acc.failed += progress.failed;
    acc.upload += progress.queued_for_upload + progress.uploaded;
    return acc;
  }, { sources: 0, jobs: 0, final: 0, failed: 0, upload: 0 }), [films]);

  const loadFilms = async () => {
    setError(null);
    try {
      const result = await apiRequest<ShortFilmItem[]>('/api/v2/short-films');
      setFilms(result || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Lỗi tải danh sách');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadFilms();
  }, []);

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!addUrl.trim()) return;
    setAdding(true);
    setError(null);
    try {
      await apiRequest('/api/v2/short-films', {
        method: 'POST',
        body: { url: addUrl.trim() },
      });
      setAddUrl('');
      await loadFilms();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không thể thêm');
    } finally {
      setAdding(false);
    }
  };

  const handleRemove = async (id: string) => {
    if (!window.confirm('Xóa bản ghi này?')) return;
    try {
      await apiRequest(`/api/v2/short-films/${id}`, { method: 'DELETE' });
      await loadFilms();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Không thể xóa');
    }
  };

  return (
    <div className="flex h-[100dvh] flex-col">
      <header className="flex h-16 shrink-0 items-center justify-between border-b border-border bg-surface px-6">
        <div>
          <h1 className="text-xl font-bold tracking-tight text-content">Short Films</h1>
          <p className="mt-0.5 text-sm text-content-subtle">Xem đúng tiến độ từng tập, stage lỗi, final và upload queue.</p>
        </div>
        <button onClick={() => void loadFilms()} className="inline-flex items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm font-semibold text-content hover:bg-surface-muted">
          <RefreshCw size={16} /> Refresh
        </button>
      </header>

      <main className="flex-1 space-y-6 overflow-auto p-6">
        {error && <div className="rounded border border-rose-500/20 bg-rose-500/10 p-3 text-sm text-rose-600 dark:text-rose-300">{error}</div>}

        <div className="grid gap-3 md:grid-cols-5">
          <Stat label="Sources" value={totals.sources} />
          <Stat label="Tập" value={totals.jobs} />
          <Stat label="Final" value={totals.final} />
          <Stat label="Queued/Uploaded" value={totals.upload} />
          <Stat label="Failed" value={totals.failed} danger />
        </div>

        <form onSubmit={handleAdd} className="flex w-full max-w-3xl gap-2 rounded-xl border border-border bg-surface p-3 shadow-sm">
          <input
            type="text"
            className="flex-1 rounded-md border border-border bg-background px-3 py-2 text-sm"
            placeholder="URL Bilibili short film / list / video..."
            value={addUrl}
            onChange={(event) => setAddUrl(event.target.value)}
          />
          <button type="submit" disabled={adding || !addUrl.trim()} className="inline-flex items-center gap-2 rounded-md bg-primary px-4 py-2 text-sm font-semibold text-white disabled:opacity-50">
            <Plus size={16} /> {adding ? 'Đang thêm...' : 'Thêm'}
          </button>
        </form>

        <div className="overflow-hidden rounded-xl border border-border bg-surface shadow-sm">
          {loading ? <SkeletonTable columns={6} /> : (
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-border bg-surface-muted/50 text-xs font-semibold text-content-muted">
                  <th className="px-4 py-3">Source</th>
                  <th className="px-4 py-3">Progress</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3">Full series</th>
                  <th className="px-4 py-3">Updated</th>
                  <th className="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {films.length === 0 ? (
                  <tr><td colSpan={6} className="p-6 text-center text-sm text-content-subtle">Chưa có short film source.</td></tr>
                ) : films.map((film) => {
                  const progress = progressOf(film);
                  const isOpen = expanded === film.id;
                  return (
                    <React.Fragment key={film.id}>
                      <tr className="hover:bg-surface-muted/30">
                        <td className="px-4 py-3 text-sm">
                          <button onClick={() => setExpanded(isOpen ? null : film.id)} className="mr-2 inline-flex align-middle text-content-muted">
                            {isOpen ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
                          </button>
                          <span className="font-semibold text-content">{film.name || film.id}</span>
                          <div className="mt-1 break-all text-xs text-content-subtle">{film.url}</div>
                          <div className="mt-1 text-xs text-content-muted">ID: {film.id} · Target: {(film.target_channels || []).join(', ') || '-'}</div>
                        </td>
                        <td className="px-4 py-3 text-sm">
                          <div className="font-semibold text-content">{progress.final}/{progress.total} final</div>
                          <div className="text-xs text-content-subtle">upload {progress.queued_for_upload + progress.uploaded} · failed {progress.failed} · interrupted {progress.interrupted}</div>
                        </td>
                        <td className="px-4 py-3"><Badge value={film.status} /></td>
                        <td className="max-w-[260px] truncate px-4 py-3 text-xs text-content-subtle" title={film.full_series_video_path || ''}>{film.full_series_video_path || '-'}</td>
                        <td className="px-4 py-3 text-xs text-content-subtle">{toVietnamTime(film.updated_at || film.created_at)}</td>
                        <td className="px-4 py-3 text-right">
                          <a href={film.url} target="_blank" rel="noreferrer" className="mr-2 inline-flex rounded p-1 text-content-muted hover:bg-surface-muted"><ExternalLink size={16} /></a>
                          <button onClick={() => handleRemove(film.id)} className="inline-flex rounded p-1 text-rose-500 hover:bg-rose-500/10"><Trash2 size={16} /></button>
                        </td>
                      </tr>
                      {isOpen && (
                        <tr>
                          <td colSpan={6} className="bg-surface-muted/20 p-0">
                            <EpisodeTable jobs={film.jobs || []} />
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </main>
    </div>
  );
};

function Stat({ label, value, danger = false }: { label: string; value: number; danger?: boolean }) {
  return (
    <div className="rounded-xl border border-border bg-surface p-4 shadow-sm">
      <div className="text-xs font-semibold uppercase tracking-wide text-content-muted">{label}</div>
      <div className={`mt-1 text-2xl font-bold ${danger && value > 0 ? 'text-rose-500' : 'text-content'}`}>{value}</div>
    </div>
  );
}

function Badge({ value }: { value?: string }) {
  return <span className={`rounded border px-2 py-0.5 text-xs font-semibold ${statusTone(value)}`}>{value || '-'}</span>;
}

function EpisodeTable({ jobs }: { jobs: ShortFilmJob[] }) {
  if (jobs.length === 0) {
    return <div className="p-4 text-sm text-content-subtle">Chưa có tập/job nào được tạo cho source này.</div>;
  }
  return (
    <div className="overflow-x-auto p-3">
      <table className="w-full min-w-[900px] text-left text-xs">
        <thead>
          <tr className="text-content-muted">
            <th className="px-3 py-2">Tập</th>
            <th className="px-3 py-2">Job</th>
            <th className="px-3 py-2">Stage</th>
            <th className="px-3 py-2">Status</th>
            <th className="px-3 py-2">Final</th>
            <th className="px-3 py-2">Upload</th>
            <th className="px-3 py-2">Lỗi / Recovery</th>
            <th className="px-3 py-2">Updated</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {jobs.map((job) => (
            <tr key={job.job_id} className="bg-surface">
              <td className="px-3 py-2 font-semibold">{job.episode_number ?? '-'}</td>
              <td className="px-3 py-2">
                <div className="font-mono text-[11px]">{job.job_id.slice(0, 8)}</div>
                <div className="max-w-[260px] truncate text-content-subtle" title={job.translated_title || job.title || job.source_url}>{job.translated_title || job.title || job.source_url || '-'}</div>
              </td>
              <td className="px-3 py-2"><Badge value={currentStage(job)} /></td>
              <td className="px-3 py-2"><Badge value={job.status} /></td>
              <td className="px-3 py-2">{job.final_video_path ? '✅' : '—'}</td>
              <td className="px-3 py-2">{String(job.queued_for_upload).toLowerCase() === 'true' ? 'queued' : job.upload_state || '—'}</td>
              <td className="max-w-[300px] truncate px-3 py-2 text-rose-500" title={job.recovery_terminal_reason || job.upload_error || job.error_message || job.error_code}>
                {job.recovery_terminal_reason || job.upload_error || job.error_message || job.error_code || '—'}
              </td>
              <td className="px-3 py-2 text-content-subtle">{toVietnamTime(job.updated_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
