import { BrowserRouter, Navigate, Routes, Route, useParams } from 'react-router-dom';
import { AppLayout } from './components/layout/AppLayout';
import { DashboardPage } from './pages/DashboardPage';
import { UploadQueuePage } from './pages/UploadQueuePage';
import { SettingsPage } from './pages/SettingsPage';
import { PlaylistsPage } from './pages/PlaylistsPage';
import { LogsPage } from './pages/LogsPage';
import { ErrorBoundary } from './components/ErrorBoundary';

function BrowserIdentityRedirect() {
  const { profileId } = useParams<{ profileId: string }>();
  const to = profileId
    ? `/settings?section=browser_identities&profile=${encodeURIComponent(profileId)}`
    : '/settings?section=browser_identities';

  return <Navigate to={to} replace />;
}

function App() {
  return (
    <ErrorBoundary>
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<AppLayout />}>
            <Route index element={<DashboardPage />} />
            <Route path="playlists" element={<PlaylistsPage />} />
            <Route path="logs" element={<LogsPage />} />
            <Route path="queue" element={<UploadQueuePage />} />
            <Route path="settings" element={<SettingsPage />} />
            <Route path="render-studio/*" element={<Navigate to="/settings?section=render_studio" replace />} />
            <Route path="browser-identities" element={<BrowserIdentityRedirect />} />
            <Route path="browser-identities/:profileId" element={<BrowserIdentityRedirect />} />
          </Route>
        </Routes>
      </BrowserRouter>
    </ErrorBoundary>
  );
}

export default App;
