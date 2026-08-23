import { Outlet } from 'react-router-dom';
import { Header } from './Header';

function AppLayout() {
  return (
    <div className="flex min-h-[100dvh] w-full flex-col bg-background bg-app-shell">
      <Header />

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
