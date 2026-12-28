import { useState, useEffect, useCallback, useRef } from "react";
import { useParams, useNavigate, Link } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, CardTitle, Button, Badge, SkeletonPanel, PageHeader } from "../../components/ui";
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
import { getJobDetail, getJobAudit, cancelJob, deleteJob, retryJob, retryJobStage, toVietnamTime } from "../../lib/api";
import type { JobDetailResponse, AuditRecord } from "../../lib/types";
import { jobOutputs, jobStages, stageLabel, stageTargets, audioLabel } from "./outputs";
import { CleanupSummary } from "./CleanupSummary";
import ConfirmDialog from "../../components/ConfirmDialog";

/* ── Stage icon mapper ── */
function StageIcon({ state }: { state: string }) {
  const iconClass = "h-4 w-4 shrink-0";
  switch (state) {
    case "succeeded":
    case "completed":
    case "success":
      return <CheckCircle2 weight="fill" className={`${iconClass} text-emerald-500`} />;
    case "leased":
    case "committing":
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
            {stageLabel(record.stage || "system")}{record.language && " · " + record.language}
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

  const [render, setRender] = useState<{ lane: string; label: string } | "clean" | "audio" | null>(null);
  const [renderError, setRenderError] = useState("");
  const [renderNotice, setRenderNotice] = useState("");
  const request = useRef(0);
  const fetchAll = useCallback(async () => {
    if (!jobId) return;
    const id = ++request.current;
    try {
      setError(null);
      setLoading(true);
      const [detail, auditData] = await Promise.all([
        getJobDetail(jobId),
        getJobAudit(jobId),
      ]);
      if (id !== request.current) return;
      setJob(detail);
      setAudit((auditData as AuditRecord[]) ?? []);
    } catch (e) {
      if (id === request.current) setError(e instanceof Error ? e.message : "Không tải được thông tin video");
    } finally {
      if (id === request.current) setLoading(false);
    }
  }, [jobId]);

  useEffect(() => {
    setJob(null);
    setRender(null);
    setRenderError("");
    setRenderNotice("");
    fetchAll();
    return () => { request.current++; };
  }, [fetchAll]);

  useEffect(() => {
    if (loading || actionLoading || render || !job || job.job_id !== jobId) return;
    if (!["pending", "running", "waiting_retry", "uploading", "queued", "processing"].includes(job.status)) return;
    const timer = window.setTimeout(fetchAll, 5000);
    return () => window.clearTimeout(timer);
  }, [job, jobId, loading, actionLoading, render, fetchAll]);

  async function handleRender() {
    if (!jobId || !render || job?.job_id !== jobId || actionLoading) return;
    setActionLoading(true);
    setRenderError("");
    setRenderNotice("");
    const id = request.current;
    try {
      if (render === "clean") await retryJobStage(jobId, "clean_chunk");
      else if (render === "audio") await retryJobStage(jobId, "separate_audio");
      else await retryJobStage(jobId, "overlay_chunk", render.lane);
      if (id !== request.current) return;
      setRenderNotice(render === "audio" ? "Đã xếp hàng tách lại giọng gốc." : render === "clean" ? "Đã xếp hàng làm sạch lại video." : "Đã xếp hàng render lại " + render.label + ".");
      await fetchAll();
    } catch (e) {
      if (id === request.current) setRenderError(e instanceof Error ? e.message : "Không thể render lại.");
    } finally {
      setRender(null);
      setActionLoading(false);
    }
  }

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

  const handleRetry = useCallback(async () => {
    if (!jobId) return;
    setActionLoading(true);
    try {
      await retryJob(jobId);
      fetchAll();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Retry failed");
    } finally {
      setActionLoading(false);
    }
  }, [jobId, fetchAll]);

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
          <Button variant="secondary" size="sm" disabled={actionLoading || loading} onClick={fetchAll}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Retry
          </Button>
        </Card>
      </motion.div>
    );
  }

  /* ── Derive stage list ── */
  const sortedStages = jobStages(job);
  const outputs = jobOutputs(job);
  const hasAudio = sortedStages.some(s => s.name === "separate_audio");
  const hasClean = sortedStages.some(s => s.name === "clean_chunk");
  const busy = actionLoading || loading || job.job_id !== jobId;
  const published = ["uploading", "uploaded"].includes(job.status);

  /* ── Info rows ── */
  const infoRows: { label: string; value: string | undefined }[] = [
    { label: "Job ID", value: job.job_id },
    { label: "Status", value: job.status },
    { label: "Source URL", value: job.source_url },
    { label: "Title", value: job.title },
    { label: "Created", value: job.created_at ? toVietnamTime(job.created_at) : undefined },
    { label: "Updated", value: job.updated_at ? toVietnamTime(job.updated_at) : undefined },
    { label: "Voice", value: job.voice_id },
    { label: "Chunks", value: job.num_chunks },
    { label: "Series Title Reuse", value: job.series_title_reuse ? "Yes" : "No" },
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
      <PageHeader
        title={`Job ${job.job_id?.slice(0, 16) ?? ""}`}
        description={job.source_url}
        actions={(
        <>
          <Link
            to="/jobs"
            className="inline-flex items-center gap-1.5 text-xs text-content-muted hover:text-content transition-colors"
          >
            <ArrowLeft weight="bold" className="h-3.5 w-3.5" />
            Back
          </Link>
          <Badge status={job.status} size="md" />
          <Button size="sm" variant="ghost" disabled={actionLoading || loading} onClick={fetchAll}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </>
        )}
      />

      {/* Error */}
      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          <AlertCircle weight="bold" className="h-4 w-4 shrink-0" />
          {error}
        </div>
      )}

      {!!outputs.length && (
        <Card inset className="space-y-3">
          <CardTitle>Bản xuất theo kênh ({outputs.length})</CardTitle>
          <p className="text-xs leading-relaxed text-content-muted">
            Chỉ render lại sẽ dùng video sạch, bản dịch và giọng đọc đã lưu. Mọi lần chạy lại đều giữ cấu hình khi tạo tác vụ, kể cả nền tảng, tách giọng, thu phóng, lật hình và tốc độ. Hãy tạo tác vụ mới để áp dụng thay đổi của kênh.
          </p>
          {published && <p className="text-xs text-amber-600">Video đang đăng hoặc đã đăng nên không thể render lại.</p>}
          {renderError && <p role="alert" className="break-words text-xs text-rose-600">{renderError}</p>}
          {renderNotice && <p role="status" className="text-xs text-emerald-600">{renderNotice}</p>}
          <div className="divide-y divide-border">
            {outputs.map(output => {
              const lane = job.lanes?.find(l => l.language === output.lane);
              const label = output.channel_id || output.lane;
              const audio = audioLabel(job.workflow_mode, output);
              return (
                <div key={output.lane} className="flex flex-wrap items-center gap-3 py-3">
                  <div className="min-w-0 flex-1 basis-48 space-y-1 break-words">
                    <p className="text-sm font-semibold text-content">{label}</p>
                    <p className="text-xs text-content-muted">
                      {[output.target_language.toUpperCase(), job.workflow_mode === "tts_dubbed" && output.voice_id, audio].filter(Boolean).join(" · ")}
                    </p>
                  </div>
                  {lane?.state && <Badge status={lane.state} />}
                  <Button size="sm" variant="primary" disabled={busy || published || !output.lane}
                    onClick={() => setRender({ lane: output.lane, label })} aria-label={"Render lại " + label}>
                    <RefreshCw weight="bold" className="h-3.5 w-3.5" /> Chỉ render lại
                  </Button>
                </div>
              );
            })}
          </div>
          {hasAudio && <div>
            <Button size="sm" variant="secondary" disabled={busy || published} onClick={() => setRender("audio")}>
              Tách lại giọng gốc và render các kênh dùng nhạc nền
            </Button>
          </div>}
          {hasClean && <Button size="sm" variant="secondary" disabled={busy || published} onClick={() => setRender("clean")}>
            Làm sạch lại và render tất cả kênh
          </Button>}
        </Card>
      )}
      <CleanupSummary job={job} outputs={outputs} />

      {/* Job Info */}
      <Card inset className="space-y-3">
        <CardTitle>Job Info</CardTitle>
        <dl className="grid grid-cols-1 gap-x-6 gap-y-2 sm:grid-cols-2 xl:grid-cols-3">
          {infoRows.map((r) =>
            r.value ? (
              <div key={r.label} className="flex flex-col">
                <dt className="text-[10px] font-semibold uppercase text-content-subtle">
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
        <CardTitle>Tiến độ xử lý</CardTitle>
        {hasClean && <p className="text-xs text-content-muted">Video được làm sạch song song với nhận dạng, dịch và tạo giọng đọc.</p>}
        <div className="space-y-1">
          {sortedStages.map((s) => (
            <div
              key={s.name + ":" + (s.progress?.language ?? "")}
              className="flex items-center gap-3 rounded-lg px-3 py-2 transition-colors hover:bg-surface-muted"
            >
              <StageIcon state={s.state} />
              <span className="flex-1 text-xs font-medium text-content">
                {stageLabel(s.name)}
                {s.progress && <span className="ml-2 break-all text-content-muted">{stageTargets(s.progress, outputs)}</span>}
              </span>
              {s.progress && <span className="text-xs tabular-nums text-content-muted">
                {s.progress.done}/{s.progress.total}
                {s.progress.running > 0 && " · " + s.progress.running + " đang chạy"}
                {s.progress.failed > 0 && " · " + s.progress.failed + " lỗi"}
              </span>}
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
          {["failed", "cancelled"].includes(job.status) && (
            <Button
              variant="secondary"
              size="sm"
              onClick={handleRetry}
              disabled={actionLoading}
            >
              <RefreshCw weight="bold" className="h-3.5 w-3.5" />
              Retry Job
            </Button>
          )}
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
        open={render !== null}
        title={render === "audio" ? "Tách lại giọng gốc?" : render === "clean" ? "Làm sạch lại video cho tất cả kênh?" : "Render lại " + (render?.label ?? "") + "?"}
        description={render === "audio" ? "Máy sẽ tách âm một lần và render lại các kênh đã bật tách giọng khi tạo tác vụ. Bản dịch và giọng đọc đã lưu được giữ lại." : render === "clean"
          ? "Máy sẽ xóa lại logo và phụ đề theo cấu hình ban đầu rồi thay các bản xuất của mọi kênh. Bản dịch và giọng đọc đã lưu được giữ lại."
          : "Máy sẽ thay bản xuất của kênh này theo cấu hình lúc tạo tác vụ, giữ nguyên bản dịch và giọng đọc đã lưu. Các kênh khác không thay đổi."}
        confirmLabel={render === "audio" ? "Tách âm và render" : render === "clean" ? "Làm sạch và render" : "Chỉ render lại"}
        cancelLabel="Đóng"
        onConfirm={handleRender}
        onCancel={() => setRender(null)}
        busy={actionLoading}
      />
      <ConfirmDialog
        open={cancelOpen}
        title="Cancel Job"
        description={`Are you sure you want to cancel job ${job.job_id?.slice(0, 16)}...? This cannot be undone.`}
        confirmLabel="Cancel Job"
        tone="danger"
        onConfirm={handleCancel}
        onCancel={() => setCancelOpen(false)}
        busy={actionLoading}
      />
      <ConfirmDialog
        open={deleteOpen}
        title="Delete Job"
        description={`Are you sure you want to permanently delete job ${job.job_id?.slice(0, 16)}...? All data will be lost.`}
        confirmLabel="Delete"
        tone="danger"
        onConfirm={handleDelete}
        onCancel={() => setDeleteOpen(false)}
        busy={actionLoading}
      />
    </motion.div>
  );
}

export { JobDetailPage };
