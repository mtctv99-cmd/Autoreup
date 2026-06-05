import React, { useEffect } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import { motion } from 'framer-motion';
import {
  Activity,
  LayoutDashboard,
  ListVideo,
  BarChart3,
  Settings,
  UploadCloud,
  X,
} from '../icons';
import { cn } from '../../lib/utils';
import { ThemeToggle } from './ThemeToggle';

const navGroups = [
  {
    label: 'Operations',
    items: [
      { name: 'Jobs', href: '/', icon: LayoutDashboard },
      { name: 'Playlists', href: '/playlists', icon: ListVideo },
      { name: 'Short Films', href: '/short-films', icon: ListVideo },
      { name: 'Upload Queue', href: '/queue', icon: UploadCloud },
    ],
  },
  {
    label: 'Configuration',
    items: [{ name: 'Settings', href: '/settings', icon: Settings }],
  },
  {
    label: 'Observability',
    items: [{ name: 'Analytics', href: '/logs', icon: BarChart3 }],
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
          'fixed inset-0 z-30 bg-black/40 backdrop-blur-sm transition-opacity lg:hidden',
          isOpen ? 'opacity-100' : 'pointer-events-none opacity-0',
        )}
        aria-label="Close navigation menu"
        onClick={onClose}
      />
      <aside
        className={cn(
          'fixed inset-y-0 left-0 z-40 flex min-h-[100dvh] w-64 flex-col justify-between',
          'border-r border-border bg-sidebar transition-transform duration-300 ease-spring lg:translate-x-0',
          isOpen ? 'translate-x-0' : '-translate-x-full',
        )}
        aria-label="Primary navigation"
      >
        <div>
          <div className="flex h-20 items-center gap-3 border-b border-border px-6">
            <span className="flex h-9 w-9 items-center justify-center rounded-2xl bg-primary text-primary-contrast shadow-[inset_0_1px_0_rgba(255,255,255,0.18)]">
              <Activity size={20} weight="bold" />
            </span>
            <div className="min-w-0">
              <div className="font-semibold tracking-tight text-content">Antigravity</div>
              <p className="font-mono text-[11px] font-medium text-content-subtle">Studio v3.0.0</p>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="ml-auto inline-flex h-9 w-9 items-center justify-center rounded-lg text-content-subtle transition-colors hover:bg-surface-muted hover:text-content focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 lg:hidden"
              aria-label="Close navigation menu"
            >
              <X size={18} />
            </button>
          </div>

          <nav className="space-y-5 px-4 py-6">
            {navGroups.map((group) => (
              <div key={group.label}>
                <div className="mb-2 px-3 text-[11px] font-semibold uppercase tracking-[0.18em] text-content-subtle">
                  {group.label}
                </div>
                <div className="space-y-1">
                  {group.items.map((item) => {
                    const Icon = item.icon;
                    const isActive =
                      location.pathname === item.href ||
                      location.pathname.startsWith(`${item.href}/`);

                    return (
                      <NavLink
                        key={item.href}
                        to={item.href}
                        className={cn(
                          'group relative flex items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-medium transition-colors duration-200',
                          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30 focus-visible:ring-offset-2 focus-visible:ring-offset-background',
                          isActive
                            ? 'text-primary'
                            : 'text-content-muted hover:bg-surface-muted hover:text-content',
                        )}
                      >
                        {isActive ? (
                          <motion.span
                            layoutId="nav-active-pill"
                            className="absolute inset-0 rounded-xl bg-primary/10"
                            transition={{ type: 'spring', stiffness: 120, damping: 22 }}
                          />
                        ) : null}
                        <Icon
                          size={18}
                          weight={isActive ? 'fill' : 'regular'}
                          className="relative z-10 shrink-0"
                        />
                        <span className="relative z-10">{item.name}</span>
                      </NavLink>
                    );
                  })}
                </div>
              </div>
            ))}
          </nav>
        </div>

        <div className="flex items-center justify-between border-t border-border px-6 py-4">
          <span className="text-xs font-medium text-content-subtle">Appearance</span>
          <ThemeToggle />
        </div>
      </aside>
    </>
  );
};
