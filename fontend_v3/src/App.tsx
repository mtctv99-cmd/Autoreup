import { lazy, Suspense } from 'react';
import { BrowserRouter, Routes, Route } from 'react-router-dom';
import { AppLayout } from './components/layout/AppLayout';
import { ThemeProvider } from './components/theme/ThemeProvider';
import { SkeletonPanel } from './components/ui';
import { ToastContainer } from './components/Toast';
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
const BrowserIdentitiesPage = lazy(() => import('./pages/BrowserIdentitiesPage').then(m => ({default: m.BrowserIdentitiesPage})));
const HunterPage = lazy(() => import('./pages/HunterPage').then(m => ({default: m.HunterPage})));
// RenderStudioPage removed — use Settings > Render Studio tab instead

const FB = <div className="space-y-4"><SkeletonPanel lines={6}/></div>;
function NotFound() { return <div className="flex flex-col items-center justify-center py-20"><h1 className="text-4xl font-semibold text-gray-400">404</h1><p className="mt-2 text-gray-500">Page not found</p></div>; }

function AppRoutes() {
  usePageTracking();
  return (<Suspense fallback={FB}><Routes>
    <Route element={<AppLayout/>}>
      <Route index element={<MonitorPage/>}/>
      <Route path="jobs" element={<JobListPage/>}/>
      <Route path="jobs/add" element={<AddJobPage/>}/>
      <Route path="jobs/:jobId" element={<JobDetailPage/>}/>
      <Route path="queue" element={<UploadQueuePage/>}/>
      <Route path="playlists" element={<PlaylistsPage/>}/>
      <Route path="short-films" element={<ShortFilmsPage/>}/>
      <Route path="analytics" element={<AnalyticsPage/>}/>
      <Route path="settings" element={<SettingsPage/>}/>
      <Route path="settings/history" element={<SettingsHistoryPage/>}/>
      <Route path="hunter" element={<HunterPage/>}/>
      <Route path="browser-identities" element={<BrowserIdentitiesPage/>}/>
      <Route path="browser-identities/:profileId" element={<BrowserIdentitiesPage/>}/>
      <Route path="*" element={<NotFound/>}/>
    </Route>
  </Routes></Suspense>);
}

function App() { return (<ErrorBoundary><ThemeProvider><BrowserRouter><AppRoutes/><ToastContainer/></BrowserRouter></ThemeProvider></ErrorBoundary>); }
export default App;
