import { type ReactNode } from "react";
import { cn } from "../../lib/utils";

interface EmptyStateProps {
  icon?: React.ComponentType<{ size?: number; className?: string }>;
  title: string;
  description?: string;
  action?: ReactNode;
  className?: string;
}

function EmptyState({
  icon: Icon,
  title,
  description,
  action,
  className,
}: EmptyStateProps) {
  return (
    <div
      className={cn(
        "flex flex-col items-center justify-center gap-3 rounded-card border border-dashed border-border/80 bg-surface/60 px-6 py-12 text-center backdrop-blur",
        className,
      )}
    >
      {Icon && (
        <div className="rounded-2xl bg-surface-muted p-3">
          <Icon size={22} className="text-content-subtle" />
        </div>
      )}
      <p className="text-sm font-semibold text-content">{title}</p>
      {description && (
        <p className="max-w-sm text-xs leading-relaxed text-content-subtle">{description}</p>
      )}
      {action && <div className="mt-1">{action}</div>}
    </div>
  );
}

export { EmptyState };
export type { EmptyStateProps };
