import { motion } from 'framer-motion';
import { useOptionalTheme } from '../theme/ThemeProvider';
import { Sun, Moon } from '../icons';
import { springTransition } from '../ui/motion-tokens';

/*
  Compact light/dark switch. Animates the active thumb with a shared layoutId
  spring transition. Cycles light -> dark (system resolves on first paint).
*/
export function ThemeToggle() {
  const theme = useOptionalTheme();
  if (!theme) return null;
  const { resolvedTheme, setThemeMode } = theme;
  const isDark = resolvedTheme === 'dark';

  return (
    <button
      type="button"
      onClick={() => setThemeMode(isDark ? 'light' : 'dark')}
      className="relative inline-flex h-9 w-16 items-center rounded-full border border-border bg-surface-muted px-1 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
      aria-label={isDark ? 'Switch to light theme' : 'Switch to dark theme'}
      aria-pressed={isDark}
    >
      <span className="flex w-full items-center justify-between px-1 text-content-subtle">
        <Sun size={13} weight={isDark ? 'regular' : 'fill'} />
        <Moon size={13} weight={isDark ? 'fill' : 'regular'} />
      </span>
      <motion.span
        layout
        transition={springTransition}
        className="absolute top-1 h-7 w-7 rounded-full bg-surface shadow-diffuse"
        style={{ left: isDark ? 'calc(100% - 2rem)' : '0.25rem' }}
      />
    </button>
  );
}
