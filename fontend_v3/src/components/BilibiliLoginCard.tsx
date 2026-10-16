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
  ExternalLink,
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
  const [errMsg, setErrMsg] = useState('');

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
      const res = (await apiRequest('/api/bilibili/status')) as any;
      const data = res?.data ?? res;

      if (data?.profiles && Array.isArray(data.profiles)) {
        setProfiles(data.profiles);
      } else if (data?.profile_name !== undefined) {
        setProfiles([data as unknown as BilibiliProfile]);
      } else {
        setProfiles([]);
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
        const res = (await apiRequest(
          `/api/bilibili/qr-poll?qr_key=${encodeURIComponent(key)}`
        )) as any;
        const data = (res?.data ?? res) as QrPollResult;
        setQrStatus(data.status);

        if (data.status === QR_STATUS.EXPIRED) {
          stopPolling();
          setErrMsg('Mã QR đã hết hạn. Vui lòng bấm tạo mã mới.');
        } else if (data.status === QR_STATUS.SUCCESS) {
          stopPolling();
          setSuccessMsg(`Đã đăng nhập thành công${data.username ? ` — ${data.username}` : ''}!`);
          setErrMsg('');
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
    setErrMsg('');
    setQrUrl('');
    stopPolling();

    try {
      const res = (await apiRequest('/api/bilibili/qr-generate', {
        method: 'POST',
      })) as any;
      const data = (res?.data ?? res) as QrGenerateResult;

      if (data?.qr_url && data?.qrcode_key) {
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
      } else {
        setErrMsg('Không nhận được QR URL từ Bilibili. Vui lòng thử lại.');
      }
    } catch (err: any) {
      setQrStatus(-1);
      setErrMsg(`Lỗi tạo mã QR: ${err?.message || err}`);
      console.error('Failed to generate QR:', err);
    }
    setQrLoading(false);
  };

  const forceRefresh = async (p: BilibiliProfile) => {
    try {
      const res = (await apiRequest(`/api/bilibili/refresh`, {
        method: 'POST',
        body: JSON.stringify({ account_id: p.id, profile_name: p.profile_name, force: true }),
      })) as any;
      const msg = res?.data?.message || res?.message;
      if (msg) {
        alert(msg);
      }
      void refreshStatus();
    } catch (err) {
      console.error('Failed to refresh Bilibili cookies:', err);
    }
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
      setSuccessMsg('Đã nạp cookie Bilibili thành công!');
      void refreshStatus();
      window.dispatchEvent(new CustomEvent('browser-identities:refresh'));
    } catch (err: any) {
      alert(`Lỗi nạp cookie: ${err?.message || err}`);
      console.error('Failed to import Bilibili cookies:', err);
    }
  };

  const statusLabel = (s: number) => {
    switch (s) {
      case QR_STATUS.NOT_SCANNED:
        return 'Chờ quét mã…';
      case QR_STATUS.SCANNED:
        return 'Đã quét — vui lòng xác nhận trên điện thoại';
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
        return 'border-amber-500/30 bg-amber-500/10 text-amber-500';
      case QR_STATUS.SCANNED:
        return 'border-blue-500/30 bg-blue-500/10 text-blue-500';
      case QR_STATUS.EXPIRED:
        return 'border-rose-500/30 bg-rose-500/10 text-rose-500';
      case QR_STATUS.SUCCESS:
        return 'border-emerald-500/30 bg-emerald-500/10 text-emerald-500';
      default:
        return 'border-border bg-surface-muted text-content-muted';
    }
  };

  const gapAfterHeader = compact ? 'mt-3' : 'mt-4';
  const qrImgClass = compact ? 'h-36 w-36' : 'h-52 w-52';

  return (
    <div
      className={cn(
        !embedded && 'rounded-2xl border border-border bg-surface p-4 sm:p-5 shadow-xs',
        embedded && (compact ? 'space-y-3' : 'space-y-4')
      )}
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
              'shrink-0 rounded-xl bg-pink-500/10 text-pink-500',
              compact ? 'p-1.5' : 'p-2'
            )}
          >
            <QrCode size={compact ? 18 : 20} />
          </div>
          <div className="min-w-0">
            <h2 className={cn('font-semibold text-content', compact ? 'text-xs' : 'text-sm')}>
              Tài khoản Bilibili (Crawl / Download VIP)
            </h2>
            <p
              className={cn(
                'text-content-muted',
                compact ? 'line-clamp-2 text-[11px] leading-snug' : 'text-xs'
              )}
            >
              Quét mã QR bằng App Bilibili (tự duy trì phiên vĩnh viễn) hoặc dán Cookie thủ công.
            </p>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2 self-stretch sm:self-auto">
          <button
            type="button"
            onClick={() => void refreshStatus()}
            className={cn(
              'rounded-xl border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content transition-colors hover:bg-surface-muted cursor-pointer',
              compact ? 'px-2 py-1 text-[11px]' : 'px-3 py-1.5 text-xs'
            )}
          >
            <RefreshCw
              size={compact ? 12 : 14}
              className={`inline-block mr-1 ${loading ? 'animate-spin' : ''}`}
            />
            Làm mới
          </button>
          <button
            type="button"
            onClick={() => setShowImport(!showImport)}
            className={cn(
              'rounded-xl border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content transition-colors hover:bg-surface-muted cursor-pointer',
              compact ? 'px-2 py-1 text-[11px]' : 'px-3 py-1.5 text-xs'
            )}
          >
            <ClipboardPaste size={compact ? 12 : 14} className="inline-block mr-1" />
            Import Cookie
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
                'flex flex-col justify-between gap-2.5 rounded-xl border border-border bg-surface-muted/40 p-3.5',
                compact && 'p-2.5'
              )}
            >
              <div className="flex min-w-0 items-start justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2 sm:gap-2.5">
                  {p.logged_in && p.is_valid ? (
                    <CheckCircle2 size={compact ? 16 : 18} className="shrink-0 text-emerald-500" />
                  ) : (
                    <ShieldAlert size={compact ? 16 : 18} className="shrink-0 text-rose-500" />
                  )}
                  <div className="min-w-0">
                    <p className={cn('truncate font-semibold text-content', compact ? 'text-xs' : 'text-sm')}>
                      {p.profile_name}
                    </p>
                    <p className="truncate text-[11px] text-content-muted">
                      {p.username || (p.dedeuserid ? `UID ${p.dedeuserid}` : 'Chưa đăng nhập')}
                    </p>
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-1.5">
                  <span
                    className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${
                      p.logged_in && p.is_valid
                        ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-500'
                        : 'border-rose-500/30 bg-rose-500/10 text-rose-500'
                    }`}
                  >
                    {p.logged_in && p.is_valid ? 'Active' : 'Expired'}
                  </span>
                  {p.tier && (
                    <span
                      className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${
                        p.tier.toLowerCase() === 'vip'
                          ? 'border-amber-500/30 bg-amber-500/10 text-amber-500'
                          : 'border-border bg-surface text-content-muted'
                      }`}
                    >
                      {p.tier.toUpperCase()}
                    </span>
                  )}
                </div>
              </div>

              {/* Status and Action bar */}
              <div className="flex items-center justify-between border-t border-border/60 pt-2 text-[11px]">
                <div>
                  {p.has_refresh_token ? (
                    <span className="inline-flex items-center gap-1 rounded bg-emerald-500/10 px-1.5 py-0.5 text-[10px] font-medium text-emerald-500 border border-emerald-500/30" title="Hệ thống tự động gia hạn phiên không lo hết hạn">
                      🔄 Tự gia hạn vĩnh viễn
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1 rounded bg-amber-500/10 px-1.5 py-0.5 text-[10px] font-medium text-amber-500 border border-amber-500/30" title="Không có refresh_token. Quét QR để tài khoản tự duy trì không hết hạn">
                      ⚠️ Cookie thủ công
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => void forceRefresh(p)}
                    title="Kiểm tra & Làm mới cookie ngay"
                    className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-content-muted transition-colors hover:bg-pink-500/10 hover:text-pink-500 cursor-pointer"
                  >
                    <RefreshCw size={12} />
                    <span>Làm mới</span>
                  </button>
                  {p.id && (
                    <button
                      type="button"
                      onClick={() => void deleteAccount(p.id)}
                      title="Xoá tài khoản này"
                      className="rounded-md p-1 text-content-subtle transition-colors hover:bg-rose-500/10 hover:text-rose-500 cursor-pointer"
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
            'rounded-xl border border-dashed border-border bg-surface-muted/30 text-center text-content-muted',
            compact ? 'px-3 py-3 text-xs' : 'px-4 py-5 text-sm',
            !embedded && gapAfterHeader
          )}
        >
          Chưa có profile Bilibili. Bấm nút dưới để tạo mã QR hoặc Import Cookie.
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
            'inline-flex items-center justify-center gap-2 rounded-xl bg-pink-600 font-medium text-white shadow-xs transition-all hover:bg-pink-500 disabled:opacity-60 cursor-pointer',
            compact ? 'w-full px-4 py-2 text-sm sm:w-auto' : 'px-5 py-2.5 text-sm'
          )}
        >
          {qrLoading ? (
            <LoaderCircle size={16} className="animate-spin" />
          ) : (
            <QrCode size={16} />
          )}
          Tạo mã QR Đăng nhập Bilibili
        </button>
        {successMsg && (
          <span className="text-sm font-medium text-emerald-500">{successMsg}</span>
        )}
        {errMsg && (
          <span className="text-sm font-medium text-rose-500">{errMsg}</span>
        )}
      </div>

      {/* ── QR Code display ── */}
      {qrUrl && (
        <div
          className={cn(
            'flex flex-col items-center rounded-2xl border border-border bg-surface-muted/30 p-4 sm:p-5 md:flex-row md:items-start gap-4 sm:gap-6',
            !embedded && (compact ? 'mt-3' : 'mt-4')
          )}
        >
          <div className="shrink-0 rounded-2xl border border-border bg-white p-3 shadow-sm flex flex-col items-center justify-center">
            <img
              src={`https://api.qrserver.com/v1/create-qr-code/?size=240x240&data=${encodeURIComponent(qrUrl)}`}
              alt="Bilibili QR Code"
              className={qrImgClass}
            />
            {countdown > 0 && (
              <span className="mt-2 text-[11px] font-mono font-medium text-slate-600">
                Hết hạn sau: {countdown}s
              </span>
            )}
          </div>
          <div className="min-w-0 flex-1">
            <h3 className={cn('font-semibold text-content text-base')}>
              📱 Quét mã bằng App Bilibili trên điện thoại
            </h3>
            <ol
              className={cn(
                'list-inside list-decimal text-content-muted mt-2 space-y-1.5 text-xs sm:text-sm'
              )}
            >
              <li>
                Mở ứng dụng <strong className="text-pink-500 font-semibold">哔哩哔哩 (Bilibili)</strong> trên điện thoại.
              </li>
              <li>Tại trang chủ, nhấn biểu tượng <strong>Quét mã (Scan)</strong> ở góc trên bên phải.</li>
              <li>Hướng camera quét mã QR bên cạnh và nhấn <strong>Xác nhận đăng nhập</strong>.</li>
            </ol>

            <div className="mt-4 flex flex-wrap items-center gap-2.5">
              <span
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-semibold ${statusColor(qrStatus)}`}
              >
                {statusIcon(qrStatus)}
                {statusLabel(qrStatus)}
              </span>

              <a
                href={qrUrl}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 rounded-lg border border-border bg-surface px-3 py-1 text-xs font-medium text-content hover:bg-surface-muted transition-colors"
              >
                <ExternalLink size={13} />
                Mở link đăng nhập
              </a>
            </div>
          </div>
        </div>
      )}

      {/* ── Import cookies form ── */}
      {showImport && (
        <div
          className={cn(
            'rounded-2xl border border-border bg-surface-muted/30 p-4 sm:p-5',
            !embedded && (compact ? 'mt-3' : 'mt-4')
          )}
        >
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-content">Import Cookies Bilibili thủ công</h3>
            <button
              type="button"
              onClick={() => setShowImport(false)}
              className="rounded-lg p-1 text-content-subtle hover:text-content cursor-pointer"
            >
              <X size={16} />
            </button>
          </div>

          <div className="mb-3">
            <label className="mb-1 block text-xs font-medium text-content">
              Dán toàn bộ chuỗi Cookie (Header / Netscape / JSON)
            </label>
            <textarea
              value={importForm.raw_cookie}
              onChange={(e) =>
                setImportForm((f) => ({ ...f, raw_cookie: e.target.value }))
              }
              rows={3}
              placeholder="SESSDATA=...; bili_jct=...; DedeUserID=... (hoặc dán nguyên chuỗi Cookie từ trình duyệt)"
              className="w-full rounded-xl border border-border bg-surface px-3 py-2 font-mono text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
            />
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-xs font-medium text-content">
                SESSDATA {!importForm.raw_cookie && <span className="text-rose-500">*</span>}
              </label>
              <input
                value={importForm.sessdata}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, sessdata: e.target.value }))
                }
                placeholder="Dán giá trị SESSDATA…"
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 font-mono text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content">
                bili_jct (CSRF Token)
              </label>
              <input
                value={importForm.bili_jct}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, bili_jct: e.target.value }))
                }
                placeholder="Giá trị bili_jct…"
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 font-mono text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content">
                DedeUserID (UID tài khoản)
              </label>
              <input
                value={importForm.dedeuserid}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, dedeuserid: e.target.value }))
                }
                placeholder="Ví dụ: 3546945222085176"
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 font-mono text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-content">
                refresh_token <span className="text-content-subtle font-normal">(nếu có, để tự gia hạn)</span>
              </label>
              <input
                value={importForm.refresh_token}
                onChange={(e) =>
                  setImportForm((f) => ({ ...f, refresh_token: e.target.value }))
                }
                placeholder="refresh_token…"
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 font-mono text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
          </div>

          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowImport(false)}
              className="rounded-xl border border-border bg-surface px-4 py-2 text-xs font-medium text-content hover:bg-surface-muted cursor-pointer"
            >
              Hủy
            </button>
            <button
              type="button"
              disabled={!importForm.raw_cookie.trim() && !importForm.sessdata.trim()}
              onClick={() => void submitImport()}
              className="rounded-xl bg-pink-600 px-5 py-2 text-xs font-medium text-white hover:bg-pink-500 disabled:opacity-50 cursor-pointer"
            >
              Lưu & Xác minh
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
