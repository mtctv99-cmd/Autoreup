/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  darkMode: ['selector', '[data-theme="dark"]'],
  theme: {
    extend: {
      fontFamily: { sans: ['Inter', 'system-ui', 'sans-serif'], mono: ['Geist Mono', 'monospace'] },
      colors: {
        background: 'rgb(var(--bg) / <alpha-value>)',
        surface: 'rgb(var(--surface) / <alpha-value>)',
        'surface-elevated': 'rgb(var(--surface-elevated) / <alpha-value>)',
        'surface-muted': 'rgb(var(--surface-muted) / <alpha-value>)',
        sidebar: 'rgb(var(--sidebar) / <alpha-value>)',
        border: 'rgb(var(--border) / <alpha-value>)',
        'border-strong': 'rgb(var(--border-strong) / <alpha-value>)',
        content: 'rgb(var(--text) / <alpha-value>)',
        'content-muted': 'rgb(var(--text-muted) / <alpha-value>)',
        'content-subtle': 'rgb(var(--text-subtle) / <alpha-value>)',
        primary: 'rgb(var(--accent) / <alpha-value>)',
        'primary-soft': 'rgb(var(--accent-soft) / <alpha-value>)',
        'primary-contrast': 'rgb(var(--accent-contrast) / <alpha-value>)',
        overlay: 'rgb(var(--overlay) / <alpha-value>)',
      },
      borderRadius: { card: '1rem', bento: '1.25rem', pill: '9999px' },
      boxShadow: {
        diffuse: '0 1px 3px 0 rgb(var(--shadow) / 0.04), 0 6px 16px -4px rgb(var(--shadow) / 0.08)',
        'diffuse-lg': '0 4px 8px 0 rgb(var(--shadow) / 0.06), 0 12px 32px -8px rgb(var(--shadow) / 0.12)',
      },
      transitionTimingFunction: { spring: 'cubic-bezier(0.22, 1, 0.36, 1)' },
      keyframes: { shimmer: { '100%': { transform: 'translateX(100%)' } } },
      animation: { shimmer: 'shimmer 1.5s ease-in-out infinite' },
    },
  },
  plugins: [],
}
