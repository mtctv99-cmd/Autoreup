import React from 'react';
import { LogViewer } from '../components/LogViewer';

export const LogsPage: React.FC = () => {
  return (
    <div className="space-y-6">
      <div>
        <h1 className="heading-1">System Logs</h1>
        <p className="mt-1 text-sm text-slate-500">
          Theo dõi runtime log của API và worker. Tự động làm mới mỗi 5 giây khi bật auto-refresh.
        </p>
      </div>

      <LogViewer
        title="Runtime Logs"
        maxHeight="calc(100vh - 200px)"
      />
    </div>
  );
};
