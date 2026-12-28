import { useCallback, useEffect, useRef, useState } from 'react';
import { Badge, Button, Card, EmptyState, PageHeader, SkeletonTable } from '../components/ui';
import { useToast } from '../components/Toast';
import { Bug, RefreshCw, Check, X, FilmSlate, ListVideo } from '../lib/icons';
import {
  fetchHunterSheetBlobUrl,
  getHunterAction,
  getHunterCovers,
  getHunterItems,
  startHunterAction,
  toVietnamTime,
  type HunterAction,
  type HunterFilterReport,
  type HunterItem,
} from '../lib/api';
import { safeHref } from '../lib/url-safety';

const STATUS_TABS: { key: string; label: string }[] = [
  { key: 'pending', label: 'Chờ duyệt' },
  { key: 'approved', label: 'Đã duyệt' },
  { key: 'rejected', label: 'Đã bỏ' },
  { key: 'expired', label: 'Hết hạn' },
  { key: 'all', label: 'Tất cả' },
];

const PAGE_SIZE = 30;

function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
  return `${m}:${String(sec).padStart(2, '0')}`;
}

function episodeList(nums?: number[]): string {
  if (!nums || nums.length === 0) return '—';
  if (nums.length <= 12) return nums.join(', ');
  return `${nums.slice(0, 12).join(', ')}… (+${nums.length - 12})`;
}

function FilterReportSummary({ report }: { report: HunterFilterReport }) {
  const total = report.total_episodes ?? 0;
  const accepted = report.accepted_episodes ?? [];
  const excluded = report.excluded_episodes ?? [];
  const review = report.review_episodes ?? [];
  return (
    <div className="rounded-lg border border-border/70 bg-surface-muted/40 p-2.5 text-[11px] leading-relaxed">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold text-content">Lọc nguồn:</span>
        <span className="text-content-muted">{total} tập</span>
        <span className="text-emerald-600 dark:text-emerald-400">nhận {accepted.length}</span>
        {excluded.length > 0 && <span className="text-rose-600 dark:text-rose-400">loại {excluded.length}</span>}
        {review.length > 0 && <span className="text-amber-600 dark:text-amber-400">cần xem {review.length}</span>}
        {report.updated_at && <span className="text-content-subtle">{toVietnamTime(report.updated_at)}</span>}
      </div>
      {excluded.length > 0 && (
        <div className="mt-1 text-content-muted">Loại tập: <span className="font-mono text-rose-600 dark:text-rose-400">{episodeList(excluded)}</span></div>
      )}
      {review.length > 0 && (
        <div className="mt-1 text-content-muted">Cần xem: <span className="font-mono text-amber-600 dark:text-amber-400">{episodeList(review)}</span></div>
      )}
    </div>
  );
}

function HunterThumbnail({ coverUrl, title }: { coverUrl?: string | null; title: string }) {
  const [failed, setFailed] = useState(false);
  useEffect(() => { setFailed(false); }, [coverUrl]);
  if (!coverUrl || failed) {
    return (
      <div className="flex aspect-video w-full shrink-0 items-center justify-center rounded-lg border border-border bg-surface-muted sm:w-44">
        <FilmSlate size={22} className="text-content-subtle" />
      </div>
    );
  }
  return (
    <img
      src={coverUrl}
      alt={title}
      loading="lazy"
      referrerPolicy="no-referrer"
      onError={() => setFailed(true)}
      className="aspect-video w-full shrink-0 rounded-lg border border-border bg-surface-muted object-cover sm:w-44"
    />
  );
}

