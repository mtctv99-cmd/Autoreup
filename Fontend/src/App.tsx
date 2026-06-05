import { lazy, Suspense } from 'react';
import { BrowserRouter, Navigate, Routes, Route, useParams } from 'react-router-dom';
import { AppLayout } from './components/layout/AppLayout';
import { ErrorBoundary } from './components/ErrorBoundary';
import { usePageTracking } from './hooks/usePageTracking';
import { ThemeProvider } from './components/theme/ThemeProvider';
import { SkeletonPanel } from './components/ui';

// Route-level code splitting. Pages keep their named exports (used by tests),
// so each lazy import maps the named export onto `default`.
const DashboardPage = lazy(() => import('./pages/DashboardPage').then((m) => ({ default: m.DashboardPage })));
const UploadQueuePage = lazy(() => import('./pages/UploadQueuePage').then((m) => ({ default: m.UploadQueuePage })));
const SettingsPage = lazy(() => import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })));
const SettingsHistoryPage = lazy(() => import('./pages/SettingsHistoryPage').then((m) => ({ default: m.SettingsHistoryPage })));
const PlaylistsPage = lazy(() => import('./pages/PlaylistsPage').then((m) => ({ default: m.PlaylistsPage })));
const ShortFilmsPage = lazy(() => import('./pages/ShortFilmsPage').then((m) => ({ default: m.ShortFilmsPage })));
const LogsPage = lazy(() => import('./pages/LogsPage').then((m) => ({ default: m.LogsPage })));
const JobDetailPage = lazy(() => import('./pages/JobDetailPage').then((m) => ({ default: m.JobDetailPage })));

function BrowserIdentityRedirect() {
  const { profileId } = useParams<{ profileId: string }>();
  const to = profileId
    ? `/settings?section=browser_identities&profile=${encodeURIComponent(profileId)}`
    : '/settings?section=browser_identities';

  return <Navigate to={to} replace />;
}

function RouteFallback() {
  return (
    <div className="space-y-4">
      <SkeletonPanel lines={6} />
    </div>
  );
}

function NotFound() {
  return (
    <div className="flex flex-col items-center justify-center py-20">
      <h1 className="text-4xl font-bold text-gray-400">404</h1>
      <p className="mt-2 text-gray-500">Page not found</p>
    </div>
  );
}

function AppRoutes() {
  usePageTracking();

  return (
    <Suspense fallback={<RouteFallback />}>
      <Routes>
        <Route path="/" element={<AppLayout />}>
          <Route index element={<DashboardPage />} />
          <Route path="playlists" element={<PlaylistsPage />} />
          <Route path="short-films" element={<ShortFilmsPage />} />
          <Route path="logs" element={<LogsPage />} />
          <Route path="queue" element={<UploadQueuePage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route path="settings/history" element={<SettingsHistoryPage />} />
          <Route path="jobs/:jobId" element={<JobDetailPage />} />
          <Route path="render-studio/*" element={<Navigate to="/settings?section=render_studio" replace />} />
          <Route path="browser-identities" element={<BrowserIdentityRedirect />} />
          <Route path="browser-identities/:profileId" element={<BrowserIdentityRedirect />} />
          <Route path="*" element={<NotFound />} />
        </Route>
      </Routes>
    </Suspense>
  );
}

function App() {
  return (
    <ErrorBoundary>
      <ThemeProvider>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </ThemeProvider>
    </ErrorBoundary>
  );
}

export default App;
