import React, { useState } from 'react';
import { LoaderCircle, RefreshCw, RotateCcw } from 'lucide-react';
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

      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="heading-1">Settings History</h1>
          <p className="mt-1 text-sm text-slate-500">View and rollback settings changes.</p>
        </div>
        <button
          type="button"
          onClick={() => void historyQuery.refetch()}
          className="flex items-center gap-2 self-start rounded-lg border border-slate-200 bg-white px-4 py-2 text-sm font-medium text-slate-700 shadow-sm transition-all hover:bg-slate-50"
        >
          <RefreshCw size={16} />
          Refresh
        </button>
      </div>

      {actionError ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {actionError}
        </div>
      ) : null}

      {actionMessage ? (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
          {actionMessage}
        </div>
      ) : null}

      {loading ? (
        <div className="card flex items-center justify-center py-12 text-sm text-slate-500">
          <LoaderCircle size={18} className="mr-2 animate-spin" />
          Loading history...
        </div>
      ) : (
        <div className="card overflow-hidden p-0">
          <div className="w-full overflow-x-auto">
            <table className="w-full min-w-[640px] border-collapse text-left">
              <thead>
                <tr className="bg-slate-50/50">
                  <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Version
                  </th>
                  <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Timestamp
                  </th>
                  <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Actor
                  </th>
                  <th className="border-b border-slate-200 px-5 py-3 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Reason
                  </th>
                  <th className="border-b border-slate-200 px-5 py-3 text-right text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                    Actions
                  </th>
                </tr>
              </thead>
              <tbody className="bg-white">
                {entries.map((entry, index) => (
                  <tr
                    key={entry.version_id || index}
                    className="group border-b border-slate-100 transition-colors last:border-0 hover:bg-primary/5"
                  >
                    <td className="font-mono px-5 py-3.5 text-xs text-slate-600">
                      {entry.version_id || '—'}
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-600">
                      {toVietnamTime(new Date(entry.activated_at * 1000).toISOString())}
                    </td>
                    <td className="px-5 py-3.5 text-sm text-slate-600">
                      {entry.actor || '—'}
                    </td>
                    <td className="max-w-[300px] truncate px-5 py-3.5 text-sm text-slate-600">
                      {entry.reason || '—'}
                    </td>
                    <td className="px-5 py-3.5 text-right">
                      <button
                        type="button"
                        onClick={() => setRollbackTarget(entry.version_id || null)}
                        disabled={!entry.version_id}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 transition-colors hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        <RotateCcw size={14} />
                        Rollback
                      </button>
                    </td>
                  </tr>
                ))}
                {entries.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="px-5 py-10 text-center text-sm text-slate-500">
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
