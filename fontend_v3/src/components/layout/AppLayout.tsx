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
    <div className="flex min-h-screen w-full bg-background">
      <Sidebar isOpen={isSidebarOpen} onClose={closeSidebar} />

      {/* Mobile hamburger */}
      <button
        type="button"
        onClick={openSidebar}
        className={cn(
          'fixed left-4 top-4 z-10 rounded-xl border border-border bg-surface/90 backdrop-blur p-2.5 lg:hidden',
          isSidebarOpen && 'hidden',
        )}
        aria-label="Open menu"
      >
        <Menu size={20} />
      </button>

      {/* Main content */}
      <main className="flex-1 flex-col lg:ml-64">
        <div className="mx-auto max-w-[1400px] px-4 sm:px-6 lg:px-8 py-6">
          <Outlet />
        </div>
      </main>
    </div>
  );
}

export { AppLayout };
