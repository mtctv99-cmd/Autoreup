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
  const abortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);

  /* Filters */
  const [filterLevel, setFilterLevel] = useState("all");
  const [searchText, setSearchText] = useState("");

  /* Pause */
  const [paused, setPaused] = useState(false);

  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);

  const fetchLogsData = useCallback(async () => {
    // Abort any in-flight request
    if (abortRef.current) abortRef.current.abort();
    abortRef.current = new AbortController();

    try {
      setError(null);
      const data = await getLogs({ limit: 200 });
      if (!mountedRef.current) return;
      setLogs(data as LogEntry[]);
    } catch (e) {
      if (!mountedRef.current || (e as any)?.name === 'AbortError') return;
      setError(e instanceof Error ? e.message : "Failed to fetch logs");
    } finally {
      if (mountedRef.current) setLoading(false);
    }
  }, []);

  // Recursive setTimeout: next fetch starts only after current completes
  const scheduleNext = useCallback(() => {
    if (mountedRef.current && !paused) {
      timerRef.current = setTimeout(async () => {
        await fetchLogsData();
        scheduleNext();
      }, 10_000);
    }
  }, [fetchLogsData, paused]);

  useEffect(() => {
    if (paused) return;
    fetchLogsData();
    scheduleNext();
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
      if (abortRef.current) abortRef.current.abort();
    };
  }, [fetchLogsData, paused, scheduleNext]);

  // Preserve scroll position on data update
  useEffect(() => {
    if (containerRef.current && !loading) {
      // Only auto-scroll to bottom if user was already near bottom
      const el = containerRef.current;
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 200;
      if (nearBottom) {
        requestAnimationFrame(() => { el.scrollTop = el.scrollHeight; });
      }
    }
  }, [logs, loading]);

  if (loading && logs.length === 0) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-40 animate-pulse rounded bg-surface-muted" />
        <SkeletonPanel lines={10} />
      </motion.div>
    );
  }

  const filteredLogs = logs.filter((l) =>
    (filterLevel === "all" || l.level === filterLevel) &&
    (searchText === "" || l.message.toLowerCase().includes(searchText.toLowerCase()))
  );

  return (
    <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} className="space-y-5">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <h1 className="text-lg font-semibold text-content flex items-center gap-2">
          <NoteBlank weight="bold" className="h-5 w-5 text-content-subtle" />
          System Logs
        </h1>
        <div className="flex gap-2 items-center flex-wrap">
          <Button size="sm" variant="ghost" onClick={() => setPaused((p) => !p)}>
            {paused ? "▶ Resume" : "⏸ Pause"}
          </Button>
          {paused && <span className="text-[10px] text-amber-500 font-medium">Paused</span>}
          <span className="text-[10px] text-content-subtle hidden sm:inline">Auto-refresh every 10s</span>
          <Button size="sm" variant="ghost" onClick={fetchLogsData}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap gap-3">
        <select value={filterLevel} onChange={(e) => setFilterLevel(e.target.value)}
          className="rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20">
          <option value="all">All Levels</option>
          <option value="error">Error</option>
          <option value="warning">Warning</option>
          <option value="info">Info</option>
        </select>
        <input type="text" value={searchText} onChange={(e) => setSearchText(e.target.value)}
          placeholder="Search log messages…"
          className="flex-1 min-w-[200px] rounded-lg border border-border bg-surface px-3 py-2 text-xs text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20" />
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          <AlertCircle weight="bold" className="h-4 w-4 shrink-0" />
          {error}
        </div>
      )}

      {logs.length === 0 ? (
        <EmptyState icon={NoteBlank} title="No logs found" description="System is quiet." />
      ) : filteredLogs.length === 0 ? (
        <EmptyState icon={NoteBlank} title="No matching logs" description="Try changing filters." />
      ) : (
        <Card className="p-0 overflow-hidden font-mono text-xs">
          <div ref={containerRef} className="divide-y divide-border max-h-[70vh] overflow-y-auto">
            {filteredLogs.map((log) => (
              <div key={`${log.timestamp}-${log.message?.slice(0, 40)}`} className="flex flex-col sm:flex-row sm:items-start gap-2 sm:gap-4 p-3 hover:bg-surface-muted/30 transition-colors">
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
