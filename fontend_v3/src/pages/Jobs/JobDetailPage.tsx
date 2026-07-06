import { useState, useEffect, useCallback } from "react";
import { useParams, useNavigate, Link } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, CardTitle, Button, Badge, SkeletonPanel } from "../../components/ui";
import {
  ArrowLeft,
  RefreshCw,
  CheckCircle2,
  LoaderCircle,
  Circle,
  XCircle,
  MinusCircle,
  Trash2,
  Info,
  AlertCircle,
} from "../../lib/icons";
import { safeHref } from "../../lib/url-safety";
import { getJobDetail, getJobAudit, cancelJob, deleteJob, toVietnamTime } from "../../lib/api";
import type { JobDetailResponse, AuditRecord } from "../../lib/types";

/* ── Confirm Dialog ── */
function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel,
  confirmVariant,
  onConfirm,
  onCancel,
  loading,
}: {
  open: boolean;
  title: string;
  message: string;
  confirmLabel: string;
  confirmVariant?: "primary" | "danger";
  onConfirm: () => void;
  onCancel: () => void;
  loading?: boolean;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <Card inset className="w-full max-w-sm space-y-4">
        <CardTitle>{title}</CardTitle>
        <p className="text-sm text-content-muted">{message}</p>
        <div className="flex items-center justify-end gap-2 pt-2">
          <Button variant="secondary" size="sm" onClick={onCancel} disabled={loading}>
            Cancel
          </Button>
          <Button variant={confirmVariant ?? "danger"} size="sm" onClick={onConfirm} disabled={loading}>
            {loading ? "Processing..." : confirmLabel}
          </Button>
        </div>
      </Card>
    </div>
  );
}

/* ── Stage order ── */
const STAGE_ORDER = [
  "job_init",
  "metadata",
  "download",
  "watermark",
  "audio_chunk",
  "stt",
  "translate",
  "tts",
  "overlay_chunk",
  "final_concat",
  "publish",
] as const;

/* ── Stage icon mapper ── */
function StageIcon({ state }: { state: string }) {
  const iconClass = "h-4 w-4 shrink-0";
  switch (state) {
    case "completed":
    case "success":
      return <CheckCircle2 weight="fill" className={`${iconClass} text-emerald-500`} />;
    case "running":
    case "active":
    case "processing":
      return <LoaderCircle weight="bold" className={`${iconClass} text-blue-500 animate-spin`} />;
    case "pending":
    case "queued":
    case "idle":
      return <Circle weight="bold" className={`${iconClass} text-amber-400`} />;
    case "failed":
    case "error":
      return <XCircle weight="fill" className={`${iconClass} text-rose-500`} />;
    case "cancelled":
    case "skipped":
      return <MinusCircle weight="fill" className={`${iconClass} text-slate-400`} />;
    default:
      return <Circle weight="bold" className={`${iconClass} text-slate-300`} />;
  }
}

/* ── Audit trail entry ── */
function AuditEntry({
  record,
  isLast,
}: {
  record: AuditRecord;
  isLast: boolean;
}) {
  const statusTone: Record<string, string> = {
    completed: "bg-emerald-500",
    success: "bg-emerald-500",
    running: "bg-blue-500",
    failed: "bg-rose-500",
    error: "bg-rose-500",
    cancelled: "bg-slate-400",
    pending: "bg-amber-400",
  };
  const dotColor = statusTone[record.decision] ?? "bg-slate-300";

  return (
    <div className="relative flex gap-4 pb-6 last:pb-0">
      {/* Connecting line */}
      {!isLast && (
        <div className="absolute left-[11px] top-5 h-full w-px bg-border" />
      )}
      {/* Dot */}
      <div className={`relative mt-1 h-[22px] w-[22px] shrink-0 rounded-full ${dotColor} flex items-center justify-center`}>
        <div className="h-2 w-2 rounded-full bg-white" />
      </div>
      {/* Content */}
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2">
          <span className="text-xs font-semibold text-content">
            {record.stage || "system"}
          </span>
          <Badge status={record.decision} />
          {record.actor && (
            <span className="text-[10px] text-content-subtle">by {record.actor}</span>
          )}
        </div>
        {record.reason && (
          <p className="mt-1 text-xs text-content-muted">{record.reason}</p>
        )}
        {record.error_message && (
          <p className="mt-1 text-[11px] text-rose-600 dark:text-rose-400 break-words">
            {record.error_message}
          </p>
        )}
        <p className="mt-1 text-[10px] text-content-subtle">
          {toVietnamTime(record.ts)}
        </p>
      </div>
    </div>
  );
}

