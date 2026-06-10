import { motion } from "framer-motion";
import { StatusIndicator } from "./ui/StatusIndicator";

interface WorkerProgressItem {
  name: string;
  running: number;
  expected: number;
  queue_size: number;
  processed: number;
  active_instances?: number;
}

interface WorkerProgressProps {
  workers: WorkerProgressItem[];
}

function WorkerProgress({ workers }: WorkerProgressProps) {
  return (
    <div className="flex flex-col gap-3">
      {workers.map((w) => {
        const pct =
          w.expected > 0
            ? Math.min(Math.round((w.running / w.expected) * 100), 100)
            : 0;

        const isIdle = w.running === 0;

        return (
          <div key={w.name} className="rounded-card border border-border bg-surface p-4">
            {/* Name + instance dots */}
            <div className="mb-2 flex items-center justify-between">
              <span className="text-xs font-semibold text-content">{w.name}</span>
              {w.active_instances != null && (
                <div className="flex items-center gap-1.5">
                  {Array.from({ length: Math.min(w.active_instances, 8) }).map(
                    (_, i) => (
                      <StatusIndicator
                        key={i}
                        tone={i < w.running ? "live" : "idle"}
                        size={6}
                      />
                    ),
                  )}
                  {w.active_instances > 8 && (
                    <span className="text-[10px] text-content-subtle">
                      +{w.active_instances - 8}
                    </span>
                  )}
                </div>
              )}
            </div>

            {/* Progress bar container */}
            <div className="relative mb-2 h-2 w-full overflow-hidden rounded-full bg-surface-muted">
              {isIdle ? (
                /* Idle: grey empty bar */
                <div className="h-full w-full rounded-full bg-zinc-200 dark:bg-zinc-800" />
              ) : (
                <motion.div
                  className="h-full rounded-full bg-emerald-500"
                  initial={{ width: 0 }}
                  animate={{ width: `${pct}%` }}
                  transition={{ duration: 0.6, ease: "easeOut" }}
                />
              )}
            </div>

            {/* Stats pills */}
            <div className="flex flex-wrap items-center gap-2">
              {isIdle ? (
                <span className="rounded-md bg-zinc-100 px-2 py-0.5 text-[10px] font-medium text-zinc-500 dark:bg-zinc-900/40 dark:text-zinc-400">
                  Idle
                </span>
              ) : (
                <>
                  <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-[10px] font-medium text-emerald-600 dark:bg-emerald-950/40 dark:text-emerald-400">
                    {w.running} / {w.expected}
                  </span>
                  <span className="rounded-md bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:bg-amber-950/40 dark:text-amber-400">
                    queue {w.queue_size}
                  </span>
                </>
              )}
              <span className="rounded-md bg-surface-muted px-2 py-0.5 text-[10px] font-medium text-content-muted">
                {w.processed} processed
              </span>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export { WorkerProgress };
export type { WorkerProgressProps, WorkerProgressItem };
