import React from 'react';
import { Activity, CheckCircle2, Loader2, XCircle } from 'lucide-react';

type WorkerInstance = {
  worker_id: string;
  status: string;
  current_job?: string;
  heartbeat_age?: number | null;
  liveness: string;
};

type WorkerData = {
  name: string;
  status: string;
  activity_status: string;
  running: number;
  expected: number;
  queue_size: number;
  processed: number;
  instances_detail: WorkerInstance[];
};

type WorkerProgressProps = {
  workers: WorkerData[];
};

const getStatusIcon = (status: string, activityStatus: string) => {
  if (status === 'stopped' || status === 'stale') {
    return <XCircle size={14} className="shrink-0 text-slate-400" />;
  }
  if (status === 'error') {
    return <XCircle size={14} className="shrink-0 text-rose-500" />;
  }
  if (activityStatus === 'busy') {
    return <Loader2 size={14} className="shrink-0 animate-spin text-blue-500" />;
  }
  if (activityStatus === 'idle') {
    return <CheckCircle2 size={14} className="shrink-0 text-emerald-500" />;
  }
  return <Activity size={14} className="shrink-0 text-slate-400" />;
};

const getStatusColor = (status: string, activityStatus: string) => {
  if (status === 'stopped' || status === 'stale') {
    return 'bg-slate-100 border-slate-200';
  }
  if (status === 'error') {
    return 'bg-rose-50 border-rose-200';
  }
  if (activityStatus === 'busy') {
    return 'bg-blue-50 border-blue-200';
  }
  if (activityStatus === 'idle') {
    return 'bg-emerald-50 border-emerald-200';
  }
  return 'bg-slate-50 border-slate-200';
};

export const WorkerProgress: React.FC<WorkerProgressProps> = ({ workers }) => {
  // Show all workers (running, stopped, stale)
  const runningWorkers = workers.filter((w) => w.status === 'running');
  const busyWorkers = runningWorkers.filter(
    (w) => w.queue_size > 0 || w.activity_status === 'busy'
  );

  if (workers.length === 0) {
    return (
      <div className="card h-fit w-full overflow-hidden p-0">
        <div className="border-b border-slate-100 bg-white px-3 py-2">
          <h2 className="flex items-center gap-1.5 text-sm font-semibold text-slate-800">
            <Activity size={15} className="shrink-0 text-blue-600" />
            Worker Status
          </h2>
        </div>
        <div className="px-3 py-4 text-center text-xs text-slate-500">
          Không có worker nào
        </div>
      </div>
    );
  }

  return (
    <div className="card h-fit w-full overflow-hidden p-0">
      <div className="border-b border-slate-100 bg-white px-3 py-2">
        <h2 className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-sm font-semibold leading-tight text-slate-800">
          <Activity size={15} className="shrink-0 text-blue-600" />
          <span>
            Worker Status ({runningWorkers.length}/{workers.length} running, {busyWorkers.length} busy)
          </span>
        </h2>
      </div>
      <div className="max-h-[min(70vh,560px)] divide-y divide-slate-100 overflow-y-auto bg-white">
        {workers.map((worker) => {
          const busyInstances = worker.instances_detail.filter(
            (inst) => inst.status === 'busy' && inst.liveness === 'running'
          ).length;
          const totalInstances = worker.running;
          const total = worker.processed + worker.queue_size;
          const progressPercent =
            total > 0
              ? Math.min(100, Math.round((worker.processed / total) * 100))
              : 0;

          return (
            <div
              key={worker.name}
              className={`border-l-4 p-2 transition-colors ${getStatusColor(worker.status, worker.activity_status)}`}
            >
              <div className="mb-1 flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-1.5">
                  {getStatusIcon(worker.status, worker.activity_status)}
                  <span className="truncate text-xs font-semibold text-slate-800">{worker.name}</span>
                  {totalInstances > 1 && (
                    <span className="shrink-0 rounded bg-slate-200 px-1 py-px text-[9px] font-medium text-slate-700">
                      {busyInstances}/{totalInstances}
                    </span>
                  )}
                </div>
                <span className="shrink-0 font-mono text-[9px] text-slate-500">
                  {worker.processed}/{worker.queue_size}
                </span>
              </div>

              <div className="mb-0.5 flex justify-between text-[9px] text-slate-500">
                <span>{worker.activity_status === 'busy' ? 'Processing…' : 'Idle'}</span>
                <span className="font-semibold">{progressPercent}%</span>
              </div>

              <div className="h-1 overflow-hidden rounded-full bg-slate-200">
                <div
                  className={`h-1 rounded-full transition-all duration-300 ${
                    worker.activity_status === 'busy' ? 'bg-blue-500' : 'bg-emerald-500'
                  }`}
                  style={{ width: `${progressPercent}%` }}
                ></div>
              </div>

              {totalInstances > 1 && (
                <div className="mt-1 flex gap-0.5">
                  {worker.instances_detail
                    .filter((inst) => inst.liveness === 'running')
                    .map((inst, idx) => (
                      <div
                        key={inst.worker_id}
                        className={`h-1 flex-1 rounded-full ${
                          inst.status === 'busy' ? 'bg-blue-400' : 'bg-slate-300'
                        }`}
                        title={`Instance ${idx + 1}: ${inst.status}`}
                      ></div>
                    ))}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
};
