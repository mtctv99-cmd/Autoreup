import { useState, useEffect, useCallback } from 'react';
import { Button, SkeletonTable, EmptyState } from '../components/ui';
import { Clock, RefreshCcw, RefreshCw } from '../lib/icons';
import { toVietnamTime } from '../lib/api';

interface HistoryEntry {
  version_id: string;
  timestamp: string;
  actor: string;
  reason: string;
}

interface HistoryResponse {
  success: boolean;
  data?: { items?: HistoryEntry[] };
}

function getHistory(): Promise<HistoryEntry[]> {
  return fetch('/api/v2/settings/history').then(r => {
    if (!r.ok) throw new Error('Failed to fetch settings history');
    return r.json() as Promise<HistoryResponse>;
  }).then(json => json.data?.items || []);
}

function rollback(versionId: string): Promise<void> {
  return fetch('/api/v2/settings/rollback', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target_version_id: versionId }),
  }).then(r => {
    if (!r.ok) throw new Error('Rollback failed');
  });
}

export function SettingsHistoryPage() {
  const [entries, setEntries] = useState<HistoryEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [rollingBack, setRollingBack] = useState(false);

  const fetchHistory = useCallback(() => {
    setLoading(true);
    setError(null);
    getHistory()
      .then(data => { setEntries(data); setLoading(false); })
      .catch(err => { setError(err.message); setLoading(false); });
  }, []);

  useEffect(() => { fetchHistory(); }, [fetchHistory]);

  const handleRollback = async (versionId: string) => {
    setRollingBack(true);
    try {
      await rollback(versionId);
      setConfirmId(null);
      await fetchHistory();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRollingBack(false);
    }
  };

  if (loading) return <SkeletonTable rows={5} />;
  if (error) return <EmptyState icon={Clock} title="Error" description={error} />;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <Clock className="h-6 w-6" />
          <h1 className="text-2xl font-bold">Settings History</h1>
        </div>
        <Button variant="secondary" size="sm" onClick={fetchHistory}>
          <RefreshCw className="h-4 w-4 mr-1" /> Refresh
        </Button>
      </div>

      {entries.length === 0 ? (
        <EmptyState icon={Clock} title="No history" description="No settings changes have been recorded yet." />
      ) : (
        <div className="border rounded-lg overflow-hidden">
          <table className="w-full">
            <thead className="bg-muted/50">
              <tr>
                <th className="px-4 py-2 text-left">Version ID</th>
                <th className="px-4 py-2 text-left">Timestamp</th>
                <th className="px-4 py-2 text-left">Actor</th>
                <th className="px-4 py-2 text-left">Reason</th>
                <th className="px-4 py-2 text-left w-20">Actions</th>
              </tr>
            </thead>
            <tbody>
              {entries.map(entry => (
                <tr key={entry.version_id} className="border-t hover:bg-muted/30">
                  <td className="px-4 py-2 font-mono text-sm">{entry.version_id.slice(0, 8)}</td>
                  <td className="px-4 py-2 text-sm">{toVietnamTime(entry.timestamp)}</td>
                  <td className="px-4 py-2 text-sm">{entry.actor || '-'}</td>
                  <td className="px-4 py-2 text-sm text-muted-foreground">{entry.reason || '-'}</td>
                  <td className="px-4 py-2">
                    {confirmId === entry.version_id ? (
                      <div className="flex gap-1">
                        <Button size="sm" variant="danger" onClick={() => handleRollback(entry.version_id)} disabled={rollingBack}>
                          Confirm
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => setConfirmId(null)}>
                          Cancel
                        </Button>
                      </div>
                    ) : (
                      <Button size="sm" variant="ghost" onClick={() => setConfirmId(entry.version_id)}>
                        <RefreshCcw className="h-3 w-3 mr-1" /> Rollback
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
