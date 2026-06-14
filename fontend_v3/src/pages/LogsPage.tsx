import { useState, useEffect, useCallback, useRef } from "react";
import { motion } from "framer-motion";
import { Card, Button, Badge, SkeletonPanel, EmptyState } from "../components/ui";
import { RefreshCw, AlertCircle, NoteBlank } from "../lib/icons";
import { getLogs, toVietnamTime } from "../lib/api";
import type { LogEntry } from "../lib/types";

function LogsPage() {
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const intervalRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const fetchLogsData = useCallback(async () => {
    try {
      setError(null);
      const data = await getLogs({ limit: 200 });
      setLogs(data as LogEntry[]);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to fetch logs");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchLogsData();
    intervalRef.current = setInterval(fetchLogsData, 10_000);
    return () => {
      if (intervalRef.current) clearInterval(intervalRef.current);
    };
  }, [fetchLogsData]);

  if (loading && logs.length === 0) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-40 animate-pulse rounded bg-surface-muted" />
        <SkeletonPanel lines={10} />
      </motion.div>
    );
  }

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} className="space-y-5">
      <div className="flex items-center justify-between">
        <h1 className="text-lg font-semibold text-content flex items-center gap-2">
          <NoteBlank weight="bold" className="h-5 w-5 text-content-subtle" />
          System Logs
        </h1>
        <div className="flex gap-2 items-center">
          <span className="text-[10px] text-content-subtle hidden sm:inline">Auto-refresh every 10s</span>
          <Button size="sm" variant="ghost" onClick={fetchLogsData}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </div>
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          <AlertCircle weight="bold" className="h-4 w-4 shrink-0" />
          {error}
        </div>
      )}

      {logs.length === 0 ? (
        <EmptyState icon={NoteBlank} title="No logs found" description="System is quiet." />
      ) : (
        <Card className="p-0 overflow-hidden font-mono text-xs">
          <div className="divide-y divide-border">
            {logs.map((log, i) => (
              <div key={i} className="flex flex-col sm:flex-row sm:items-start gap-2 sm:gap-4 p-3 hover:bg-surface-muted/30 transition-colors">
                <div className="shrink-0 flex items-center gap-3 sm:w-48">
                  <span className="text-content-subtle whitespace-nowrap">
                    {log.timestamp ? toVietnamTime(log.timestamp) : "Unknown time"}
                  </span>
                  <Badge status={log.level} />
                </div>
                <div className="text-content-muted break-all">
                  {log.message}
                </div>
              </div>
            ))}
          </div>
        </Card>
      )}
    </motion.div>
  );
}

export { LogsPage };
