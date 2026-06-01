import { cn } from '../../lib/utils';

type Tone = 'live' | 'busy' | 'idle' | 'error' | 'muted';

const toneColor: Record<Tone, string> = {
  live: 'bg-emerald-500',
  busy: 'bg-primary',
  idle: 'bg-sky-500',
  error: 'bg-rose-500',
  muted: 'bg-content-subtle',
};

/*
  Breathing status indicator. The perpetual pulse is pure CSS (animate-breathe)
  so it stays cheap and isolated — no React re-render churn.
*/
export function StatusDot({ tone = 'muted', pulse = false, className }: { tone?: Tone; pulse?: boolean; className?: string }) {
  return (
    <span className={cn('relative inline-flex h-2.5 w-2.5 shrink-0', className)}>
      {pulse ? (
        <span className={cn('absolute inline-flex h-full w-full rounded-full opacity-60 animate-breathe', toneColor[tone])} />
      ) : null}
      <span className={cn('relative inline-flex h-2.5 w-2.5 rounded-full', toneColor[tone])} />
    </span>
  );
}
