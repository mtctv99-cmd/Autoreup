import { useState, useCallback } from "react";
import { Search } from "../lib/icons";
import { SkeletonText } from "./ui/Skeleton";
import { EmptyState } from "./ui/EmptyState";
import { cn } from "../lib/utils";
import type { LogEntry } from "../lib/types";

interface LogViewerProps {
  logs: LogEntry[];
  onSearch?: (query: string) => void;
  onFilterLevel?: (level: string | null) => void;
  loading?: boolean;
}

const LEVELS = ["ALL", "INFO", "WARN", "ERROR", "DEBUG", "CRITICAL"] as const;

const levelBadgeClass: Record<string, string> = {
  INFO: "bg-sky-100 text-sky-700 dark:bg-sky-950/40 dark:text-sky-400",
  WARN: "bg-amber-100 text-amber-700 dark:bg-amber-950/40 dark:text-amber-400",
  ERROR: "bg-rose-100 text-rose-700 dark:bg-rose-950/40 dark:text-rose-400",
  DEBUG: "bg-zinc-100 text-zinc-600 dark:bg-zinc-900/40 dark:text-zinc-400",
  CRITICAL: "bg-fuchsia-100 text-fuchsia-700 dark:bg-fuchsia-950/40 dark:text-fuchsia-400",
};

function LogViewer({ logs, onSearch, onFilterLevel, loading = false }: LogViewerProps) {
  const [activeLevel, setActiveLevel] = useState<string | null>(null);
  const [searchValue, setSearchValue] = useState("");

  const handleLevelClick = useCallback(
    (level: string) => {
      const next = level === activeLevel || level === "ALL" ? null : level;
      setActiveLevel(next);
      onFilterLevel?.(next);
    },
    [activeLevel, onFilterLevel],
  );

  const handleSearchChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const val = e.target.value;
      setSearchValue(val);
      onSearch?.(val);
    },
    [onSearch],
  );

  return (
    <div className="flex flex-col gap-3">
      {/* Search + filter toolbar */}
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[160px]">
          <Search
            size={14}
            className="absolute left-3 top-1/2 -translate-y-1/2 text-content-subtle pointer-events-none"
          />
          <input
            type="text"
            placeholder="Search logs..."
            value={searchValue}
            onChange={handleSearchChange}
            className="w-full rounded-lg border border-border bg-surface py-1.5 pl-9 pr-3 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-1 focus:ring-primary/20"
          />
        </div>

        <div className="flex gap-1">
          {LEVELS.map((level) => {
            const isActive =
              level === "ALL" ? activeLevel === null : activeLevel === level;
            return (
              <button
                key={level}
                onClick={() => handleLevelClick(level)}
                className={cn(
                  "rounded-md px-2 py-1 text-[10px] font-semibold uppercase tracking-wider transition-colors",
                  isActive
                    ? "bg-primary text-primary-contrast"
                    : "bg-surface-muted text-content-muted hover:bg-surface-hover",
                )}
              >
                {level}
              </button>
            );
          })}
        </div>
      </div>

      {/* Content */}
      {loading ? (
        <SkeletonText lines={6} className="py-2" />
      ) : logs.length === 0 ? (
        <EmptyState
          title="No logs"
          description="No log entries match your current filters."
        />
      ) : (
        <div className="flex flex-col gap-1">
          {logs.map((entry, idx) => (
            <div
              key={`${entry.timestamp}-${idx}`}
              className="flex items-start gap-2 rounded-lg px-3 py-1.5 transition-colors hover:bg-surface-muted/60"
            >
              <span className="shrink-0 font-mono text-[11px] leading-5 text-content-subtle tabular-nums">
                {entry.timestamp}
              </span>
              <span
                className={cn(
                  "shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase leading-none",
                  levelBadgeClass[entry.level] ??
                    "bg-zinc-100 text-zinc-600 dark:bg-zinc-900/40 dark:text-zinc-400",
                )}
              >
                {entry.level}
              </span>
              <span className="text-sm leading-5 text-content break-words min-w-0">
                {entry.message}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export { LogViewer };
export type { LogViewerProps };
