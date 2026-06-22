import { lazy, Suspense } from 'react';
import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { AppLayout } from './components/layout/AppLayout';
import { ThemeProvider } from './components/theme/ThemeProvider';
import { SkeletonPanel } from './components/ui';
import { usePageTracking } from './hooks/usePageTracking';
import { ErrorBoundary } from './components/ErrorBoundary';

const MonitorPage = lazy(() => import('./pages/Dashboard/MonitorPage').then(m => ({default: m.MonitorPage})));
const AddJobPage = lazy(() => import('./pages/Jobs/AddJobPage').then(m => ({default: m.AddJobPage})));
const JobListPage = lazy(() => import('./pages/Jobs/JobListPage').then(m => ({default: m.JobListPage})));
const JobDetailPage = lazy(() => import('./pages/Jobs/JobDetailPage').then(m => ({default: m.JobDetailPage})));
const UploadQueuePage = lazy(() => import('./pages/UploadQueuePage').then(m => ({default: m.UploadQueuePage})));
const SettingsPage = lazy(() => import('./pages/Settings/SettingsPage').then(m => ({default: m.SettingsPage})));
const SettingsHistoryPage = lazy(() => import('./pages/SettingsHistoryPage').then(m => ({default: m.SettingsHistoryPage})));
const PlaylistsPage = lazy(() => import('./pages/PlaylistsPage').then(m => ({default: m.PlaylistsPage})));
const ShortFilmsPage = lazy(() => import('./pages/ShortFilmsPage').then(m => ({default: m.ShortFilmsPage})));
const AnalyticsPage = lazy(() => import('./pages/AnalyticsPage').then(m => ({default: m.AnalyticsPage})));
const LogsPage = lazy(() => import('./pages/LogsPage').then(m => ({default: m.LogsPage})));
const BrowserIdentitiesPage = lazy(() => import('./pages/BrowserIdentitiesPage').then(m => ({default: m.BrowserIdentitiesPage})));
// RenderStudioPage removed — use Settings > Render Studio tab instead

const FB = <div className="space-y-4"><SkeletonPanel lines={6}/></div>;
function NotFound() { return <div className="flex flex-col items-center justify-center py-20"><h1 className="text-4xl font-bold text-gray-400">404</h1><p className="mt-2 text-gray-500">Page not found</p></div>; }

function AppRoutes() {
  usePageTracking();
  return (<Suspense fallback={FB}><Routes>
    <Route element={<AppLayout/>}>
      <Route index element={<Suspense fallback={FB}><MonitorPage/></Suspense>}/>
      <Route path="jobs" element={<Suspense fallback={FB}><JobListPage/></Suspense>}/>
      <Route path="jobs/add" element={<Suspense fallback={FB}><AddJobPage/></Suspense>}/>
      <Route path="jobs/:jobId" element={<Suspense fallback={FB}><JobDetailPage/></Suspense>}/>
      <Route path="queue" element={<Suspense fallback={FB}><UploadQueuePage/></Suspense>}/>
      <Route path="playlists" element={<Suspense fallback={FB}><PlaylistsPage/></Suspense>}/>
      <Route path="short-films" element={<Suspense fallback={FB}><ShortFilmsPage/></Suspense>}/>
      <Route path="analytics" element={<Suspense fallback={FB}><AnalyticsPage/></Suspense>}/>
      <Route path="logs" element={<Suspense fallback={FB}><LogsPage/></Suspense>}/>
      <Route path="settings" element={<Suspense fallback={FB}><SettingsPage/></Suspense>}/>
      <Route path="settings/history" element={<Suspense fallback={FB}><SettingsHistoryPage/></Suspense>}/>
      <Route path="browser-identities" element={<Suspense fallback={FB}><BrowserIdentitiesPage/></Suspense>}/>
      <Route path="browser-identities/:profileId" element={<Suspense fallback={FB}><BrowserIdentitiesPage/></Suspense>}/>
      <Route path="*" element={<NotFound/>}/>
    </Route>
  </Routes></Suspense>);
}

function App() { return (<ErrorBoundary><ThemeProvider><BrowserRouter><AppRoutes/></BrowserRouter></ThemeProvider></ErrorBoundary>); }
export default App;
