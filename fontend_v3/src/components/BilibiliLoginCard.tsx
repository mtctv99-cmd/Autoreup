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
  Trash2,
  X,
  XCircle,
} from '../lib/icons';
import { apiRequest } from '../lib/api';
import { cn } from '../lib/utils';

type BilibiliProfile = {
  id?: number;
  profile_name: string;
  logged_in: boolean;
  username?: string;
  dedeuserid?: string;
  updated_at?: string;
  expires_at?: string;
  is_valid?: boolean;
  has_sessdata?: boolean;
  has_bili_jct?: boolean;
  has_refresh_token?: boolean;
  status?: string;
  tier?: string;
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
  const [_qrcodeKey, setQrcodeKey] = useState<string>('');
  const [qrStatus, setQrStatus] = useState(-1);
  const [qrLoading, setQrLoading] = useState(false);
  const [countdown, setCountdown] = useState(0);
  const [successMsg, setSuccessMsg] = useState('');

  const [showImport, setShowImport] = useState(false);
  const [importForm, setImportForm] = useState({
    raw_cookie: '',
    sessdata: '',
    bili_jct: '',
    dedeuserid: '',
    refresh_token: '',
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
      const data = await apiRequest('/api/bilibili/status') as {
        profiles?: BilibiliProfile[];
        profile_name?: string;
        logged_in?: boolean;
      };

      if (data.profiles) {
        setProfiles(data.profiles);
      } else if (data.profile_name !== undefined) {
        setProfiles([data as unknown as BilibiliProfile]);
      }
    } catch (err) {
      console.warn("Failed to refresh Bilibili status:", err);
      setProfiles([]);
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  const pollQR = useCallback(
    async (key: string) => {
      try {
        const data = await apiRequest(
          `/api/bilibili/qr-poll?qr_key=${encodeURIComponent(key)}`
        ) as QrPollResult;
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
      } catch (e) {
        console.warn("QR poll failed, stopping:", e);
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
      const data = await apiRequest('/api/bilibili/qr-generate', {
        method: 'POST',
      }) as QrGenerateResult;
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

  const forceRefresh = async (p: BilibiliProfile) => {
    try {
      const res = await apiRequest(`/api/bilibili/refresh`, {
        method: 'POST',
        body: JSON.stringify({ account_id: p.id, profile_name: p.profile_name, force: true }),
      }) as { message?: string; success?: boolean };
      if (res?.message) {
        alert(res.message);
      }
      void refreshStatus();
    } catch (err) {
      console.error('Failed to refresh Bilibili cookies:', err);
    }
    void refreshStatus();
  };

  const deleteAccount = async (id?: number) => {
    if (!id) return;
    if (!window.confirm('Bạn có chắc muốn xoá tài khoản Bilibili này?')) return;
    try {
      await apiRequest(`/api/bilibili/account/${id}`, { method: 'DELETE' });
      void refreshStatus();
      window.dispatchEvent(new CustomEvent('browser-identities:refresh'));
    } catch (err) {
      console.error('Failed to delete account:', err);
    }
  };

  const submitImport = async () => {
    const payload: Record<string, string> = {
      profile_name: importForm.profile_name,
    };
    if (importForm.raw_cookie.trim()) {
      payload.cookie = importForm.raw_cookie.trim();
    }
    if (importForm.sessdata.trim()) payload.sessdata = importForm.sessdata.trim();
    if (importForm.bili_jct.trim()) payload.bili_jct = importForm.bili_jct.trim();
    if (importForm.dedeuserid.trim()) payload.dedeuserid = importForm.dedeuserid.trim();
    if (importForm.refresh_token.trim()) payload.refresh_token = importForm.refresh_token.trim();

    try {
      await apiRequest('/api/bilibili/import-cookies', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      setShowImport(false);
      setImportForm({ raw_cookie: '', sessdata: '', bili_jct: '', dedeuserid: '', refresh_token: '', profile_name: 'default' });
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
        return <Timer size={compact ? 12 : 14} />;
      case QR_STATUS.SCANNED:
        return <Smartphone size={compact ? 12 : 14} />;
      case QR_STATUS.EXPIRED:
        return <XCircle size={compact ? 12 : 14} />;
      case QR_STATUS.SUCCESS:
        return <CheckCircle2 size={compact ? 12 : 14} />;
      default:
        return null;
    }
  };

  const statusColor = (s: number) => {
    switch (s) {
      case QR_STATUS.NOT_SCANNED:
        return 'border-amber-200 bg-amber-50 text-amber-700';
      case QR_STATUS.SCANNED:
        return 'border-blue-200 bg-blue-50 text-blue-700';
      case QR_STATUS.EXPIRED:
        return 'border-rose-200 bg-rose-50 text-rose-700';
      case QR_STATUS.SUCCESS:
        return 'border-emerald-200 bg-emerald-50 text-emerald-700';
      default:
        return 'border-slate-200 bg-slate-50 text-slate-600';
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
              'shrink-0 rounded-lg bg-pink-50 text-pink-600',
              compact ? 'p-1.5' : 'p-2'
            )}
          >
            <QrCode size={compact ? 16 : 18} />
          </div>
          <div className="min-w-0">
            <h2 className={cn('font-semibold text-slate-800', compact ? 'text-[13px]' : 'text-sm')}>
              Bilibili Login
            </h2>
            <p
              className={cn(
                'text-slate-500',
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
              'rounded-lg border border-slate-200 font-medium text-slate-600 transition-colors hover:bg-slate-50',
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
              'rounded-lg border border-slate-200 font-medium text-slate-600 transition-colors hover:bg-slate-50',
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
              key={p.id ?? p.profile_name}
              className={cn(
                'flex flex-col justify-between gap-2.5 rounded-xl border border-slate-200 bg-white shadow-sm',
                compact ? 'p-2.5' : 'p-3.5'
              )}
            >
              <div className="flex min-w-0 items-start justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2 sm:gap-2.5">
                  {p.logged_in && p.is_valid ? (
                    <CheckCircle2 size={compact ? 16 : 18} className="shrink-0 text-emerald-500" />
                  ) : (
                    <ShieldAlert size={compact ? 16 : 18} className="shrink-0 text-rose-400" />
                  )}
                  <div className="min-w-0">
                    <p
                      className={cn(
                        'truncate font-semibold text-slate-800',
                        compact ? 'text-xs' : 'text-sm'
                      )}
                    >
                      {p.profile_name}
                    </p>
                    <p className="truncate text-[11px] text-slate-500">
                      {p.username || (p.dedeuserid ? `UID ${p.dedeuserid}` : 'Chưa đăng nhập')}
                    </p>
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-1.5">
                  <span
                    className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${
                      p.logged_in && p.is_valid
                        ? 'border-emerald-200 bg-emerald-50 text-emerald-600'
                        : 'border-rose-200 bg-rose-50 text-rose-600'
                    }`}
                  >
                    {p.logged_in && p.is_valid ? 'Active' : 'Expired'}
                  </span>
                  {p.tier && (
                    <span
                      className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${
                        p.tier.toLowerCase() === 'vip'
                          ? 'border-amber-200 bg-amber-50 text-amber-600'
                          : 'border-slate-200 bg-slate-50 text-slate-600'
                      }`}
                    >
                      {p.tier.toUpperCase()}
                    </span>
                  )}
                </div>
              </div>

              {/* Status and Action bar */}
              <div className="flex items-center justify-between border-t border-slate-100 pt-2 text-[11px]">
                <div>
                  {p.has_refresh_token ? (
                    <span className="inline-flex items-center gap-1 rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 border border-emerald-200" title="Hệ thống tự động gia hạn phiên không lo hết hạn">
                      🔄 Tự gia hạn vĩnh viễn
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 border border-amber-200" title="Không có refresh_token. Quét QR để tài khoản tự duy trì không hết hạn">
                      ⚠️ Cookie thủ công
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => void forceRefresh(p)}
                    title="Kiểm tra & Làm mới cookie ngay"
                    className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-slate-600 transition-colors hover:bg-pink-50 hover:text-pink-600"
                  >
                    <RefreshCw size={12} />
                    <span>Làm mới</span>
                  </button>
                  {p.id && (
                    <button
                      type="button"
                      onClick={() => void deleteAccount(p.id)}
                      title="Xoá tài khoản này"
                      className="rounded-md p-1 text-slate-400 transition-colors hover:bg-rose-50 hover:text-rose-600"
                    >
                      <Trash2 size={13} />
                    </button>
                  )}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {profiles.length === 0 && !loading && (
        <div
          className={cn(
            'rounded-xl border border-dashed border-slate-300 bg-slate-50 text-center text-slate-500',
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
          <span className="text-sm font-medium text-emerald-600">{successMsg}</span>
        )}
      </div>

      {/* ── QR Code display ── */}
      {qrUrl && (
        <div
          className={cn(
            'flex flex-col items-center rounded-xl border border-slate-200 bg-white md:flex-row md:items-start',
            compact ? 'gap-3 p-3' : 'gap-5 p-5',
            !embedded && (compact ? 'mt-3' : 'mt-4')
          )}
        >
          <div className="shrink-0 rounded-xl border border-slate-200 bg-white p-2">
            <img
              src={`https://api.qrserver.com/v1/create-qr-code/?size=200x200&data=${encodeURIComponent(qrUrl)}`}
              alt="Bilibili QR Code"
              className={qrImgClass}
            />
          </div>
          <div className="min-w-0">
            <p className={cn('font-semibold text-slate-800', compact ? 'text-xs' : 'text-sm')}>
              Quét mã QR bằng app Bilibili
            </p>
            <ol
              className={cn(
                'list-inside list-decimal text-slate-600',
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
                <span className="font-mono text-xs text-slate-400">{countdown}s</span>
              )}
            </div>
          </div>
        </div>
      )}

      {/* ── Import cookies form ── */}
      {showImport && (
        <div
          className={cn(
            'rounded-xl border border-slate-200 bg-slate-50',
            compact ? 'p-3' : 'p-4',
            !embedded && (compact ? 'mt-3' : 'mt-4')
          )}
        >
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-700">Import Cookies thủ công</h3>
            <button
              type="button"
              onClick={() => setShowImport(false)}
              className="rounded-md p-1 text-slate-400 hover:text-slate-600"
            >
              <X size={16} />
            </button>
          </div>

          <div className="mb-3">
            <label className="mb-1 block text-[12px] font-medium text-slate-600">
              Paste toàn bộ chuỗi Cookie (Netscape / Header / JSON)
            </label>
            <textarea
              value={importForm.raw_cookie}
              onChange={(e) =>
                setImportForm((f) => ({ ...f, raw_cookie: e.target.value }))
              }
              rows={2}
              placeholder="SESSDATA=...; bili_jct=...; DedeUserID=... (hoặc dán nguyên header/Netscape)"
              className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 font-mono text-xs shadow-sm"
            />
          </div>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <label className="mb-1 block text-[12px] font-medium text-slate-600">
                SESSDATA {!importForm.raw_cookie && <span className="text-rose-500">*</span>}
              </label>
              <input
                value={importForm.sessdata}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, sessdata: e.target.value }))
                }
                placeholder="Paste SESSDATA cookie…"
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 font-mono text-xs shadow-sm"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-slate-600">
                bili_jct
              </label>
              <input
                value={importForm.bili_jct}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, bili_jct: e.target.value }))
                }
                placeholder="CSRF token…"
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 font-mono text-xs shadow-sm"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-slate-600">
                refresh_token <span className="text-slate-400 font-normal">(để tự gia hạn)</span>
              </label>
              <input
                value={importForm.refresh_token}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, refresh_token: e.target.value }))
                }
                placeholder="refresh_token nếu có…"
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 font-mono text-xs shadow-sm"
              />
            </div>
            <div>
              <label className="mb-1 block text-[12px] font-medium text-slate-600">
                Tên profile
              </label>
              <input
                value={importForm.profile_name}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, profile_name: e.target.value }))
                }
                placeholder="default"
                className="w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs shadow-sm"
              />
            </div>
          </div>
          <div className="mt-3 flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowImport(false)}
              className="rounded-lg border border-slate-200 px-4 py-2 text-xs font-medium text-slate-600 hover:bg-slate-100"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={!importForm.raw_cookie.trim() && !importForm.sessdata.trim()}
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
