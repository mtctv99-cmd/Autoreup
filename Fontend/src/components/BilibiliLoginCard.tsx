import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  CheckCircle2,
  ClipboardPaste,
  LoaderCircle,
  QrCode,
  RefreshCw,
  ShieldAlert,
  Smartphone,
  Timer,
  X,
  XCircle,
} from './icons';
import { apiRequest } from '../lib/api';
import { cn } from '../lib/utils';

type BilibiliProfile = {
  profile_name: string;
  logged_in: boolean;
  username?: string;
  dedeuserid?: string;
  updated_at?: string;
  expires_at?: string;
  is_valid?: boolean;
  has_sessdata?: boolean;
  has_bili_jct?: boolean;
};

type QrGenerateResult = {
  qr_url: string;
  qrcode_key: string;
  profile_name: string;
};

type QrPollResult = {
  status: number;
  message: string;
  logged_in?: boolean;
  username?: string;
  profile_name?: string;
};

const QR_STATUS = {
  NOT_SCANNED: 86101,
  SCANNED: 86090,
  EXPIRED: 86038,
  SUCCESS: 0,
} as const;

export type BilibiliLoginCardProps = {
  /** Không bọc lớp `card`; dùng bên trong card cha */
  embedded?: boolean;
  /** Bố cục gọn (ít khoảng cách, một cột) */
  compact?: boolean;
};

