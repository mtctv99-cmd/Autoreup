import { useState, useEffect } from 'react';
import { Outlet, Link } from 'react-router-dom';
import { Header } from './Header';
import { apiRequest, getBrowserProfiles } from '../../lib/api';
import type { BrowserProfile } from '../../lib/types';

function AppLayout() {
  const [authFailedProfiles, setAuthFailedProfiles] = useState<BrowserProfile[]>([]);

  useEffect(() => {
    let mounted = true;
    const checkAuthStatus = async () => {
      try {
        const data = await getBrowserProfiles();
        const list = Array.isArray(data)
          ? data
          : ((data as Record<string, unknown>)?.upload_profiles as BrowserProfile[]) || [];
        // YouTube uploads use the Data API. A stale browser-login flag is not a
        // real outage once the channel has an OAuth token — the identities page
        // applies the same rule.
        const connected = new Set<string>();
        const youtube = list.filter(
          (p: BrowserProfile) => p.platform?.toLowerCase() === 'youtube',
        );
        await Promise.all(youtube.map(async (p: BrowserProfile) => {
          try {
            const status = await apiRequest(
              `/api/youtube-oauth/status/${encodeURIComponent(p.id)}`,
            ) as { connected?: boolean };
            if (status?.connected) connected.add(p.id);
          } catch {
            // No token / stale profile: keep the flag-based warning.
          }
        }));
        const failed = list.filter(
          (p: BrowserProfile) =>
            !connected.has(p.id) && (
              p.login_required === true ||
              p.cookies_valid === false ||
              p.health === 'bad' ||
              Boolean(p.last_auth_error)
            )
        );
        if (mounted) setAuthFailedProfiles(failed);
      } catch {
        // ignore
      }
    };

    checkAuthStatus();
    const interval = setInterval(checkAuthStatus, 30000);
    return () => {
      mounted = false;
      clearInterval(interval);
    };
  }, []);

  return (
    <div className="flex min-h-[100dvh] w-full flex-col bg-background bg-app-shell">
      <Header lostLoginCount={authFailedProfiles.length} />

      {authFailedProfiles.length > 0 && (
        <div className="border-b border-rose-500/40 bg-rose-500/10 px-4 py-2 text-rose-800 dark:border-rose-500/30 dark:bg-rose-950/40 dark:text-rose-200">
          <div className="mx-auto flex max-w-[1440px] items-center justify-between gap-3 text-xs sm:text-sm">
            <div className="flex items-center gap-2 overflow-hidden">
              <span className="relative flex h-2.5 w-2.5 shrink-0">
                <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-rose-500 opacity-75"></span>
                <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-rose-600"></span>
              </span>
              <span className="font-bold text-rose-600 dark:text-rose-400">
                ⚠️ CẢNH BÁO MẤT ĐĂNG NHẬP:
              </span>
              <span className="truncate font-medium">
                Phát hiện {authFailedProfiles.length} kênh bị mất login (
                {authFailedProfiles.map((p) => p.name || p.channel_name || p.id).join(', ')}
                ). Các video upload đang bị hoãn retry!
              </span>
            </div>
            <Link
              to="/browser-identities"
              className="flex shrink-0 items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-1 text-xs font-semibold text-white shadow-xs hover:bg-rose-700 transition-all"
            >
              <span>Đăng nhập lại ngay</span>
              <span>→</span>
            </Link>
          </div>
        </div>
      )}

      {/* Main content */}
      <main className="flex-1">
        <div className="mx-auto max-w-[1440px] px-4 py-4 sm:px-6 lg:px-8">
          <Outlet />
        </div>
      </main>
    </div>
  );
}

export { AppLayout };
