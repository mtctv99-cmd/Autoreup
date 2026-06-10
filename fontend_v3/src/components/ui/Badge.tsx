import { cn } from "../../lib/utils";
import { statusClassName } from "../../lib/api";

interface BadgeProps {
  status: string;
  size?: "sm" | "md";
  className?: string;
}

function Badge({ status, size = "sm", className }: BadgeProps) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded border px-2 py-0.5",
        size === "sm"
          ? "text-[10px] font-semibold uppercase tracking-wider"
          : "text-xs font-medium",
        statusClassName(status),
        className,
      )}
    >
      {status}
    </span>
  );
}

export { Badge };
export type { BadgeProps };
