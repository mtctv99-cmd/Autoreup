import { memo } from 'react';
import { motion } from 'framer-motion';
import { Activity } from './icons';
import { StatusDot } from './ui/StatusDot';
import { cn } from '../lib/utils';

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

type WorkerTone = 'live' | 'busy' | 'idle' | 'error' | 'muted';

function workerTone(status: string, activity: string): WorkerTone {
  if (status === 'stopped' || status === 'stale') return 'muted';
  if (status === 'error') return 'error';
  if (activity === 'busy') return 'busy';
  if (activity === 'idle') return 'idle';
  return 'live';
}

const barTone: Record<WorkerTone, string> = {
  live: 'bg-emerald-500',
  busy: 'bg-primary',
  idle: 'bg-sky-500',
  error: 'bg-rose-500',
  muted: 'bg-border-strong',
};

function WorkerProgressImpl({ workers }: WorkerProgressProps) {
  const runningWorkers = workers.filter((w) => w.status === 'running');
  const busyWorkers = runningWorkers.filter((w) => w.queue_size > 0 || w.activity_status === 'busy');

  return (
    <div className="h-fit w-full overflow-hidden rounded-card border border-border bg-surface shadow-diffuse">
      <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3">
        <h2 className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-sm font-semibold leading-tight text-content">
          <Activity size={16} className="shrink-0 text-primary" />
          <span>
            Worker Status ({runningWorkers.length}/{workers.length} running, {busyWorkers.length} busy)
          </span>
        </h2>
      </div>

      {workers.length === 0 ? (
        <div className="px-4 py-8 text-center text-xs text-content-subtle">Không có worker nào</div>
      ) : (
        <div className="max-h-[min(70vh,560px)] divide-y divide-border overflow-y-auto">
          {workers.map((worker) => {
            const tone = workerTone(worker.status, worker.activity_status);
            const busyInstances = worker.instances_detail.filter(
              (inst) => inst.status === 'busy' && inst.liveness === 'running',
            ).length;
            const totalInstances = worker.running;
            const total = worker.processed + worker.queue_size;
            const progressPercent = total > 0 ? Math.min(100, Math.round((worker.processed / total) * 100)) : 0;

            return (
              <motion.div key={worker.name} layout className="px-4 py-3 transition-colors">
                <div className="mb-1.5 flex items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <StatusDot tone={tone} pulse={tone === 'busy' || tone === 'live'} />
                    <span className="truncate text-xs font-semibold text-content">{worker.name}</span>
                    {totalInstances > 1 ? (
                      <span className="shrink-0 rounded-md bg-surface-muted px-1.5 py-px font-mono text-[9px] font-medium text-content-muted">
                        {busyInstances}/{totalInstances}
                      </span>
                    ) : null}
                  </div>
                  <span className="shrink-0 font-mono text-[10px] text-content-subtle">
                    {worker.processed}/{total}
                  </span>
                </div>

                <div className="mb-1 flex justify-between text-[10px] text-content-subtle">
                  <span>{worker.activity_status === 'busy' ? 'Processing…' : 'Idle'}</span>
                  <span className="font-mono font-semibold">{progressPercent}%</span>
                </div>

                <div className="h-1.5 overflow-hidden rounded-full bg-surface-muted">
                  <motion.div
                    className={cn('h-1.5 rounded-full', barTone[tone])}
                    initial={false}
                    animate={{ width: `${progressPercent}%` }}
                    transition={{ type: 'spring', stiffness: 90, damping: 22 }}
                  />
                </div>

                {totalInstances > 1 ? (
                  <div className="mt-1.5 flex gap-1">
                    {worker.instances_detail
                      .filter((inst) => inst.liveness === 'running')
                      .map((inst, idx) => (
                        <div
                          key={inst.worker_id}
                          className={cn('h-1 flex-1 rounded-full', inst.status === 'busy' ? 'bg-primary' : 'bg-border-strong')}
                          title={`Instance ${idx + 1}: ${inst.status}`}
                        />
                      ))}
                  </div>
                ) : null}
              </motion.div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export const WorkerProgress = memo(WorkerProgressImpl);