export const BilibiliLoginCard: React.FC<BilibiliLoginCardProps> = ({
  embedded = false,
  compact = false,
}) => {
  const [profiles, setProfiles] = useState<BilibiliProfile[]>([]);
  const [loading, setLoading] = useState(false);

  const [qrUrl, setQrUrl] = useState('');
  const [, setQrcodeKey] = useState<string>('');
  const [qrStatus, setQrStatus] = useState(-1);
  const [qrLoading, setQrLoading] = useState(false);
  const [countdown, setCountdown] = useState(0);
  const [successMsg, setSuccessMsg] = useState('');

  const [showImport, setShowImport] = useState(false);
  const [importForm, setImportForm] = useState({
    sessdata: '',
    bili_jct: '',
    dedeuserid: '',
    profile_name: 'default',
  });

  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const countdownRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
    if (countdownRef.current) {
      clearInterval(countdownRef.current);
      countdownRef.current = null;
    }
  }, []);

  useEffect(() => () => stopPolling(), [stopPolling]);

  const refreshStatus = useCallback(async () => {
    setLoading(true);
    try {
      const data = await apiRequest<{
        profiles?: BilibiliProfile[];
        profile_name?: string;
        logged_in?: boolean;
      }>('/api/bilibili/status');

      if (data.profiles) {
        setProfiles(data.profiles);
      } else if (data.profile_name !== undefined) {
        setProfiles([data as unknown as BilibiliProfile]);
      }
    } catch {
      setProfiles([]);
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void refreshStatus();
  }, [refreshStatus]);

  const pollQR = useCallback(
    async (key: string) => {
      try {
        const data = await apiRequest<QrPollResult>(
          `/api/bilibili/qr-poll?qrcode_key=${encodeURIComponent(key)}`
        );
        setQrStatus(data.status);

        if (data.status === QR_STATUS.EXPIRED) {
          stopPolling();
        } else if (data.status === QR_STATUS.SUCCESS) {
          stopPolling();
          setSuccessMsg(`Đã đăng nhập${data.username ? ` — ${data.username}` : ''}`);
          setTimeout(() => {
            setQrUrl('');
            setSuccessMsg('');
            void refreshStatus();
            window.dispatchEvent(new CustomEvent('browser-identities:refresh'));
          }, 2500);
        }
      } catch {
        stopPolling();
      }
    },
    [refreshStatus, stopPolling]
  );

  const generateQR = async () => {
    setQrLoading(true);
    setSuccessMsg('');
    setQrUrl('');
    stopPolling();

    try {
      const data = await apiRequest<QrGenerateResult>('/api/bilibili/qr-generate', {
        method: 'POST',
      });
      setQrUrl(data.qr_url);
      setQrcodeKey(data.qrcode_key);
      setQrStatus(QR_STATUS.NOT_SCANNED);
      setCountdown(180);

      pollRef.current = setInterval(() => void pollQR(data.qrcode_key), 2000);
      countdownRef.current = setInterval(() => {
        setCountdown((c) => {
          if (c <= 1) {
            stopPolling();
            return 0;
          }
          return c - 1;
        });
      }, 1000);
    } catch (err) {
      setQrStatus(-1);
      setSuccessMsg('');
      console.error('Failed to generate QR:', err);
    }
    setQrLoading(false);
  };

  const forceRefresh = async (profileName: string) => {
    try {
      await apiRequest(`/api/bilibili/refresh?profile_name=${encodeURIComponent(profileName)}`, {
        method: 'POST',
      });
      void refreshStatus();
    } catch (err) {
      console.error('Failed to refresh Bilibili cookies:', err);
    }
    void refreshStatus();
  };

  const submitImport = async () => {
    if (!importForm.sessdata.trim()) return;
    try {
      await apiRequest('/api/bilibili/import-cookies', {
        method: 'POST',
        body: importForm,
      });
      setShowImport(false);
      setImportForm({ sessdata: '', bili_jct: '', dedeuserid: '', profile_name: 'default' });
      void refreshStatus();
      window.dispatchEvent(new CustomEvent('browser-identities:refresh'));
    } catch (err) {
      console.error('Failed to import Bilibili cookies:', err);
    }
  };

  const statusLabel = (s: number) => {
    switch (s) {
      case QR_STATUS.NOT_SCANNED:
        return 'Chờ quét mã…';
      case QR_STATUS.SCANNED:
        return 'Đã quét — xác nhận trên điện thoại';
      case QR_STATUS.EXPIRED:
        return 'QR đã hết hạn';
      case QR_STATUS.SUCCESS:
        return 'Đăng nhập thành công!';
      default:
        return '';
    }
  };

  const statusIcon = (s: number) => {
    switch (s) {
      case QR_STATUS.NOT_SCANNED:
        return <Timer size={14} />;
      case QR_STATUS.SCANNED:
        return <Smartphone size={14} />;
      case QR_STATUS.EXPIRED:
        return <XCircle size={14} />;
      case QR_STATUS.SUCCESS:
        return <CheckCircle2 size={14} />;
      default:
        return null;
    }
  };

  const statusColor = (s: number) => {
    switch (s) {
      case QR_STATUS.NOT_SCANNED:
        return 'border-amber-500/30 bg-amber-500/10 text-amber-600 dark:text-amber-300';
      case QR_STATUS.SCANNED:
        return 'border-sky-500/30 bg-sky-500/10 text-sky-600 dark:text-sky-300';
      case QR_STATUS.EXPIRED:
        return 'border-rose-500/30 bg-rose-500/10 text-rose-600 dark:text-rose-300';
      case QR_STATUS.SUCCESS:
        return 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-300';
      default:
        return 'border-border bg-surface-muted text-content-muted';
    }
  };

  const gapAfterHeader = compact ? 'mt-3' : 'mt-4';
  const qrImgClass = compact ? 'h-32 w-32' : 'h-48 w-48';

  return (
    <div
      className={cn(!embedded && 'card', embedded && (compact ? 'space-y-3' : 'space-y-4'))}
    >
      <div
        className={cn(
          'flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between',
          compact && 'gap-2'
        )}
      >
        <div className="flex min-w-0 items-start gap-2.5 sm:gap-3">
          <div
            className={cn(
              'shrink-0 rounded-lg bg-pink-500/10 text-pink-600 dark:text-pink-300',
              compact ? 'p-1.5' : 'p-2'
            )}
          >
            <QrCode size={compact ? 16 : 18} />
          </div>
          <div className="min-w-0">
            <h2 className={cn('font-semibold text-content', compact ? 'text-[13px]' : 'text-sm')}>
              Bilibili Login
            </h2>
            <p
              className={cn(
                'text-content-subtle',
                compact ? 'line-clamp-2 text-[11px] leading-snug' : 'text-xs'
              )}
            >
              {compact
                ? 'QR hoặc import cookies — session dùng chung cho workers.'
                : 'Quét QR hoặc import cookies để đăng nhập Bilibili cho tất cả workers.'}
            </p>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2 self-stretch sm:self-auto">
          <button
            type="button"
            onClick={() => void refreshStatus()}
            className={cn(
              'rounded-lg border border-border font-medium text-content-muted transition-colors hover:bg-surface-muted',
              compact ? 'px-2 py-1 text-[11px]' : 'px-3 py-1.5 text-xs'
            )}
          >
            <RefreshCw
              size={compact ? 12 : 14}
              className={`inline-block mr-1 ${loading ? 'animate-spin' : ''}`}
            />
            Refresh
          </button>
          <button
            type="button"
            onClick={() => setShowImport(!showImport)}
            className={cn(
              'rounded-lg border border-border font-medium text-content-muted transition-colors hover:bg-surface-muted',
              compact ? 'px-2 py-1 text-[11px]' : 'px-3 py-1.5 text-xs'
            )}
          >
            <ClipboardPaste size={compact ? 12 : 14} className="inline-block mr-1" />
            Import
          </button>
        </div>
      </div>

      {/* ── Profile status cards ── */}
      {profiles.length > 0 && (
        <div
          className={cn(
            'grid grid-cols-1 gap-3',
            !compact && 'md:grid-cols-2 xl:grid-cols-3',
            !embedded && gapAfterHeader
          )}
        >
          {profiles.map((p) => (
            <div
              key={p.profile_name}
              className={cn(
                'flex items-center justify-between rounded-xl border border-border bg-surface',
                compact ? 'px-3 py-2' : 'px-4 py-3'
              )}
            >
              <div className="flex min-w-0 items-center gap-2 sm:gap-3">
                {p.logged_in && p.is_valid ? (
                  <CheckCircle2 size={compact ? 16 : 18} className="shrink-0 text-emerald-500" />
                ) : (
                  <ShieldAlert size={compact ? 16 : 18} className="shrink-0 text-rose-400" />
                )}
                <div className="min-w-0">
                  <p
                    className={cn(
                      'truncate font-semibold text-content',
                      compact ? 'text-xs' : 'text-sm'
                    )}
                  >
                    {p.profile_name}
                  </p>
                  <p className="truncate text-[11px] text-content-subtle">
                    {p.logged_in
                      ? p.username || `UID ${p.dedeuserid || '?'}`
                      : 'Chưa đăng nhập'}
                  </p>
                </div>
              </div>
              <div className="flex items-center gap-2">
                <span
                  className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${
                    p.logged_in && p.is_valid
                      ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-300'
                      : 'border-rose-500/30 bg-rose-500/10 text-rose-600 dark:text-rose-300'
                  }`}
                >
                  {p.logged_in && p.is_valid ? 'Active' : 'Expired'}
                </span>
                <button
                  type="button"
                  onClick={() => void forceRefresh(p.profile_name)}
                  title="Force refresh cookies"
                  className="rounded-md p-1.5 text-content-subtle transition-colors hover:bg-surface-muted hover:text-pink-500"
                >
                  <RefreshCw size={12} />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {profiles.length === 0 && !loading && (
        <div
          className={cn(
            'rounded-xl border border-dashed border-border-strong bg-surface-muted text-center text-content-subtle',
            compact ? 'px-3 py-3 text-xs' : 'px-4 py-5 text-sm',
            !embedded && gapAfterHeader
          )}
        >
          Chưa có profile Bilibili. Quét QR bên dưới để đăng nhập.
        </div>
      )}

      {/* ── QR Login button ── */}
      <div
        className={cn(
          'flex flex-col gap-2 sm:flex-row sm:items-center',
          !embedded && (compact ? 'mt-2' : 'mt-4')
        )}
      >
        <button
          type="button"
          disabled={qrLoading}
          onClick={() => void generateQR()}
          className={cn(
            'inline-flex items-center justify-center gap-2 rounded-lg bg-pink-600 font-medium text-white shadow-sm transition-all hover:bg-pink-500 disabled:opacity-60',
            compact ? 'w-full px-4 py-2 text-sm sm:w-auto' : 'px-5 py-2.5 text-sm'
          )}
        >
          {qrLoading ? (
            <LoaderCircle size={16} className="animate-spin" />
          ) : (
            <QrCode size={16} />
          )}
          Đăng nhập bằng QR Code
        </button>
        {successMsg && (
          <span className="text-sm font-medium text-emerald-600 dark:text-emerald-300">{successMsg}</span>
        )}
      </div>

      {/* ── QR Code display ── */}
      {qrUrl && (
        <div
          className={cn(
            'flex flex-col items-center rounded-xl border border-border bg-surface md:flex-row md:items-start',
            compact ? 'gap-3 p-3' : 'gap-5 p-5',
            !embedded && (compact ? 'mt-3' : 'mt-4')
          )}
        >
          <div className="shrink-0 rounded-xl border border-border bg-surface p-2">
            <img
              src={`https://api.qrserver.com/v1/create-qr-code/?size=200x200&data=${encodeURIComponent(qrUrl)}`}
              alt="Bilibili QR Code"
              className={qrImgClass}
            />
          </div>
          <div className="min-w-0">
            <p className={cn('font-semibold text-content', compact ? 'text-xs' : 'text-sm')}>
              Quét mã QR bằng app Bilibili
            </p>
            <ol
              className={cn(
                'list-inside list-decimal text-content-muted',
                compact ? 'mt-1 space-y-0.5 text-[11px]' : 'mt-2 space-y-1 text-sm'
              )}
            >
              <li>
                Mở app <strong className="text-pink-600">Bilibili</strong> trên điện thoại
              </li>
              <li>Nhấn biểu tượng quét mã (góc trên bên phải)</li>
              <li>Quét mã QR này và xác nhận đăng nhập</li>
            </ol>

            <div className={cn('flex items-center gap-2', compact ? 'mt-2' : 'mt-3')}>
              <span
                className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-semibold ${statusColor(qrStatus)}`}
              >
                {statusIcon(qrStatus)}
                {statusLabel(qrStatus)}
              </span>
              {countdown > 0 && (
                <span className="font-mono text-xs text-content-subtle">{countdown}s</span>
              )}
            </div>
          </div>
        </div>
      )}

      {/* ── Import cookies form ── */}
      {showImport && (
        <div
          className={cn(
            'rounded-xl border border-border bg-surface-muted',
            compact ? 'p-3' : 'p-4',
            !embedded && (compact ? 'mt-3' : 'mt-4')
          )}
        >
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-content">Import Cookies thủ công</h3>
            <button
              type="button"
              onClick={() => setShowImport(false)}
              className="rounded-md p-1 text-content-subtle hover:text-content-muted"
            >
              <X size={16} />
            </button>
          </div>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <label className="mb-1 block text-[12px] font-medium text-content-muted">
                SESSDATA <span className="text-rose-500">*</span>
              </label>
              <input
                value={importForm.sessdata}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, sessdata: e.target.value }))
                }
                placeholder="Paste SESSDATA cookie…"
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 font-mono text-xs shadow-sm"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-content-muted">
                bili_jct
              </label>
              <input
                value={importForm.bili_jct}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, bili_jct: e.target.value }))
                }
                placeholder="CSRF token…"
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 font-mono text-xs shadow-sm"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-content-muted">
                DedeUserID
              </label>
              <input
                value={importForm.dedeuserid}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, dedeuserid: e.target.value }))
                }
                placeholder="User ID…"
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 font-mono text-xs shadow-sm"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-content-muted">
                Profile name
              </label>
              <input
                value={importForm.profile_name}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, profile_name: e.target.value }))
                }
                placeholder="default"
                className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-xs shadow-sm"
              />
            </div>
          </div>
          <div className="mt-3 flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowImport(false)}
              className="rounded-lg border border-border px-4 py-2 text-xs font-medium text-content-muted hover:bg-surface-muted"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={!importForm.sessdata.trim()}
              onClick={() => void submitImport()}
              className="rounded-lg bg-pink-600 px-5 py-2 text-xs font-medium text-white hover:bg-pink-500 disabled:opacity-50"
            >
              Import
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
