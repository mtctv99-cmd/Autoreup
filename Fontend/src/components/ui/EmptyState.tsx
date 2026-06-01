import type { Icon } from '../icons';
import { cn } from '../../lib/utils';

/*
  Composed empty state that tells the user how to populate data.
*/
export function EmptyState({
  icon: IconCmp,
  title,
  description,
  action,
  className,
}: {
  icon?: Icon;
  title: string;
  description?: string;
  action?: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn('flex flex-col items-center justify-center gap-3 rounded-card border border-dashed border-border px-6 py-12 text-center', className)}>
      {IconCmp ? (
        <span className="flex h-11 w-11 items-center justify-center rounded-2xl bg-surface-muted text-content-subtle">
          <IconCmp size={22} />
        </span>
      ) : null}
      <div className="space-y-1">
        <p className="text-sm font-semibold text-content">{title}</p>
        {description ? <p className="mx-auto max-w-sm text-xs leading-relaxed text-content-subtle">{description}</p> : null}
      </div>
      {action}
    </div>
  );
}
