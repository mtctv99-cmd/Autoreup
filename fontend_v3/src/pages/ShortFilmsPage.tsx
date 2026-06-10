import { useState, useEffect, useCallback, Fragment } from 'react';
import { Button, Badge, SkeletonTable, EmptyState } from '../components/ui';
import { FilmSlate, Plus, RefreshCw, ExternalLink, Trash2, CaretDown, CaretUp } from '../lib/icons';
import { toVietnamTime } from '../lib/api';

interface ShortFilmJob {
  job_id: string;
  episode_number?: number;
  title?: string;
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
  queued_for_upload?: boolean;
  error_message?: string;
  updated_at?: string;
}

interface ShortFilmProgress {
  total: number;
  running: number;
  failed: number;
  final: number;
  uploaded: number;
}

interface ShortFilmItem {
  id: string;
  url: string;
  name: string;
  status: string;
  progress?: ShortFilmProgress;
  jobs?: ShortFilmJob[];
  created_at: string;
  updated_at: string;
}

function getShortFilms(): Promise<ShortFilmItem[]> {
  return fetch('/api/v2/short-films').then(r => {
    if (!r.ok) throw new Error('Failed to fetch short films');
    return r.json() as Promise<{ success: boolean; data: ShortFilmItem[] }>;
  }).then(json => json.data || []);
}

function createShortFilm(url: string): Promise<ShortFilmItem> {
  return fetch('/api/v2/short-films', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
  }).then(r => {
    if (!r.ok) throw new Error('Failed to create short film');
    return r.json() as Promise<{ success: boolean; data: ShortFilmItem }>;
  }).then(json => json.data || {} as ShortFilmItem);
}

function deleteShortFilm(id: string): Promise<void> {
  return fetch(`/api/v2/short-films/${id}`, { method: 'DELETE' }).then(r => {
    if (!r.ok) throw new Error('Failed to delete short film');
  });
}

function computeStage(job: ShortFilmJob): string {
  const stages = [
    'download_state', 'watermark_state', 'audio_chunk_state', 'stt_state',
    'translate_state', 'tts_state', 'overlay_chunk_state', 'final_concat_state', 'publish_state',
  ];
  for (const s of stages) {
    const v = (job as any)[s];
    if (v && v !== 'completed') return s.replace('_state', '').replace(/_/g, ' ');
  }
  return 'completed';
}

