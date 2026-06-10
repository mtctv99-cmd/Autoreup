import { memo } from "react";
import { motion } from "framer-motion";
import { cn } from "../../lib/utils";

interface StatusIndicatorProps {
  tone: "live" | "error" | "idle" | "warning";
  pulse?: boolean;
  size?: number;
  className?: string;
}

const toneStyles: Record<StatusIndicatorProps["tone"], string> = {
  live: "bg-emerald-400 shadow-emerald-400/50",
  error: "bg-rose-400 shadow-rose-400/50",
  idle: "bg-zinc-400 shadow-zinc-400/30",
  warning: "bg-amber-400 shadow-amber-400/50",
};

const StatusIndicator = memo(function StatusIndicator({
  tone,
  pulse = false,
  size = 8,
  className,
}: StatusIndicatorProps) {
  const dot = (
    <span
      className={cn(
        "inline-block rounded-full shadow-lg",
        toneStyles[tone],
        className,
      )}
      style={{ width: size, height: size }}
    />
  );

  if (!pulse) return dot;

  return (
    <span className="relative inline-flex">
      {dot}
      <motion.span
        className={cn(
          "absolute inset-0 rounded-full",
          toneStyles[tone],
        )}
        style={{ width: size, height: size }}
        animate={{ scale: [1, 1.4] }}
        transition={{ repeat: Infinity, duration: 1.2, ease: "easeOut" }}
      />
    </span>
  );
});

export { StatusIndicator };
export type { StatusIndicatorProps };
