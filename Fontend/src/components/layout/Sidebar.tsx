import React, { useEffect } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import {
  Activity,
  LayoutDashboard,
  ListVideo,
  BarChart3,
  Settings,
  UploadCloud,
  X,
} from 'lucide-react';
import { cn } from '../../lib/utils';

const navGroups = [
  {
    label: 'Operations',
    items: [
      { name: 'Jobs', href: '/', icon: LayoutDashboard },
      { name: 'Playlists', href: '/playlists', icon: ListVideo },
      { name: 'Upload Queue', href: '/queue', icon: UploadCloud },
    ],
  },
  {
    label: 'Configuration',
    items: [
      { name: 'Settings', href: '/settings', icon: Settings },
    ],
  },
  {
    label: 'Observability',
    items: [
      { name: 'Analytics', href: '/logs', icon: BarChart3 },
    ],
  },
];

type SidebarProps = {
  isOpen: boolean;
  onClose: () => void;
};

export const Sidebar: React.FC<SidebarProps> = ({ isOpen, onClose }) => {
  const location = useLocation();

  useEffect(() => {
    onClose();
  }, [location.pathname, onClose]);

  return (
    <>
      <button
        type="button"
        className={cn(
          'fixed inset-0 z-30 transition-opacity lg:hidden',
          isOpen ? 'opacity-100' : 'pointer-events-none opacity-0'
        )}
        style={{ backgroundColor: 'var(--app-overlay)' }}
        aria-label="Close navigation menu"
        onClick={onClose}
      />
      <aside
        className={cn(
          'app-shell-panel fixed inset-y-0 left-0 z-40 flex h-screen w-64 flex-col justify-between border-r border-slate-200 bg-sidebar transition-transform duration-200 lg:translate-x-0',
          isOpen ? 'translate-x-0' : '-translate-x-full'
        )}
        aria-label="Primary navigation"
      >
        <div>
          <div className="flex h-20 items-center gap-3 border-b border-slate-200/60 px-6">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-primary shadow-sm">
              <Activity size={20} className="text-white" />
            </div>
            <div className="min-w-0">
              <div className="font-semibold tracking-tight text-slate-800">Antigravity</div>
              <p className="text-[11px] font-medium text-slate-500">Studio v3.0.0</p>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="ml-auto inline-flex h-9 w-9 items-center justify-center rounded-lg text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 lg:hidden"
              aria-label="Close navigation menu"
            >
              <X size={18} />
            </button>
          </div>

          <nav className="space-y-5 px-4 py-6">
            {navGroups.map((group) => (
              <div key={group.label}>
                <div className="mb-2 px-3 text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-400">
                  {group.label}
                </div>
                <div className="space-y-1">
                  {group.items.map((item) => {
                    const Icon = item.icon;
                    const isActive =
                      location.pathname === item.href || location.pathname.startsWith(`${item.href}/`);

                    return (
                      <NavLink
                        key={item.href}
                        to={item.href}
                        className={cn(
                          'flex items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-medium transition-all duration-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 focus-visible:ring-offset-2 focus-visible:ring-offset-sidebar',
                          isActive
                            ? 'app-shell-nav-active bg-primary/10 text-primary'
                            : 'app-shell-nav-idle text-slate-600 hover:bg-slate-100/80 hover:text-slate-900'
                        )}
                      >
                        <Icon
                          size={18}
                          className={cn(
                            isActive ? 'text-primary stroke-[2.5]' : 'text-slate-500 stroke-2'
                          )}
                        />
                        {item.name}
                      </NavLink>
                    );
                  })}
                </div>
              </div>
            ))}
          </nav>
        </div>
      </aside>
    </>
  );
};
