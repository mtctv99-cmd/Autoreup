import { useState, useEffect } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { NavLink, useLocation } from 'react-router-dom';
import { cn } from '../../lib/utils';
import {
  LayoutDashboard,
  ListVideo,
  FilmSlate,
  UploadCloud,
  Settings,
  Globe,
  X,
  Menu,
  Bug,
} from '../../lib/icons';
import { ThemeToggle } from './ThemeToggle';

type NavItem = {
  icon: React.ElementType;
  label: string;
  to: string;
  end?: boolean;
};

const navItems: NavItem[] = [
  { icon: LayoutDashboard, label: 'Dashboard', to: '/', end: true },
  { icon: ListVideo, label: 'Jobs', to: '/jobs' },
  { icon: UploadCloud, label: 'Queue', to: '/queue' },
  { icon: ListVideo, label: 'Playlists', to: '/playlists' },
  { icon: FilmSlate, label: 'Short Films', to: '/short-films' },
  { icon: Bug, label: 'Hunter', to: '/hunter' },
  { icon: Settings, label: 'Settings', to: '/settings' },
  { icon: Globe, label: 'Browser IDs', to: '/browser-identities' },
];

function Header({ lostLoginCount }: { lostLoginCount?: number }) {
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const location = useLocation();

  useEffect(() => {
    setMobileMenuOpen(false);
  }, [location.pathname]);

  return (
    <header className="sticky top-0 z-40 w-full border-b border-border/80 bg-surface">
      <div className="mx-auto flex h-14 max-w-[1440px] items-center justify-between px-4 sm:px-6 lg:px-8">
        {/* Nav Items */}
        <div className="flex items-center gap-3">
          {/* Global Quick Add Job Button */}
          <NavLink
            to="/jobs/add"
            className="flex items-center gap-1.5 rounded-lg bg-primary px-3 py-1.5 text-xs font-semibold text-white hover:bg-primary/90 transition-colors"
            title="Create New Pipeline Job"
          >
            <span className="text-sm font-semibold leading-none">+</span>
            <span>Add Job</span>
          </NavLink>

          {/* Desktop Nav */}
          <nav className="hidden items-center gap-1 md:flex">
            {navItems.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  cn(
                    'relative flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors',
                    isActive
                      ? 'text-primary font-semibold'
                      : 'text-content-muted hover:bg-surface-muted hover:text-content',
                  )
                }
              >
                {({ isActive }) => (
                  <>
                    {isActive && (
                      <motion.span
                        layoutId="header-nav-pill"
                        className="absolute inset-0 rounded-lg bg-primary/10 border border-primary/20"
                        transition={{
                          type: 'spring',
                          stiffness: 400,
                          damping: 30,
                        }}
                      />
                    )}
                    <item.icon
                      size={15}
                      className={cn('relative z-10', isActive ? 'text-primary' : 'text-content-muted')}
                      weight={isActive ? 'fill' : 'regular'}
                    />
                    <span className="relative z-10">{item.label}</span>
                    {item.to === '/browser-identities' && (lostLoginCount ?? 0) > 0 && (
                      <span className="relative z-10 flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-semibold text-white">
                        {lostLoginCount}
                      </span>
                    )}
                  </>
                )}
              </NavLink>
            ))}
          </nav>
        </div>

        {/* Right actions: ThemeToggle + Mobile hamburger */}
        <div className="flex items-center gap-2">
          <ThemeToggle />

          {/* Mobile hamburger button */}
          <button
            type="button"
            onClick={() => setMobileMenuOpen(!mobileMenuOpen)}
            className="flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-surface text-content md:hidden"
            aria-label="Toggle menu"
          >
            {mobileMenuOpen ? <X size={16} /> : <Menu size={16} />}
          </button>
        </div>
      </div>

      {/* Mobile Drawer */}
      <AnimatePresence>
        {mobileMenuOpen && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            className="overflow-hidden border-t border-border bg-surface md:hidden"
          >
            <div className="space-y-1 px-4 py-3">
              {navItems.map((item) => (
                <NavLink
                  key={item.to}
                  to={item.to}
                  end={item.end}
                  className={({ isActive }) =>
                    cn(
                      'flex items-center gap-2.5 rounded-lg px-3 py-2 text-xs font-medium transition-colors',
                      isActive
                        ? 'bg-primary/10 text-primary font-semibold'
                        : 'text-content-muted hover:bg-surface-muted hover:text-content',
                    )
                  }
                >
                  <item.icon size={16} weight="regular" />
                  <span>{item.label}</span>
                  {item.to === '/browser-identities' && (lostLoginCount ?? 0) > 0 && (
                    <span className="ml-auto flex h-4 min-w-4 items-center justify-center rounded-full bg-rose-500 px-1 text-[10px] font-semibold text-white">
                      {lostLoginCount}
                    </span>
                  )}
                </NavLink>
              ))}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </header>
  );
}

export { Header };
