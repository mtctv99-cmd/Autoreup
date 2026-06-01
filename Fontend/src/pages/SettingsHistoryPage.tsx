import React, { useState } from 'react';
import { SkeletonTable } from '../components/ui';
import { RefreshCw, RotateCcw } from '../components/icons';
import { getSettingsHistory, rollbackSettings, toVietnamTime } from '../lib/api';
import { useInvalidateQuery, useQuery } from '../lib/query';
import ConfirmDialog from '../components/ConfirmDialog';

type HistoryEntry = {
  version_id: string;
  activated_at: number;
  actor: string;
  reason: string;
};

export const SettingsHistoryPage: React.FC = () => {
  const [rollbackTarget, setRollbackTarget] = useState<string | null>(null);
  const [rollbackBusy, setRollbackBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<string | null>(null);
  const invalidateQuery = useInvalidateQuery();

  const historyQuery = useQuery<HistoryEntry[]>(
    'settings:history',
    async () => {
      const data = await getSettingsHistory();
      const entries = (data as { items?: HistoryEntry[] }).items || [];
      return entries;
    },
    { staleTime: 10_000 }
  );

  const entries = historyQuery.data || [];
  const loading = historyQuery.isLoading;

  const handleRollback = async () => {
    if (!rollbackTarget) return;
    setRollbackBusy(true);
    setActionError(null);
    try {
      await rollbackSettings(rollbackTarget);
      setActionMessage('Settings rolled back successfully.');
      setRollbackTarget(null);
      invalidateQuery('settings:history');
      await historyQuery.refetch();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to rollback settings');
    } finally {
      setRollbackBusy(false);
    }
  };

  return (
    <div className="space-y-6">
      <ConfirmDialog
        open={!!rollbackTarget}
        title="Rollback Settings"
        description="Are you sure you want to roll back to this version? This will revert all settings changes made after this version."
        confirmLabel="Rollback"
        cancelLabel="Cancel"
        tone="default"
        busy={rollbackBusy}
        onConfirm={() => void handleRollback()}
        onCancel={() => setRollbackTarget(null)}
      />

      <div className="flex justify-end">
        <button
          type="button"
          onClick={() => void historyQuery.refetch()}
          className="flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-medium text-content transition-all hover:bg-surface-muted"
        >
          <RefreshCw size={15} />
          Refresh
        </button>
      </div>

      {actionError ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {actionError}
        </div>
      ) : null}

      {actionMessage ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
          {actionMessage}
        </div>
      ) : null}

      {loading ? (
        <SkeletonTable rows={6} cols={5} />
      ) : (
        <div className="card overflow-hidden p-0">
          <div className="w-full overflow-x-auto">
            <table className="w-full min-w-[640px] border-collapse text-left">
              <thead>
                <tr className="bg-surface-muted">
                  <th className="border-b border-border px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                    Version
                  </th>
                  <th className="border-b border-border px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                    Timestamp
                  </th>
                  <th className="border-b border-border px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                    Actor
                  </th>
                  <th className="border-b border-border px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                    Reason
                  </th>
                  <th className="border-b border-border px-5 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
                    Actions
                  </th>
                </tr>
              </thead>
              <tbody className="bg-surface">
                {entries.map((entry, index) => (
                  <tr
                    key={entry.version_id || index}
                    className="group border-b border-border transition-colors last:border-0 hover:bg-primary/5"
                  >
                    <td className="font-mono px-5 py-3.5 text-xs text-content-muted">
                      {entry.version_id || '—'}
                    </td>
                    <td className="px-5 py-3.5 text-sm text-content-muted">
                      {toVietnamTime(new Date(entry.activated_at * 1000).toISOString())}
                    </td>
                    <td className="px-5 py-3.5 text-sm text-content-muted">
                      {entry.actor || '—'}
                    </td>
                    <td className="max-w-[300px] truncate px-5 py-3.5 text-sm text-content-muted">
                      {entry.reason || '—'}
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      <button
                        type="button"
                        onClick={() => setRollbackTarget(entry.version_id || null)}
                        disabled={!entry.version_id}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-semibold text-content transition-colors hover:bg-surface-muted disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        <RotateCcw size={14} />
                        Rollback
                      </button>
                    </td>
                  </tr>
                ))}
                {entries.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-5 py-10 text-center text-sm text-content-subtle">
                      No settings history found.
                    </td>
                  </tr>
                ) : null}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
};
