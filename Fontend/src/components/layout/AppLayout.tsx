import React, { useCallback, useState } from 'react';
import { Outlet } from 'react-router-dom';
import { Sidebar } from './Sidebar';
import { Menu } from '../icons';

export const AppLayout: React.FC = () => {
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  const openSidebar = useCallback(() => setIsSidebarOpen(true), []);
  const closeSidebar = useCallback(() => setIsSidebarOpen(false), []);

  return (
    <div className="relative flex min-h-[100dvh] w-full bg-background">
      <Sidebar isOpen={isSidebarOpen} onClose={closeSidebar} />
      <div className="flex min-w-0 flex-1 flex-col bg-background lg:ml-64">
        <button
          type="button"
          onClick={openSidebar}
          className="fixed left-4 top-4 z-10 inline-flex h-10 w-10 items-center justify-center rounded-xl border border-border bg-surface/90 text-content-muted shadow-diffuse backdrop-blur transition-colors hover:bg-surface-muted hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 lg:hidden"
          aria-label="Open navigation menu"
        >
          <Menu size={18} />
        </button>
        <main className="mx-auto w-full max-w-[1400px] flex-1 overflow-x-hidden overflow-y-auto px-4 py-5 pb-10 sm:px-6 lg:px-8">
          <Outlet />
        </main>
      </div>
    </div>
  );
};
