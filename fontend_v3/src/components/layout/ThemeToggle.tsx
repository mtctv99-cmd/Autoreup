import { motion } from 'framer-motion';
import { useOptionalTheme } from '../theme/ThemeProvider';
import { Sun, Moon } from '../../lib/icons';
import { springTransition } from '../ui/motion-tokens';

function ThemeToggle() {
  const theme = useOptionalTheme();

  if (!theme) return null;

  const isDark = theme.resolved === 'dark';

  const toggle = () => {
    theme.setMode(isDark ? 'light' : 'dark');
  };

  return (
    <button
      type="button"
      onClick={toggle}
      className="relative inline-flex h-9 w-16 items-center rounded-full border border-border bg-surface-muted px-1 transition-colors"
    >
      <Sun
        aria-label="Toggle light mode"
        size={16}
        weight={isDark ? 'regular' : 'fill'}
        className={`absolute left-1.5 z-10 transition-opacity ${
          isDark ? 'opacity-40' : 'opacity-100'
        }`}
      />
      <Moon
        aria-label="Toggle dark mode"
        size={16}
        weight={isDark ? 'fill' : 'regular'}
        className={`absolute right-1.5 z-10 transition-opacity ${
          isDark ? 'opacity-100' : 'opacity-40'
        }`}
      />
      <motion.span
        layout
        transition={springTransition}
        style={{ left: isDark ? 'calc(100% - 2rem)' : '0.25rem' }}
        className="absolute top-0.5 z-0 h-8 w-8 rounded-full bg-primary shadow-sm"
      />
    </button>
  );
}

export { ThemeToggle };