/* ── JobDetailPage ── */
function JobDetailPage() {
  const { jobId } = useParams<{ jobId: string }>();
  const navigate = useNavigate();
  const [job, setJob] = useState<JobDetailResponse | null>(null);
  const [audit, setAudit] = useState<AuditRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  /* Confirm dialogs */
  const [cancelOpen, setCancelOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [actionLoading, setActionLoading] = useState(false);

  const fetchAll = useCallback(async () => {
    if (!jobId) return;
    try {
      setError(null);
      setLoading(true);
      const [detail, auditData] = await Promise.all([
        getJobDetail(jobId),
        getJobAudit(jobId),
      ]);
      setJob(detail as JobDetailResponse);
      setAudit((auditData as AuditRecord[]) ?? []);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load job detail");
    } finally {
      setLoading(false);
    }
  }, [jobId]);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  /* ── Actions ── */
  const handleCancel = useCallback(async () => {
    if (!jobId) return;
    setActionLoading(true);
    try {
      await cancelJob(jobId);
      setCancelOpen(false);
      fetchAll();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Cancel failed");
    } finally {
      setActionLoading(false);
    }
  }, [jobId, fetchAll]);

  const handleDelete = useCallback(async () => {
    if (!jobId) return;
    setActionLoading(true);
    try {
      await deleteJob(jobId);
      navigate("/jobs");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed");
    } finally {
      setActionLoading(false);
    }
  }, [jobId, navigate]);

  /* ── Loading ── */
  if (loading && !job) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-6 w-48 animate-pulse rounded bg-surface-muted" />
        <SkeletonPanel lines={6} />
        <SkeletonPanel lines={10} />
        <SkeletonPanel lines={4} />
      </motion.div>
    );
  }

  if (!job) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <Link to="/jobs" className="inline-flex items-center gap-1.5 text-xs text-content-muted hover:text-content transition-colors">
          <ArrowLeft weight="bold" className="h-3.5 w-3.5" />
          Back to Jobs
        </Link>
        <Card inset className="flex flex-col items-center gap-3 py-12 text-center">
          <Info weight="bold" className="h-8 w-8 text-content-subtle" />
          <p className="text-sm text-content-muted">
            {error ? `Error: ${error}` : "Job not found"}
          </p>
          <Button variant="secondary" size="sm" onClick={fetchAll}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Retry
          </Button>
        </Card>
      </motion.div>
    );
  }

  /* ── Derive stage list ── */
  const pipelineStages = job.pipeline_meta?.stages ?? [];
  const sortedStages = STAGE_ORDER.map((name) => {
    const fromMeta = pipelineStages.find((s) => s.name === name);
    if (fromMeta) return fromMeta;
    const stageState = job.job_stage_states?.[name];
    return { name, state: stageState ?? "pending", scope: "job" as const };
  });

  /* ── Info rows ── */
  const infoRows: { label: string; value: string | undefined }[] = [
    { label: "Job ID", value: job.job_id },
    { label: "Status", value: job.status },
    { label: "Source URL", value: job.source_url },
    { label: "Title", value: job.title },
    { label: "Created", value: job.created_at ? toVietnamTime(job.created_at) : undefined },
    { label: "Updated", value: job.updated_at ? toVietnamTime(job.updated_at) : undefined },
    { label: "Voice", value: job.voice_id },
    { label: "Render Profile", value: job.render_profile_id },
    { label: "Chunks", value: job.num_chunks },
    { label: "Remove Vocals", value: job.remove_vocals ? "Yes" : "No" },
    { label: "Output Dir", value: job.output_dir },
    { label: "Final Video", value: job.final_video_path },
    { label: "Target Channels", value: job.target_channels?.join(", ") },
  ];

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="space-y-5"
    >
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Link
            to="/jobs"
            className="inline-flex items-center gap-1.5 text-xs text-content-muted hover:text-content transition-colors"
          >
            <ArrowLeft weight="bold" className="h-3.5 w-3.5" />
            Back
          </Link>
          <h1 className="text-lg font-semibold text-content">
            <span className="font-mono text-sm text-sky-600 dark:text-sky-400">
              {job.job_id?.slice(0, 16)}...
            </span>
          </h1>
          <Badge status={job.status} size="md" />
        </div>
        <Button size="sm" variant="ghost" onClick={fetchAll}>
          <RefreshCw weight="bold" className="h-3.5 w-3.5" />
          Refresh
        </Button>
      </div>

      {job.source_url && (
        <p className="max-w-2xl truncate text-xs text-content-subtle">
          {job.source_url}
        </p>
      )}

      {/* Error */}
      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <AlertCircle weight="bold" className="h-4 w-4 shrink-0" />
          {error}
        </div>
      )}

      {/* Job Info */}
      <Card inset className="space-y-3">
        <CardTitle>Job Info</CardTitle>
        <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2 xl:grid-cols-3">
          {infoRows.map((r) =>
            r.value ? (
              <div key={r.label} className="flex flex-col">
                <dt className="text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                  {r.label}
                </dt>
                <dd
                  className="mt-0.5 text-xs text-content-muted break-words"
                  title={r.value}
                >
                  {r.label === "Source URL" && r.value ? (
                    <a
                      href={safeHref(r.value)}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-sky-600 dark:text-sky-400 hover:underline"
                    >
                      {r.value.length > 60 ? r.value.slice(0, 60) + "..." : r.value}
                    </a>
                  ) : (
                    r.value
                  )}
                </dd>
              </div>
            ) : null,
          )}
        </dl>
      </Card>

      {/* Pipeline Stages */}
      <Card inset className="space-y-3">
        <CardTitle>Pipeline Stages</CardTitle>
        <div className="space-y-1">
          {sortedStages.map((s) => (
            <div
              key={s.name}
              className="flex items-center gap-3 rounded-lg px-3 py-2 transition-colors hover:bg-surface-muted"
            >
              <StageIcon state={s.state} />
              <span className="flex-1 text-xs font-medium text-content">
                {s.name.replace(/_/g, " ")}
              </span>
              <Badge status={s.state} />
            </div>
          ))}
        </div>
      </Card>

      {/* Audit Trail */}
      {audit.length > 0 && (
        <Card inset className="space-y-3">
          <CardTitle>Audit Trail</CardTitle>
          <div className="pl-1">
            {audit.map((record, idx) => (
              <AuditEntry
                key={`${record.ts}-${idx}`}
                record={record}
                isLast={idx === audit.length - 1}
              />
            ))}
          </div>
        </Card>
      )}

      {/* Actions */}
      <Card inset className="space-y-3">
        <CardTitle>Actions</CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="danger"
            size="sm"
            onClick={() => setCancelOpen(true)}
            disabled={["completed", "failed", "cancelled"].includes(job.status)}
          >
            Cancel Job
          </Button>
          <Button
            variant="danger"
            size="sm"
            onClick={() => setDeleteOpen(true)}
          >
            <Trash2 weight="bold" className="h-3.5 w-3.5" />
            Delete Job
          </Button>
          <Button variant="secondary" size="sm" onClick={() => navigate(`/jobs`)}>
            View Logs
          </Button>
        </div>
      </Card>

      {/* Dialogs */}
      <ConfirmDialog
        open={cancelOpen}
        title="Cancel Job"
        message={`Are you sure you want to cancel job ${job.job_id?.slice(0, 16)}...? This cannot be undone.`}
        confirmLabel="Cancel Job"
        confirmVariant="danger"
        onConfirm={handleCancel}
        onCancel={() => setCancelOpen(false)}
        loading={actionLoading}
      />
      <ConfirmDialog
        open={deleteOpen}
        title="Delete Job"
        message={`Are you sure you want to permanently delete job ${job.job_id?.slice(0, 16)}...? All data will be lost.`}
        confirmLabel="Delete"
        confirmVariant="danger"
        onConfirm={handleDelete}
        onCancel={() => setDeleteOpen(false)}
        loading={actionLoading}
      />
    </motion.div>
  );
}

export { JobDetailPage };
