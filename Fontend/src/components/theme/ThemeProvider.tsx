import React, { createContext, useContext, useEffect, useMemo, useState } from 'react';

type ThemeMode = 'light' | 'dark' | 'system';
type ResolvedTheme = 'light' | 'dark';

type ThemeContextValue = {
  themeMode: ThemeMode;
  resolvedTheme: ResolvedTheme;
  setThemeMode: (mode: ThemeMode) => void;
};

const STORAGE_KEY = 'agstudio-v3-theme-mode';

const ThemeContext = createContext<ThemeContextValue | null>(null);

function prefersDarkMedia(): MediaQueryList | null {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return null;
  }
  return window.matchMedia('(prefers-color-scheme: dark)');
}

function getSystemTheme(): ResolvedTheme {
  return prefersDarkMedia()?.matches ? 'dark' : 'light';
}

export const ThemeProvider: React.FC<React.PropsWithChildren> = ({ children }) => {
  const [themeMode, setThemeMode] = useState<ThemeMode>(() => {
    if (typeof window === 'undefined') {
      return 'system';
    }
    const stored = window.localStorage.getItem(STORAGE_KEY);
    return stored === 'light' || stored === 'dark' || stored === 'system' ? stored : 'system';
  });
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>(getSystemTheme);

  useEffect(() => {
    const media = prefersDarkMedia();
    const syncTheme = () => {
      const nextResolved = themeMode === 'system' ? getSystemTheme() : themeMode;
      setResolvedTheme(nextResolved);
      document.documentElement.dataset.theme = nextResolved;
      document.documentElement.dataset.themeMode = themeMode;
    };

    syncTheme();
    media?.addEventListener('change', syncTheme);
    try {
      window.localStorage.setItem(STORAGE_KEY, themeMode);
    } catch {
      // localStorage may be unavailable (private mode, SSR, tests)
    }

    return () => media?.removeEventListener('change', syncTheme);
  }, [themeMode]);

  const value = useMemo(
    () => ({
      themeMode,
      resolvedTheme,
      setThemeMode,
    }),
    [resolvedTheme, themeMode]
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
};

// eslint-disable-next-line react-refresh/only-export-components
export function useTheme(): ThemeContextValue {
  const context = useContext(ThemeContext);
  if (!context) {
    throw new Error('useTheme must be used within ThemeProvider');
  }
  return context;
}

// Non-throwing variant for leaf widgets (e.g. a theme toggle) that may be
// rendered in isolation. Returns null when no ThemeProvider is mounted.
// eslint-disable-next-line react-refresh/only-export-components
export function useOptionalTheme(): ThemeContextValue | null {
  return useContext(ThemeContext);
}
