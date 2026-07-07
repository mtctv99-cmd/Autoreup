import { useState, useCallback } from 'react';
import { Outlet } from 'react-router-dom';
import { cn } from '../../lib/utils';
import { Sidebar } from './Sidebar';
import { Menu } from '../../lib/icons';

function AppLayout() {
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);

  const openSidebar = useCallback(() => setIsSidebarOpen(true), []);
  const closeSidebar = useCallback(() => setIsSidebarOpen(false), []);

  return (
    <div className="flex min-h-[100dvh] w-full bg-background bg-app-shell">
      <Sidebar isOpen={isSidebarOpen} onClose={closeSidebar} />

      {/* Mobile hamburger */}
      <button
        type="button"
        onClick={openSidebar}
        className={cn(
          'fixed left-4 top-4 z-10 rounded-xl border border-border bg-surface/90 p-2.5 shadow-diffuse backdrop-blur lg:hidden',
          isSidebarOpen && 'hidden',
        )}
        aria-label="Open menu"
      >
        <Menu size={20} />
      </button>

      {/* Main content */}
      <main className="flex-1 flex-col lg:ml-72">
        <div className="mx-auto max-w-[1440px] px-4 py-5 sm:px-6 lg:px-8 lg:py-8">
          <Outlet />
        </div>
      </main>
    </div>
  );
}

export { AppLayout };
