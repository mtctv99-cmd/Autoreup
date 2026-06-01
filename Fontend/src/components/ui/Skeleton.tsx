import { cn } from '../../lib/utils';

/*
  Skeleton loader that matches layout sizes (no generic spinners).
  Uses a shimmer sweep over a muted surface block.
*/
export function Skeleton({ className }: { className?: string }) {
  return (
    <div
      className={cn(
        'relative overflow-hidden rounded-lg bg-surface-muted',
        'after:absolute after:inset-0 after:-translate-x-full after:animate-shimmer',
        'after:bg-gradient-to-r after:from-transparent after:via-white/10 after:to-transparent',
        className,
      )}
      aria-hidden
    />
  );
}

export function SkeletonText({ lines = 3, className }: { lines?: number; className?: string }) {
  return (
    <div className={cn('space-y-2', className)}>
      {Array.from({ length: lines }).map((_, index) => (
        <Skeleton
          key={index}
          className={cn('h-3.5', index === lines - 1 ? 'w-2/3' : 'w-full')}
        />
      ))}
    </div>
  );
}

/* Table-shaped skeleton: header row + body rows. */
export function SkeletonTable({ rows = 6, cols = 4 }: { rows?: number; cols?: number }) {
  return (
    <div className="card overflow-hidden p-0" aria-hidden>
      <div className="flex items-center gap-4 border-b border-border bg-surface-muted px-4 py-3">
        {Array.from({ length: cols }).map((_, index) => (
          <Skeleton key={index} className="h-3 flex-1" />
        ))}
      </div>
      <div className="divide-y divide-border">
        {Array.from({ length: rows }).map((_, rowIndex) => (
          <div key={rowIndex} className="flex items-center gap-4 px-4 py-3.5">
            {Array.from({ length: cols }).map((_, colIndex) => (
              <Skeleton key={colIndex} className={cn('h-3.5 flex-1', colIndex === 0 ? 'max-w-[30%]' : '')} />
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}

/* Stack of card-shaped skeletons for list/grid loading. */
export function SkeletonCards({ count = 3, className }: { count?: number; className?: string }) {
  return (
    <div className={cn('grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3', className)} aria-hidden>
      {Array.from({ length: count }).map((_, index) => (
        <div key={index} className="card space-y-3">
          <div className="flex items-center gap-3">
            <Skeleton className="h-9 w-9 rounded-xl" />
            <Skeleton className="h-3.5 w-1/2" />
          </div>
          <SkeletonText lines={3} />
        </div>
      ))}
    </div>
  );
}

/* Generic vertical block of stacked lines inside a card. */
export function SkeletonPanel({ lines = 5 }: { lines?: number }) {
  return (
    <div className="card space-y-3" aria-hidden>
      <Skeleton className="h-4 w-1/3" />
      <SkeletonText lines={lines} />
    </div>
  );
}