function ContactSheetPreview({ sheetUrl }: { sheetUrl: string }) {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    fetchHunterSheetBlobUrl(sheetUrl)
      .then(url => { if (alive) setBlobUrl(url); else URL.revokeObjectURL(url); })
      .catch(err => { if (alive) setError(err?.message || 'Không tải được ảnh'); });
    return () => {
      alive = false;
      setBlobUrl(prev => { if (prev) URL.revokeObjectURL(prev); return null; });
    };
  }, [sheetUrl]);

  if (error) return <span className="text-[11px] text-rose-600">Lỗi ảnh: {error}</span>;
  if (!blobUrl) return <span className="text-[11px] text-content-muted">Đang tải contact sheet…</span>;
  return (
    <a href={blobUrl} target="_blank" rel="noreferrer" className="block">
      <img src={blobUrl} alt="Contact sheet" className="w-full max-w-xl rounded-lg border border-border" />
    </a>
  );
}

export function HunterPage() {
  const { showToast } = useToast();
  const [status, setStatus] = useState('pending');
  const [searchInput, setSearchInput] = useState('');
  const [query, setQuery] = useState('');
  const [items, setItems] = useState<HunterItem[]>([]);
  const [total, setTotal] = useState(0);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<Record<string, string>>({});
  const [covers, setCovers] = useState<Record<string, string | null>>({});
  const [expandedSheets, setExpandedSheets] = useState<Set<string>>(new Set());
  const reqSeq = useRef(0);
  const active = useRef(false);
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);

  const fetchItems = useCallback(async () => {
    const seq = ++reqSeq.current;
    setLoading(true);
    setError(null);
    try {
      const data = await getHunterItems({ status, q: query, limit: PAGE_SIZE, offset });
      if (seq !== reqSeq.current) return;
      const list = data.items || [];
      setItems(list);
      setTotal(data.total || 0);
      setCounts(data.counts || {});
      setLoading(false);
      if (list.length > 0) {
        getHunterCovers(list.map(i => i.bvid))
          .then(res => {
            if (seq !== reqSeq.current) return;
            setCovers(prev => ({ ...prev, ...(res?.covers || {}) }));
          })
          .catch(() => {});
      }
    } catch (err: any) {
      if (seq !== reqSeq.current) return;
      setError(err?.message || 'Không tải được danh sách Hunter');
      setLoading(false);
    }
  }, [status, query, offset]);

  useEffect(() => { fetchItems(); }, [fetchItems]);

  const setBusyFor = (bvid: string, action: string | null) => {
    setBusy(prev => {
      const next = { ...prev };
      if (action) next[bvid] = action; else delete next[bvid];
      return next;
    });
  };

  const handleAction = async (item: HunterItem, action: HunterAction) => {
    const { bvid } = item;
    if (busy[bvid]) return;
    if (action === 'reject' && !window.confirm(`Bỏ qua ${bvid}?`)) return;
    if ((action === 'pl' || action === 'sf') && !window.confirm(`Duyệt ${bvid} kiểu ${action === 'pl' ? 'Playlist' : 'Short Film'}?`)) return;
    setBusyFor(bvid, action);
    try {
      let receipt = await startHunterAction(bvid, action);
      showToast('info', `Hunter đã nhận lệnh cho ${bvid}`);
      while (receipt.state === 'running') {
        await new Promise(resolve => setTimeout(resolve, 1500));
        if (!active.current) return;
        receipt = await getHunterAction(receipt.id);
      }
      if (!active.current) return;
      if (receipt.state !== 'done') throw new Error(receipt.error || 'Thao tác thất bại');
      const result = receipt.result;
      const nextStatus = result?.status;
      setItems(prev => prev.map(row => row.bvid !== bvid ? row : action === 'filter' ? {
        ...row, filter_report: result ?? null, contact_sheet_url: result?.contact_sheet_url ?? row.contact_sheet_url,
      } : { ...row, status: nextStatus ?? row.status, selected_mode: action === 'reject' ? row.selected_mode : action }));
      if (nextStatus && nextStatus !== item.status) {
        setCounts(prev => ({ ...prev, [item.status]: Math.max(0, (prev[item.status] ?? 0) - 1), [nextStatus]: (prev[nextStatus] ?? 0) + 1 }));
      }
      const label = action === 'filter' ? 'Đã lọc' : action === 'reject' ? 'Đã bỏ qua' : 'Đã duyệt';
      showToast('success', `${label} ${bvid}`);
    } catch (err) {
      if (active.current) showToast('error', err instanceof Error ? err.message : `Không xác nhận được thao tác cho ${bvid}`);
    } finally {
      setBusyFor(bvid, null);
    }
  };

  const submitSearch = () => {
    setOffset(0);
    setQuery(searchInput.trim());
  };

  const handleTab = (key: string) => {
    setStatus(key);
    setOffset(0);
    setExpandedSheets(new Set());
  };

  const pageEnd = Math.min(offset + PAGE_SIZE, total);

  return (
    <div className="space-y-5">
      <PageHeader
        title="Hunter"
        description="Duyệt nguồn Hunter tìm được ngay trên web — cùng thao tác với xác nhận Telegram."
        actions={(
          <Button variant="ghost" size="sm" onClick={fetchItems} disabled={loading}>
            <RefreshCw className="h-4 w-4 mr-1" /> Refresh
          </Button>
        )}
      />

      <div className="flex flex-wrap gap-1.5">
        {STATUS_TABS.map(tab => {
          const n = tab.key === 'all'
            ? Object.values(counts).reduce((a, b) => a + b, 0)
            : counts[tab.key] ?? 0;
          return (
            <button
              key={tab.key}
              type="button"
              onClick={() => handleTab(tab.key)}
              className={`rounded-lg border px-3 py-1.5 text-xs font-medium transition-colors ${
                status === tab.key
                  ? 'border-primary/30 bg-primary/10 text-primary'
                  : 'border-border bg-surface text-content-muted hover:bg-surface-muted'
              }`}
            >
              {tab.label} <span className="ml-1 opacity-70">{n}</span>
            </button>
          );
        })}
      </div>

      <div className="flex gap-2">
        <input
          type="text"
          placeholder="Tìm theo BV id, tiêu đề…"
          value={searchInput}
          onChange={e => setSearchInput(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') submitSearch(); }}
          className="flex-1 rounded-lg border border-border bg-surface px-3 py-2 text-sm text-content"
        />
        <Button variant="secondary" size="sm" onClick={submitSearch}>Tìm</Button>
      </div>

      {loading && items.length === 0 ? (
        <SkeletonTable rows={5} />
      ) : error ? (
        <EmptyState icon={Bug} title="Lỗi tải Hunter" description={error} action={<Button size="sm" onClick={fetchItems}>Thử lại</Button>} />
      ) : items.length === 0 ? (
        <EmptyState icon={Bug} title="Không có mục nào" description="Không có bản ghi Hunter phù hợp bộ lọc hiện tại." />
      ) : (
        <div className="space-y-3">
          {items.map(item => {
            const action = busy[item.bvid];
            const disabled = Boolean(action);
            const youtubeTitle = item.title_vi || item.title || item.bvid;
            const sheetExpanded = expandedSheets.has(item.bvid);
            const toggleSheet = () => setExpandedSheets(prev => {
              const next = new Set(prev);
              if (next.has(item.bvid)) next.delete(item.bvid); else next.add(item.bvid);
              return next;
            });
            return (
              <Card key={item.bvid} className="p-4">
                <div className="flex flex-col gap-3 sm:flex-row sm:items-start">
                  <HunterThumbnail coverUrl={covers[item.bvid]} title={youtubeTitle} />
                  <div className="flex min-w-0 flex-1 flex-col gap-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h3 className="text-sm font-semibold text-content break-words">{youtubeTitle}</h3>
                        <Badge status={item.status} />
                        {item.selected_mode && (
                          <span className="rounded border border-border px-1.5 py-0.5 text-[10px] font-semibold uppercase text-content-muted">
                            mode: {item.selected_mode}
                          </span>
                        )}
                      </div>
                      {item.title_vi && item.title && (
                        <p className="mt-0.5 text-xs text-content-muted break-words">{item.title}</p>
                      )}
                      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-content-muted">
                        <a
                          className="font-mono text-primary hover:underline"
                          href={safeHref(`https://www.bilibili.com/video/${item.bvid}`)}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {item.bvid}
                        </a>
                        <span>Thời lượng: <span className="font-medium text-content">{formatDuration(item.duration)}</span></span>
                        {item.category && <span>Loại: {item.category}</span>}
                        {item.video_type && <span>Kiểu: {item.video_type}</span>}
                        {item.era && <span>Bối cảnh: {item.era}</span>}
                        {item.created_at && <span>Phát hiện: {toVietnamTime(item.created_at)}</span>}
                        {item.reviewed_at && <span>Duyệt: {toVietnamTime(item.reviewed_at)}</span>}
                      </div>
                      {item.channels.length > 0 && (
                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px]">
                          <span className="text-content-muted">Kênh đích:</span>
                          {item.channels.map(ch => (
                            <span key={ch.id} className="rounded border border-border bg-surface-muted px-1.5 py-0.5 font-medium text-content">
                              {ch.name}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>

                  {item.desc_sample && (
                    <p className="line-clamp-2 text-[11px] text-content-muted">{item.desc_sample}</p>
                  )}

                  {item.filter_report && <FilterReportSummary report={item.filter_report} />}

                  {item.contact_sheet_url && (
                    <div className="space-y-2">
                      <Button variant="ghost" size="sm" onClick={toggleSheet}>
                        {sheetExpanded ? 'Ẩn contact sheet' : 'Xem contact sheet'}
                      </Button>
                      {sheetExpanded && <ContactSheetPreview sheetUrl={item.contact_sheet_url} />}
                    </div>
                  )}

                  {item.status === 'pending' ? (
                    <div className="flex flex-wrap items-center gap-2" aria-busy={disabled}>
                      <Button
                        size="sm"
                        onClick={() => handleAction(item, 'vd')}
                        disabled={disabled}
                      >
                        <Check className="h-3.5 w-3.5 mr-1" />
                        {action === 'vd' ? 'Đang duyệt…' : 'Video lẻ'}
                      </Button>
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => handleAction(item, 'sf')}
                        disabled={disabled}
                      >
                        <FilmSlate className="h-3.5 w-3.5 mr-1" />
                        {action === 'sf' ? 'Đang duyệt…' : 'Short Film'}
                      </Button>
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => handleAction(item, 'pl')}
                        disabled={disabled}
                      >
                        <ListVideo className="h-3.5 w-3.5 mr-1" />
                        {action === 'pl' ? 'Đang duyệt…' : 'Playlist'}
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => handleAction(item, 'filter')}
                        disabled={disabled}
                      >
                        {action === 'filter' ? 'Đang lọc…' : 'Lọc playlist'}
                      </Button>
                      <Button
                        size="sm"
                        variant="danger"
                        onClick={() => handleAction(item, 'reject')}
                        disabled={disabled}
                      >
                        <X className="h-3.5 w-3.5 mr-1" />
                        {action === 'reject' ? 'Đang bỏ…' : 'Bỏ qua'}
                      </Button>
                    </div>
                  ) : status === 'pending' ? (
                    <p role="status" className="flex min-h-7 items-center text-xs font-medium text-content-muted">
                      {item.status === 'approved' ? 'Đã duyệt' : 'Đã bỏ qua'}
                    </p>
                  ) : null}
                  </div>
                </div>
              </Card>
            );
          })}
        </div>
      )}

      {total > PAGE_SIZE && (
        <div className="flex items-center justify-between text-xs text-content-muted">
          <span>{offset + 1}–{pageEnd} / {total}</span>
          <div className="flex gap-2">
            <Button size="sm" variant="secondary" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
              Trước
            </Button>
            <Button size="sm" variant="secondary" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)}>
              Sau
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
