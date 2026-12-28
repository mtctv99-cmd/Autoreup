import { useState, useEffect, useCallback, Fragment } from 'react';
import { Button, Badge, SkeletonTable, EmptyState, PageHeader } from '../components/ui';
import { FilmSlate, Plus, RefreshCw, ExternalLink, Trash2, CaretDown, CaretUp } from '../lib/icons';
import { getShortFilms, createShortFilm, deleteShortFilm, toVietnamTime } from '../lib/api';
import { safeHref } from '../lib/url-safety';

interface ShortFilmJob {
  job_id: string;
  episode_number?: number;
  title?: string;
  status?: string;
  download_state?: string;
  watermark_state?: string;
  separate_audio_state?: string;
  audio_chunk_state?: string;
  stt_state?: string;
  translate_state?: string;
  tts_state?: string;
  clean_chunk_state?: string;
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

function computeStage(job: ShortFilmJob): string {
  const stages = [
    'download_state', 'watermark_state', 'separate_audio_state', 'audio_chunk_state', 'stt_state',
    'translate_state', 'tts_state', 'clean_chunk_state', 'overlay_chunk_state', 'final_concat_state', 'publish_state',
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
  const [episodesInput, setEpisodesInput] = useState('');
  const [manual, setManual] = useState(false);
  const [nameInput, setNameInput] = useState('');
  const [addError, setAddError] = useState<string | null>(null);
  const [introTrimInput, setIntroTrimInput] = useState('0');
  const [creating, setCreating] = useState(false);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());

  const fetchFilms = useCallback(() => {
    setLoading(true);
    setError(null);
    getShortFilms()
      .then(data => { setFilms(data as ShortFilmItem[]); setLoading(false); })
      .catch(err => { setError(err.message); setLoading(false); });
  }, []);

  useEffect(() => { fetchFilms(); }, [fetchFilms]);

  const sourceInput = manual ? episodesInput : urlInput;
  const handleAdd = async () => {
    if (!sourceInput.trim() || creating) return;
    setCreating(true);
    setAddError(null);
    try {
      const source = manual ? { urls: episodesInput.split(/\r?\n/) } : { url: urlInput.trim() };
      await createShortFilm({ ...source, name: manual ? nameInput.trim() : undefined, intro_trim_seconds: Number(introTrimInput) });
      if (manual) {
        setEpisodesInput('');
        setNameInput('');
      } else {
        setUrlInput('');
      }
      setIntroTrimInput('0');
      fetchFilms();
    } catch (err: any) {
      setAddError(err.message);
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
      <PageHeader
        title="Short films"
        description="Theo dõi series short film, episode jobs và tiến độ publish."
        actions={<Button variant="ghost" size="sm" onClick={fetchFilms}>
          <RefreshCw className="h-4 w-4 mr-1" /> Refresh
        </Button>}
      />

      <div className="flex gap-4 flex-wrap">
        <span className="inline-flex items-center rounded border border-border px-2 py-0.5 text-[10px] font-semibold uppercase text-slate-600 bg-slate-50 dark:text-slate-400 dark:bg-slate-950/40">Sources: {stats.sources}</span>
        <span className="inline-flex items-center rounded border border-border px-2 py-0.5 text-[10px] font-semibold uppercase text-slate-600 bg-slate-50 dark:text-slate-400 dark:bg-slate-950/40">Episodes: {stats.episodes}</span>
        <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase text-emerald-600 bg-emerald-50 dark:text-emerald-400 dark:bg-emerald-950/40">Final: {stats.final}</span>
        <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase text-blue-600 bg-blue-50 dark:text-blue-400 dark:bg-blue-950/40">Uploaded: {stats.uploaded}</span>
        <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase text-rose-600 bg-rose-50 dark:text-rose-400 dark:bg-rose-950/40">Failed: {stats.failed}</span>
      </div>

      <form className="space-y-2" onSubmit={e => { e.preventDefault(); void handleAdd(); }}>
        <fieldset disabled={creating} className="space-y-2 min-w-0">
          <select
            aria-label="Cách thêm Short Films"
            value={manual ? 'manual' : 'scan'}
            onChange={e => { setManual(e.target.value === 'manual'); setAddError(null); }}
            className="px-3 py-2 border rounded-md text-sm bg-background"
          >
            <option value="scan">Quét nguồn</option>
            <option value="manual">Nhập danh sách tập</option>
          </select>
          {manual && (
            <div className="space-y-2">
              <input
                aria-label="Tên bộ (không bắt buộc)"
                placeholder="Tên bộ (không bắt buộc)"
                value={nameInput}
                onChange={e => setNameInput(e.target.value)}
                className="w-full px-3 py-2 border rounded-md text-sm bg-background text-foreground"
              />
              <textarea
                aria-label="Link các tập"
                aria-describedby="short-film-episode-help"
                aria-invalid={!!addError}
                placeholder="https://www.bilibili.com/video/BV…?p=1"
                rows={4}
                value={episodesInput}
                onChange={e => { setEpisodesInput(e.target.value); setAddError(null); }}
                className="w-full px-3 py-2 border rounded-md text-sm bg-background text-foreground"
              />
              <p id="short-film-episode-help" className="text-sm text-muted-foreground">
                Mỗi dòng một link video Bilibili. Tập chung kênh mặc định, theo thứ tự dòng. Không quét thêm, không ghép video.
              </p>
            </div>
          )}
          <div className="flex gap-2 items-center flex-wrap">
            {!manual && <input
              aria-label="Link nguồn"
              type="url"
              placeholder="Nhập link nguồn…"
              value={urlInput}
              onChange={e => { setUrlInput(e.target.value); setAddError(null); }}
              className="flex-1 px-3 py-2 border rounded-md text-sm bg-background text-foreground"
            />}
            <label className="flex items-center gap-1.5 shrink-0 bg-muted/30 px-3 py-1.5 border rounded-md">
              <span className="text-xs text-muted-foreground whitespace-nowrap">Cắt intro (giây):</span>
              <input
                type="number"
                min="0"
                step="0.5"
                value={introTrimInput}
                onChange={e => setIntroTrimInput(e.target.value)}
                className="w-16 px-2 py-1 border rounded text-xs bg-background text-foreground"
              />
            </label>
            <Button type="submit" disabled={creating || !sourceInput.trim()}>
              <Plus className="h-4 w-4 mr-1" /> {creating ? 'Đang thêm…' : 'Thêm'}
            </Button>
          </div>
        </fieldset>
        {addError && <p role="alert" className="text-sm text-destructive">{addError}</p>}
      </form>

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
                      <Button variant="ghost" size="sm" onClick={() => toggleExpand(film.id)} aria-label={expanded.has(film.id) ? "Collapse film details" : "Expand film details"}>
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
                      <a href={safeHref(film.url)} target="_blank" rel="noopener noreferrer">
                        <ExternalLink className="h-4 w-4" />
                      </a>
                    </td>
                    <td className="px-4 py-2">
                      <Button variant="ghost" size="sm" onClick={() => handleDelete(film.id)} aria-label="Delete film">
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
                                    {job.final_video_path ? <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase text-emerald-600 bg-emerald-50 dark:text-emerald-400 dark:bg-emerald-950/40">Yes</span> : '-'}
                                  </td>
                                  <td className="px-3 py-1">
                                    {job.queued_for_upload ? <span className="inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-semibold uppercase text-blue-600 bg-blue-50 dark:text-blue-400 dark:bg-blue-950/40">Queued</span> : '-'}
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
