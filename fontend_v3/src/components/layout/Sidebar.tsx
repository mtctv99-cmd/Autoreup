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
  NoteBlank,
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
      { icon: BarChart3, label: 'Analytics', to: '/analytics' },
      { icon: NoteBlank, label: 'Logs', to: '/logs' },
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
          'fixed left-0 top-0 z-50 flex min-h-[100dvh] w-72 flex-col justify-between border-r border-border/80 bg-sidebar/95 shadow-[16px_0_60px_rgb(var(--shadow)/0.06)] backdrop-blur-xl transition-transform duration-300 lg:translate-x-0 lg:transition-none',
          isOpen ? 'translate-x-0' : '-translate-x-full',
        )}
      >
        {/* Brand */}
        <div className="flex h-20 items-center justify-between border-b border-border/80 px-5">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-2xl bg-primary text-primary-contrast shadow-diffuse">
              <Activity size={20} weight="fill" />
            </div>
            <div>
              <span className="block text-sm font-semibold tracking-tight text-content">Sever Studio</span>
              <span className="text-xs text-content-subtle">Video pipeline control</span>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-content-muted hover:bg-surface-muted lg:hidden"
            aria-label="Close sidebar"
          >
            <X size={18} />
          </button>
        </div>

        {/* Navigation */}
        <nav className="scroll-area flex-1 space-y-6 overflow-y-auto px-4 py-5">
          {navGroups.map((group) => (
            <div key={group.title}>
              <p className="mb-2 px-3 text-[11px] font-semibold text-content-subtle">
                {group.title}
              </p>
              <div className="space-y-1">
                {group.items.map((item) => (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    end={item.end}
                    className={({ isActive }) =>
                      cn(
                        'relative flex items-center gap-3 rounded-2xl px-3 py-2.5 text-sm font-medium transition-colors',
                        isActive
                          ? 'text-content'
                          : 'text-content-muted hover:bg-surface-muted hover:text-content',
                      )
                    }
                  >
                    {({ isActive }) => (
                      <>
                        {isActive && (
                          <motion.span
                            layoutId="nav-pill"
                            className="absolute inset-0 rounded-2xl border border-border bg-surface shadow-diffuse"
                            transition={{
                              type: 'spring',
                              stiffness: 380,
                              damping: 30,
                            }}
                          />
                        )}
                        <item.icon
                          size={18}
                          className={cn('relative z-10', isActive ? 'text-primary' : '')}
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
        <div className="border-t border-border/80 px-5 py-5">
          <p className="mb-2 text-xs font-medium text-content-subtle">
            Appearance
          </p>
          <ThemeToggle />
        </div>
      </aside>
    </>
  );
}

export { Sidebar };
