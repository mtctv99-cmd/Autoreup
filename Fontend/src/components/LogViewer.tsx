import React, { useState, useEffect, useCallback, useRef } from 'react';
import {
  Search, Filter, Trash2, RefreshCw, ChevronDown, ChevronUp,
  AlertCircle, AlertTriangle, Info, Bug
} from './icons';
import { getLogs, getJobLogs, searchLogs, clearLogs, logLevelColor, logLevelLabel } from '../lib/api';
import type { LogEntry, LogQueryParams } from '../lib/api';
import { openRealtimeChannel } from '../lib/realtime';
import ConfirmDialog from './ConfirmDialog';

interface LogViewerProps {
  jobId?: string;
  workerId?: string;
  title?: string;
  maxHeight?: string;
}

const LEVEL_ICONS: Record<string, React.ReactNode> = {
  ERROR: <AlertCircle size={14} className="text-red-500" />,
  WARNING: <AlertTriangle size={14} className="text-amber-500" />,
  INFO: <Info size={14} className="text-sky-500" />,
  DEBUG: <Bug size={14} className="text-content-subtle" />,
  CRITICAL: <AlertCircle size={14} className="text-purple-500" />,
};

export const LogViewer: React.FC<LogViewerProps> = ({
  jobId,
  workerId,
  title = 'System Logs',
  maxHeight = '600px',
}) => {
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [keyword, setKeyword] = useState('');
  const [debouncedKeyword, setDebouncedKeyword] = useState('');
  const [levelFilter, setLevelFilter] = useState<string>('');
  const [showFilters, setShowFilters] = useState(false);
  const [expandedLog, setExpandedLog] = useState<string | null>(null);
  const [autoRefresh, setAutoRefresh] = useState(false);
  const logsEndRef = useRef<HTMLDivElement>(null);
  const autoRefreshRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const [confirmClearOpen, setConfirmClearOpen] = useState(false);

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedKeyword(keyword), 500);
    return () => clearTimeout(timer);
  }, [keyword]);

  const fetchLogs = useCallback(async () => {
    setLoading(true);
    setError(null);
    
    try {
      let fetchedLogs: LogEntry[];
      
      if (jobId) {
        fetchedLogs = await getJobLogs(jobId, 100);
      } else if (debouncedKeyword) {
        fetchedLogs = await searchLogs(debouncedKeyword, 100);
      } else {
        const params: LogQueryParams = { limit: 100 };
        if (workerId) params.worker_id = workerId;
        if (levelFilter) params.level = levelFilter as LogQueryParams['level'];
        fetchedLogs = await getLogs(params);
      }
      
      setLogs(fetchedLogs);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to fetch logs');
    } finally {
      setLoading(false);
    }
  }, [jobId, workerId, debouncedKeyword, levelFilter]);

  // Initial load
  useEffect(() => {
    fetchLogs();
  }, [fetchLogs]);

  // Auto-refresh / realtime
  useEffect(() => {
    if (!autoRefresh) {
      if (autoRefreshRef.current) {
        clearInterval(autoRefreshRef.current);
      }
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
      return;
    }

    if (!jobId && !workerId && !debouncedKeyword && !levelFilter) {
      try {
        const socket = openRealtimeChannel('/ws/logs');
        wsRef.current = socket;
        socket.onmessage = (event) => {
          setLogs((current) => {
            const nextEntry: LogEntry = {
              timestamp: new Date().toISOString(),
              level: 'INFO',
              message: event.data,
            };
            return [nextEntry, ...current].slice(0, 100);
          });
        };
        socket.onerror = () => {
          if (!autoRefreshRef.current) {
            autoRefreshRef.current = setInterval(fetchLogs, 5000);
          }
        };
      } catch {
        autoRefreshRef.current = setInterval(fetchLogs, 5000);
      }
    } else {
      autoRefreshRef.current = setInterval(fetchLogs, 5000);
    }

    return () => {
      if (autoRefreshRef.current) {
        clearInterval(autoRefreshRef.current);
        autoRefreshRef.current = null;
      }
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
    };
  }, [autoRefresh, fetchLogs, jobId, workerId, debouncedKeyword, levelFilter]);

  // Auto-scroll to bottom
  useEffect(() => {
    logsEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [logs]);

  const handleClearLogs = async () => {
    try {
      await clearLogs(true);
      setLogs([]);
      setConfirmClearOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to clear logs');
    }
  };

  const handleSearch = (e: React.FormEvent) => {
    e.preventDefault();
    fetchLogs();
  };

  const formatTimestamp = (ts: string) => {
    try {
      const date = new Date(ts);
      return date.toLocaleTimeString('vi-VN', {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      });
    } catch {
      return ts;
    }
  };

  const filterLogs = logs.filter(log => {
    if (levelFilter && (log.level || '').toUpperCase() !== levelFilter.toUpperCase()) return false;
    if (keyword && !log.message.toLowerCase().includes(keyword.toLowerCase())) return false;
    return true;
  });

  return (
    <div className="bg-surface rounded-xl border border-border shadow-sm overflow-hidden">
      <ConfirmDialog
        open={confirmClearOpen}
        title="Clear all logs"
        description="This will remove all local log entries immediately. This action cannot be undone."
        confirmLabel="Clear logs"
        cancelLabel="Cancel"
        tone="danger"
        onConfirm={() => void handleClearLogs()}
        onCancel={() => setConfirmClearOpen(false)}
      />

      {/* Header */}
      <div className="px-4 py-3 border-b border-border bg-surface-muted">
        <div className="flex items-center justify-between">
          <h3 className="font-semibold text-content">{title}</h3>
          <div className="flex items-center gap-2">
            <button
              onClick={() => setAutoRefresh(!autoRefresh)}
              className={`p-1.5 rounded-lg transition-colors ${
                autoRefresh 
                  ? 'bg-sky-500/15 text-sky-600 dark:text-sky-300' 
                  : 'hover:bg-surface-muted text-content-subtle'
              }`}
              title={autoRefresh ? 'Auto-refresh ON' : 'Auto-refresh OFF'}
            >
              <RefreshCw size={16} className={autoRefresh ? 'animate-spin' : ''} />
            </button>
            <button
              onClick={fetchLogs}
              className="p-1.5 rounded-lg hover:bg-surface-muted text-content-subtle transition-colors"
              title="Refresh logs"
            >
              <RefreshCw size={16} />
            </button>
            <button
              onClick={() => setConfirmClearOpen(true)}
              className="p-1.5 rounded-lg hover:bg-rose-500/10 text-content-subtle hover:text-rose-600 dark:text-rose-300 transition-colors"
              title="Clear all logs"
            >
              <Trash2 size={16} />
            </button>
          </div>
        </div>

        {/* Search Bar */}
        <form onSubmit={handleSearch} className="mt-3 flex gap-2">
          <div className="flex-1 relative">
            <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-content-subtle" />
            <input
              type="text"
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              placeholder="Search logs..."
              className="w-full pl-9 pr-4 py-2 text-sm border border-border rounded-lg focus:ring-2 focus:ring-sky-500 focus:border-transparent"
            />
          </div>
          <button
            type="submit"
            className="px-4 py-2 bg-sky-600 text-white rounded-lg hover:bg-sky-700 transition-colors text-sm font-medium"
          >
            Search
          </button>
        </form>

        {/* Filter Toggle */}
        <button
          onClick={() => setShowFilters(!showFilters)}
          className="mt-2 flex items-center gap-1 text-sm text-content-subtle hover:text-content"
        >
          <Filter size={14} />
          Filters
          {showFilters ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
        </button>

        {/* Filters Panel */}
        {showFilters && (
          <div className="mt-2 p-3 bg-surface border border-border rounded-lg">
            <div className="flex gap-4">
              <div>
                <label className="block text-xs font-medium text-content-subtle mb-1">Level</label>
                <select
                  value={levelFilter}
                  onChange={(e) => setLevelFilter(e.target.value)}
                  className="text-sm border border-border rounded-lg px-3 py-1.5"
                >
                  <option value="">All</option>
                  <option value="ERROR">Error</option>
                  <option value="WARNING">Warning</option>
                  <option value="INFO">Info</option>
                  <option value="DEBUG">Debug</option>
                  <option value="CRITICAL">Critical</option>
                </select>
              </div>
              <div className="flex items-end">
                <button
                  onClick={() => {
                    setLevelFilter('');
                    fetchLogs();
                  }}
                  className="px-3 py-1.5 text-sm text-content-muted hover:bg-surface-muted rounded-lg transition-colors"
                >
                  Clear Filters
                </button>
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Error Message */}
      {error && (
        <div className="px-4 py-2 bg-rose-500/10 border-b border-rose-500/25 text-rose-600 dark:text-rose-300 text-sm">
          {error}
        </div>
      )}

      {/* Log List */}
      <div 
        className="overflow-y-auto bg-zinc-950/95 text-zinc-300"
        style={{ maxHeight }}
      >
        {loading && logs.length === 0 ? (
          <div className="flex items-center justify-center py-8 text-zinc-400">
            <RefreshCw size={20} className="animate-spin mr-2" />
            Loading logs...
          </div>
        ) : filterLogs.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-8 text-zinc-400">
            <Info size={24} className="mb-2" />
            <p>Chưa có log phù hợp filter này.</p>
            {(keyword || levelFilter) ? (
              <button
                type="button"
                onClick={() => {
                  setKeyword('');
                  setLevelFilter('');
                }}
                className="mt-3 rounded-lg border border-zinc-700 px-3 py-1.5 text-xs font-semibold text-zinc-200 hover:bg-zinc-800"
              >
                Clear filters
              </button>
            ) : null}
          </div>
        ) : (
          <div className="font-mono text-xs">
            {filterLogs.map((log, index) => (
              <div
                key={`${log.timestamp}-${index}`}
                className="px-4 py-1.5 border-b border-zinc-800/80 hover:bg-zinc-800/50 transition-colors"
              >
                <div className="flex items-start gap-2">
                  <span className="text-zinc-500 shrink-0">
                    {formatTimestamp(log.timestamp)}
                  </span>
                  <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold shrink-0 ${logLevelColor(log.level)}`}>
                    {logLevelLabel(log.level)}
                  </span>
                  {LEVEL_ICONS[log.level]}
                  <span className="text-zinc-400 shrink-0">
                    {log.worker || log.worker_id?.substring(0, 12) || ''}
                  </span>
                  <span 
                    className="flex-1 text-zinc-200 break-all cursor-pointer"
                    onClick={() => setExpandedLog(expandedLog === `${index}` ? null : `${index}`)}
                  >
                    {expandedLog === `${index}` ? log.message : truncate(log.message, 150)}
                  </span>
                </div>
                {jobId && log.job_id && (
                  <div className="mt-0.5 text-zinc-500">
                    Job: {log.job_id}
                  </div>
                )}
              </div>
            ))}
            <div ref={logsEndRef} />
          </div>
        )}
      </div>

      {/* Footer */}
      <div className="px-4 py-2 border-t border-border bg-surface-muted text-xs text-content-subtle flex justify-between">
        <span>{filterLogs.length} entries</span>
        <span>TTL: 7 days</span>
      </div>
    </div>
  );
};

// Utility function
function truncate(str: string, maxLength: number): string {
  if (str.length <= maxLength) return str;
  return str.substring(0, maxLength) + '...';
}


