import { useEffect } from 'react';
import { motion } from 'framer-motion';
import { NavLink, useLocation } from 'react-router-dom';
import { cn } from '../../lib/utils';
import {
  Activity,
  X,
  LayoutDashboard,
  ListVideo,
  UploadCloud,
  Settings,
  BarChart3,
  FilmSlate,
  Globe,
  Palette,
} from '../../lib/icons';
import { ThemeToggle } from './ThemeToggle';

interface SidebarProps {
  isOpen: boolean;
  onClose: () => void;
}

type NavItem = {
  icon: React.ElementType;
  label: string;
  to: string;
  end?: boolean;
};

const navGroups: { title: string; items: NavItem[] }[] = [
  {
    title: 'Monitor',
    items: [
      { icon: LayoutDashboard, label: 'Dashboard', to: '/', end: true },
      { icon: ListVideo, label: 'Jobs', to: '/jobs' },
      { icon: UploadCloud, label: 'Queue', to: '/queue' },
      { icon: BarChart3, label: 'Analytics', to: '/logs' },
    ],
  },
  {
    title: 'Content',
    items: [
      { icon: ListVideo, label: 'Playlists', to: '/playlists' },
      { icon: FilmSlate, label: 'Short Films', to: '/short-films' },
    ],
  },
  {
    title: 'System',
    items: [
      { icon: Settings, label: 'Settings', to: '/settings' },
      { icon: Globe, label: 'Browser IDs', to: '/browser-identities' },
      { icon: Palette, label: 'Render Studio', to: '/render-studio' },
    ],
  },
];

function Sidebar({ isOpen, onClose }: SidebarProps) {
  const location = useLocation();

  useEffect(() => {
    onClose();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.pathname]);

  return (
    <>
      {/* Mobile overlay */}
      <div
        className={cn(
          'fixed inset-0 z-40 bg-black/40 backdrop-blur-sm transition-opacity duration-300 lg:hidden',
          isOpen ? 'opacity-100' : 'pointer-events-none opacity-0',
        )}
        onClick={onClose}
      />

      {/* Sidebar */}
      <aside
        className={cn(
          'fixed left-0 top-0 z-50 flex w-64 min-h-screen flex-col justify-between border-r border-border bg-sidebar transition-transform duration-300 lg:translate-x-0 lg:transition-none',
          isOpen ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        {/* Brand */}
        <div className="flex items-center justify-between px-4 h-16 border-b border-border">
          <div className="flex items-center gap-3">
            <div className="flex items-center justify-center w-9 h-9 rounded-2xl bg-primary text-primary-foreground">
              <Activity size={20} weight="fill" />
            </div>
            <div>
              <span className="text-sm font-semibold">Sever Studio</span>
              <span className="ml-1.5 text-[10px] font-mono text-content-muted">
                v3
              </span>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="lg:hidden p-1.5 rounded-lg hover:bg-surface-muted text-content-muted"
            aria-label="Close sidebar"
          >
            <X size={18} />
          </button>
        </div>

        {/* Navigation */}
        <nav className="flex-1 overflow-y-auto px-3 py-4 space-y-6">
          {navGroups.map((group) => (
            <div key={group.title}>
              <p className="px-3 mb-1 text-[11px] font-semibold uppercase tracking-widest text-content-muted">
                {group.title}
              </p>
              <div className="space-y-0.5">
                {group.items.map((item) => (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={item.end}
                    className={({ isActive }) =>
                      cn(
                        'relative flex items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-medium transition-colors',
                        isActive
                          ? 'text-primary'
                          : 'text-content-muted hover:bg-surface-muted hover:text-content',
                      )
                    }
                  >
                    {({ isActive }) => (
                      <>
                        {isActive && (
                          <motion.span
                            layoutId="nav-pill"
                            className="absolute inset-0 rounded-xl bg-primary/10"
                            transition={{
                              type: 'spring',
                              stiffness: 380,
                              damping: 30,
                            }}
                          />
                        )}
                        <item.icon
                          size={18}
                          className="relative z-10"
                          weight={isActive ? 'fill' : 'regular'}
                        />
                        <span className="relative z-10">{item.label}</span>
                      </>
                    )}
                  </NavLink>
                ))}
              </div>
            </div>
          ))}
        </nav>

        {/* Bottom */}
        <div className="border-t border-border px-4 py-4">
          <p className="text-xs font-medium text-content-muted mb-2">
            Appearance
          </p>
          <ThemeToggle />
        </div>
      </aside>
    </>
  );
}

export { Sidebar };