export function ShortFilmsPage() {
  const [films, setFilms] = useState<ShortFilmItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [urlInput, setUrlInput] = useState('');
  const [creating, setCreating] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());

  const fetchFilms = useCallback(() => {
    setLoading(true);
    setError(null);
    getShortFilms()
      .then(data => { setFilms(data); setLoading(false); })
      .catch(err => { setError(err.message); setLoading(false); });
  }, []);

  useEffect(() => { fetchFilms(); }, [fetchFilms]);

  const handleAdd = async () => {
    if (!urlInput.trim()) return;
    setCreating(true);
    try {
      await createShortFilm(urlInput.trim());
      setUrlInput('');
      await fetchFilms();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setCreating(false);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await deleteShortFilm(id);
      await fetchFilms();
    } catch (err: any) {
      setError(err.message);
    }
  };

  const toggleExpand = (id: string) => {
    setExpanded(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  };

  const stats = {
    sources: films.length,
    episodes: films.reduce((a, f) => a + (f.jobs?.length ?? 0), 0),
    final: films.reduce((a, f) => a + (f.progress?.final ?? 0), 0),
    uploaded: films.reduce((a, f) => a + (f.progress?.uploaded ?? 0), 0),
    failed: films.reduce((a, f) => a + (f.progress?.failed ?? 0), 0),
  };

  if (loading) return <SkeletonTable rows={5} />;
  if (error) return <EmptyState icon={FilmSlate} title="Error" description={error} />;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <FilmSlate className="h-6 w-6" />
          <h1 className="text-2xl font-bold">Short Films</h1>
        </div>
        <Button variant="ghost" size="sm" onClick={fetchFilms}>
          <RefreshCw className="h-4 w-4 mr-1" /> Refresh
        </Button>
      </div>

      <div className="flex gap-4 flex-wrap">
        <span className="inline-flex items-center rounded border border-border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-600 bg-slate-50 dark:text-slate-400 dark:bg-slate-950/40">Sources: {stats.sources}</span>
        <span className="inline-flex items-center rounded border border-border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-600 bg-slate-50 dark:text-slate-400 dark:bg-slate-950/40">Episodes: {stats.episodes}</span>
        <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-emerald-600 bg-emerald-50 dark:text-emerald-400 dark:bg-emerald-950/40">Final: {stats.final}</span>
        <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-blue-600 bg-blue-50 dark:text-blue-400 dark:bg-blue-950/40">Uploaded: {stats.uploaded}</span>
        <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-rose-600 bg-rose-50 dark:text-rose-400 dark:bg-rose-950/40">Failed: {stats.failed}</span>
      </div>

      <div className="flex gap-2">
        <input
          type="text"
          placeholder="Enter video URL..."
          value={urlInput}
          onChange={e => setUrlInput(e.target.value)}
          onKeyDown={e => e.key === 'Enter' && handleAdd()}
          className="flex-1 px-3 py-2 border rounded-md"
        />
        <Button onClick={handleAdd} disabled={creating || !urlInput.trim()}>
          <Plus className="h-4 w-4 mr-1" /> Add
        </Button>
      </div>

      {films.length === 0 ? (
        <EmptyState icon={FilmSlate} title="No short films" description="Add a URL above to get started." />
      ) : (
        <div className="border rounded-lg overflow-hidden">
          <table className="w-full">
            <thead className="bg-muted/50">
              <tr>
                <th className="px-4 py-2 text-left w-8"></th>
                <th className="px-4 py-2 text-left">Source</th>
                <th className="px-4 py-2 text-left">Progress</th>
                <th className="px-4 py-2 text-left">Status</th>
                <th className="px-4 py-2 text-left">Full Series Path</th>
                <th className="px-4 py-2 text-left">Updated</th>
                <th className="px-4 py-2 text-left">Link</th>
                <th className="px-4 py-2 text-left w-10"></th>
              </tr>
            </thead>
            <tbody>
              {films.map(film => (
                <Fragment key={film.id}>
  {/* fragment preserved */}
                  <tr className="border-t hover:bg-muted/30">
                    <td className="px-4 py-2">
                      <Button variant="ghost" size="sm" onClick={() => toggleExpand(film.id)}>
                        {expanded.has(film.id) ? <CaretUp className="h-4 w-4" /> : <CaretDown className="h-4 w-4" />}
                      </Button>
                    </td>
                    <td className="px-4 py-2 font-medium">{film.name}</td>
                    <td className="px-4 py-2">
                      {film.progress ? `${film.progress.final}/${film.progress.total}` : '-'}
                    </td>
                    <td className="px-4 py-2">
                      <Badge status={film.status || 'unknown'} />
                    </td>
                    <td className="px-4 py-2 text-sm text-muted-foreground truncate max-w-[200px]">
                      {film.jobs?.find(j => j.full_series_video_path)?.full_series_video_path || '-'}
                    </td>
                    <td className="px-4 py-2 text-sm text-muted-foreground">
                      {toVietnamTime(film.updated_at)}
                    </td>
                    <td className="px-4 py-2">
                      <a href={film.url} target="_blank" rel="noopener noreferrer">
                        <ExternalLink className="h-4 w-4" />
                      </a>
                    </td>
                    <td className="px-4 py-2">
                      <Button variant="ghost" size="sm" onClick={() => handleDelete(film.id)}>
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </td>
                  </tr>
                  {expanded.has(film.id) && (
                    <tr key={`${film.id}-detail`}>
                      <td colSpan={8} className="px-4 py-2 bg-muted/20">
                        {film.jobs && film.jobs.length > 0 ? (
                          <table className="w-full text-sm">
                            <thead>
                              <tr>
                                <th className="px-3 py-1 text-left">Episode</th>
                                <th className="px-3 py-1 text-left">Job ID</th>
                                <th className="px-3 py-1 text-left">Stage</th>
                                <th className="px-3 py-1 text-left">Status</th>
                                <th className="px-3 py-1 text-left">Final Exists</th>
                                <th className="px-3 py-1 text-left">Upload</th>
                                <th className="px-3 py-1 text-left">Error</th>
                              </tr>
                            </thead>
                            <tbody>
                              {film.jobs.map(job => (
                                <tr key={job.job_id} className="border-t">
                                  <td className="px-3 py-1">{job.episode_number ?? '-'}</td>
                                  <td className="px-3 py-1 font-mono text-xs">{job.job_id.slice(0, 8)}</td>
                                  <td className="px-3 py-1">{computeStage(job)}</td>
                                  <td className="px-3 py-1">
                                    <Badge status={job.status || 'pending'} className="text-xs" />
                                  </td>
                                  <td className="px-3 py-1">
                                    {job.final_video_path ? <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-emerald-600 bg-emerald-50 dark:text-emerald-400 dark:bg-emerald-950/40">Yes</span> : '-'}
                                  </td>
                                  <td className="px-3 py-1">
                                    {job.queued_for_upload ? <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-blue-600 bg-blue-50 dark:text-blue-400 dark:bg-blue-950/40">Queued</span> : '-'}
                                  </td>
                                  <td className="px-3 py-1 text-destructive text-xs max-w-[150px] truncate">
                                    {job.error_message || '-'}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        ) : (
                          <span className="text-sm text-muted-foreground">No jobs yet</span>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
