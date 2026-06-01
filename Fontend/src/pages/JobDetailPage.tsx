import React, { useState } from 'react';
import { SkeletonPanel } from '../components/ui';
import { useParams, Link } from 'react-router-dom';
import {
  ArrowLeft,
  CheckCircle2,
  Circle,
  LoaderCircle,
  MinusCircle,
  RefreshCw,
  Trash2,
  XCircle,
} from '../components/icons';
import { cancelJob, deleteJob, getJobAudit, getJobDetail, statusClassName, toVietnamTime } from '../lib/api';
import type { JobDetailResponse, AuditRecord } from '../lib/api';
import { useQuery } from '../lib/query';
import ConfirmDialog from '../components/ConfirmDialog';

const STAGE_ORDER = [
  'job_init', 'metadata', 'download', 'audio_chunk',
  'stt', 'translate', 'tts', 'overlay_chunk',
  'final_concat', 'publish',
];

function stageLabel(stage: string): string {
  return stage
    .replace(/_/g, ' ')
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

function StageIcon({ state }: { state: string }) {
  const s = state.toLowerCase();
  if (s === 'done' || s === 'completed' || s === 'success') {
    return <CheckCircle2 size={18} className="text-emerald-500 shrink-0" />;
  }
  if (s === 'running' || s === 'processing') {
    return <LoaderCircle size={18} className="animate-spin text-sky-500 shrink-0" />;
  }
  if (s === 'pending' || s === 'idle' || s === 'queued') {
    return <Circle size={18} className="text-amber-400 shrink-0" />;
  }
  if (s === 'failed' || s === 'error') {
    return <XCircle size={18} className="text-rose-500 shrink-0" />;
  }
  if (s === 'skipped') {
    return <MinusCircle size={18} className="text-content-subtle shrink-0" />;
  }
  return <Circle size={18} className="text-primary-contrast shrink-0" />;
}

export const JobDetailPage: React.FC = () => {
  const { jobId } = useParams<{ jobId: string }>();

  const [confirmCancel, setConfirmCancel] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionMessage, setActionMessage] = useState<string | null>(null);

  const detailQuery = useQuery<JobDetailResponse | null>(
    `job:detail:${jobId}`,
    async () => {
      if (!jobId) return null;
      return getJobDetail(jobId);
    },
    { staleTime: 5_000, enabled: !!jobId }
  );

  const auditQuery = useQuery<AuditRecord[]>(
    `job:audit:${jobId}`,
    async () => {
      if (!jobId) return [];
      return getJobAudit(jobId);
    },
    { staleTime: 10_000, enabled: !!jobId }
  );

  const job = detailQuery.data;
  const auditRecords = auditQuery.data || [];
  const loading = detailQuery.isLoading;
  const queryError = detailQuery.error;

  const pipelineStages = (() => {
    if (!job) return [];
    if (job.pipeline_meta?.stages && job.pipeline_meta.stages.length > 0) {
      const metaMap = new Map(job.pipeline_meta.stages.map((s) => [s.name, s]));
      return STAGE_ORDER.map((name) => ({
        name,
        state: metaMap.get(name)?.state || job.stages?.[name] || 'pending',
      }));
    }
    return STAGE_ORDER.map((name) => ({
      name,
      state: job.stages?.[name] || 'pending',
    }));
  })();

  const handleCancel = async () => {
    if (!jobId) return;
    setActionBusy(true);
    setActionError(null);
    try {
      await cancelJob(jobId);
      setActionMessage('Job cancelled successfully.');
      setConfirmCancel(false);
      await Promise.all([detailQuery.refetch(), auditQuery.refetch()]);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to cancel job');
    } finally {
      setActionBusy(false);
    }
  };

  const handleDelete = async () => {
    if (!jobId) return;
    setActionBusy(true);
    setActionError(null);
    try {
      await deleteJob(jobId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete job');
      setActionBusy(false);
    }
  };

  if (!jobId) {
    return (
      <div className="space-y-4">
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          No job ID provided.
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <ConfirmDialog
        open={confirmCancel}
        title="Cancel Job"
        description="Are you sure you want to cancel this job? This will stop all running workers for this job."
        confirmLabel="Cancel Job"
        cancelLabel="Go Back"
        tone="danger"
        busy={actionBusy}
        onConfirm={() => void handleCancel()}
        onCancel={() => setConfirmCancel(false)}
      />

      <ConfirmDialog
        open={confirmDelete}
        title="Delete Job"
        description="Are you sure you want to permanently delete this job? This action cannot be undone."
        confirmLabel="Delete Job"
        cancelLabel="Go Back"
        tone="danger"
        busy={actionBusy}
        onConfirm={() => void handleDelete()}
        onCancel={() => setConfirmDelete(false)}
      />

      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex items-start gap-3">
          <Link
            to="/"
            className="mt-0.5 rounded-lg border border-border bg-surface p-2 text-content-subtle transition-colors hover:bg-surface-muted hover:text-content"
          >
            <ArrowLeft size={18} />
          </Link>
          <div>
            <h1 className="heading-1 break-all">Job: {jobId}</h1>
            {job ? (
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <span
                  className={`inline-flex items-center rounded border px-2.5 py-1 text-xs font-semibold uppercase tracking-wider ${statusClassName(job.status)}`}
                >
                  {job.status}
                </span>
                {job.source_url ? (
                  <a
                    href={job.source_url}
                    target="_blank"
                    rel="noreferrer"
                    className="line-clamp-1 max-w-[400px] text-sm text-primary hover:underline"
                  >
                    {job.source_url}
                  </a>
                ) : null}
              </div>
            ) : null}
          </div>
        </div>
        <button
          type="button"
          onClick={() => { void detailQuery.refetch(); void auditQuery.refetch(); }}
          className="flex items-center gap-2 self-start rounded-lg border border-border bg-surface px-4 py-2 text-sm font-medium text-content shadow-sm transition-all hover:bg-surface-muted"
        >
          <RefreshCw size={16} />
          Refresh
        </button>
      </div>

      {queryError || actionError ? (
        <div className="rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-sm text-rose-600 dark:text-rose-300">
          {queryError?.message || actionError}
        </div>
      ) : null}

      {actionMessage ? (
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-600 dark:text-emerald-300">
          {actionMessage}
        </div>
      ) : null}

      {loading ? (
        <SkeletonPanel lines={6} />
      ) : job ? (
        <>
          {/* Job Info */}
          <section className="card p-4">
            <h2 className="mb-3 text-sm font-semibold text-content">Job Info</h2>
            <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2 lg:grid-cols-3">
              <InfoItem label="Title" value={job.title} />
              <InfoItem label="Created" value={toVietnamTime(job.created_at)} />
              <InfoItem label="Updated" value={toVietnamTime(job.updated_at)} />
              <InfoItem label="Output Dir" value={job.output_dir} mono />
              <InfoItem label="Video Path" value={job.video_path} mono />
              <InfoItem label="Final Video" value={job.final_video_path} mono />
              <InfoItem label="Voice" value={job.voice_id} />
              <InfoItem label="Render Profile" value={job.render_profile_id} />
              <InfoItem
                label="Remove Vocals"
                value={job.remove_vocals === 'true' ? 'Yes' : job.remove_vocals === 'false' ? 'No' : job.remove_vocals}
              />
              <InfoItem label="Target Channels" value={job.target_channels?.join(', ')} />
              {job.num_chunks ? <InfoItem label="Chunks" value={job.num_chunks} /> : null}
            </dl>
          </section>

          {/* Pipeline Stages */}
          <section className="card p-4">
            <h2 className="mb-3 text-sm font-semibold text-content">Pipeline Stages</h2>
            <div className="space-y-1">
              {pipelineStages.map((stage) => (
                <div
                  key={stage.name}
                  className="flex items-center gap-3 rounded-lg border border-border bg-surface px-4 py-2.5 transition-colors hover:bg-surface-muted"
                >
                  <StageIcon state={stage.state} />
                  <span className="flex-1 text-sm font-medium text-content">
                    {stageLabel(stage.name)}
                  </span>
                  <span
                    className={`inline-flex items-center rounded border px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wider ${statusClassName(stage.state)}`}
                  >
                    {stage.state}
                  </span>
                </div>
              ))}
            </div>
          </section>

          {/* Audit Trail */}
          <section className="card p-4">
            <h2 className="mb-3 text-sm font-semibold text-content">Audit Trail</h2>
            {auditRecords.length === 0 ? (
              <div className="rounded-xl border border-dashed border-border py-6 text-center text-sm text-content-subtle">
                No audit records found.
              </div>
            ) : (
              <div className="space-y-0">
                {auditRecords.map((record, index) => (
                  <div key={`${record.timestamp}-${index}`} className="relative flex gap-4 pb-4 pl-6 last:pb-0">
                    <div className="absolute left-2 top-2 h-full w-px bg-surface-muted last:hidden" />
                    <div className="absolute left-1.5 top-2 h-2.5 w-2.5 rounded-full border-2 border-border-strong bg-surface" />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-xs text-content-subtle">
                          {toVietnamTime(record.timestamp)}
                        </span>
                        <span className="text-xs font-semibold text-content">
                          {record.stage}
                        </span>
                        <span
                          className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${statusClassName(record.status)}`}
                        >
                          {record.status}
                        </span>
                      </div>
                      <div className="mt-0.5 text-xs text-content-muted">
                        {record.actor ? <span className="font-medium">{record.actor}</span> : null}
                        {record.message ? <span> — {record.message}</span> : null}
                        {record.decision ? <span className="ml-1 italic">({record.decision})</span> : null}
                      </div>
                      {record.error ? (
                        <div className="mt-1 whitespace-pre-wrap break-all rounded-md bg-rose-500/10 px-2 py-1 font-mono text-xs text-rose-600 dark:text-rose-300">
                          {record.error}
                        </div>
                      ) : null}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          {/* Actions */}
          <section className="card p-4">
            <h2 className="mb-3 text-sm font-semibold text-content">Actions</h2>
            <div className="flex flex-wrap gap-3">
              <button
                type="button"
                onClick={() => setConfirmCancel(true)}
                className="flex items-center gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2 text-sm font-semibold text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/15"
              >
                Cancel Job
              </button>
              <button
                type="button"
                onClick={() => setConfirmDelete(true)}
                className="flex items-center gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2 text-sm font-semibold text-rose-600 dark:text-rose-300 transition-colors hover:bg-rose-500/15"
              >
                <Trash2 size={16} />
                Delete Job
              </button>
              <Link
                to={`/logs?job_id=${encodeURIComponent(jobId)}`}
                className="flex items-center gap-2 rounded-lg border border-border bg-surface px-4 py-2 text-sm font-medium text-content transition-colors hover:bg-surface-muted"
              >
                View Logs
              </Link>
            </div>
          </section>
        </>
      ) : null}
    </div>
  );
};

function InfoItem({ label, value, mono }: { label: string; value?: string | null; mono?: boolean }) {
  if (!value) return null;
  return (
    <div>
      <dt className="text-xs font-semibold uppercase tracking-wider text-content-subtle">{label}</dt>
      <dd className={`mt-0.5 break-all text-sm text-content ${mono ? 'font-mono text-xs' : ''}`}>
        {value}
      </dd>
    </div>
  );
}
