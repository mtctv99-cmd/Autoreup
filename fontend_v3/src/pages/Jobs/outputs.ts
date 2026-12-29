import type { ReviewTask } from "../../lib/api";
import type { JobDetailResponse, JobOutput, StageProgress } from "../../lib/types";

export function jobOutputs(job: JobDetailResponse): JobOutput[] {
  if (job.outputs?.length) return job.outputs;
  const lanes = job.lanes?.length ? job.lanes.map(l => l.language) : job.target_languages ?? [];
  return lanes.filter(Boolean).map(lane => ({ lane, target_language: lane }));
}

type Destination = JobOutput & { skip_cleanup?: boolean };

export function destinationLabel(output: JobOutput) {
  return output.channel_id || output.lane;
}

export function cleanupTargets(outputs: Destination[]) {
  return outputs.filter(o => !o.skip_cleanup).map(destinationLabel).join(", ");
}

// An empty clean_lane is valid. An empty retry selector would reset every group.
export function cleanupGroups(outputs: Destination[]) {
  const groups = new Map<string, Destination[]>();
  const owners = new Map<string, string | null>();
  for (const output of outputs) {
    const { lane, clean_lane, skip_cleanup } = output;
    if (!lane?.trim() || lane !== lane.trim()) return [];
    const owner = skip_cleanup ? null : clean_lane;
    if (owner === undefined || (!skip_cleanup && typeof owner !== "string")) return [];
    if (owners.has(lane) && owners.get(lane) !== owner) return [];
    owners.set(lane, owner);
    if (owner === null) continue;
    const group = groups.get(owner) ?? [];
    group.push(output);
    groups.set(owner, group);
  }
  return Array.from(groups.values(), destinations => ({
    lane: destinations[0].lane, destinations, label: destinations.map(destinationLabel).join(", "),
  }));
}

function overlayOwner(output: JobOutput) {
  return output.overlay_lane ?? output.lane;
}

// Keep final videos separate. Only the saved overlay producer gets a retry action.
export function renderGroups(outputs: JobOutput[]) {
  const groups = new Map<string, JobOutput[]>();
  for (const output of outputs) {
    const group = groups.get(output.lane);
    if (group) group.push(output);
    else groups.set(output.lane, [output]);
  }
  return Array.from(groups, ([lane, destinations]) => {
    const owner = overlayOwner(destinations[0]);
    const affected = outputs.filter(o => overlayOwner(o) === owner);
    return {
      lane, destinations, label: destinations.map(destinationLabel).join(", "),
      overlayLabel: affected.map(destinationLabel).join(", "),
      sharedOverlay: affected.some(o => o.lane !== lane),
      canRetry: !!lane.trim() && lane === lane.trim() && destinations.every(o => overlayOwner(o) === lane),
    };
  });
}

export function audioLabel(mode: string | undefined, output: JobOutput) {
  if (mode === "original_vocals") return "Giữ nguyên âm gốc";
  if (output.separate_vocals == null) return "";
  return output.separate_vocals ? "Tách giọng gốc" : "Giữ âm gốc";
}

export function stageLabel(stage: string) {
  const labels: Record<string, string> = {
    job_init: "Khởi tạo", metadata: "Thông tin video", download: "Tải video",
    watermark: "Dò logo", thumbnail: "Ảnh bìa", audio_chunk: "Chia âm thanh",
    separate_audio: "Tách giọng gốc, giữ nhạc nền",
    clean_chunk: "Xóa logo và phụ đề gốc", stt: "Nhận dạng lời nói",
    translate: "Dịch", tts: "Tạo giọng đọc", overlay_chunk: "Render từng đoạn",
    final_concat: "Ghép video", publish: "Đăng video",
  };
  return labels[stage] ?? stage.replace(/_/g, " ");
}

export function stageTargets(progress: Pick<StageProgress, "stage" | "language">, outputs: Destination[]) {
  if (progress.stage === "separate_audio") {
    return outputs.filter(o => o.shared_separation ?? o.separate_vocals).map(destinationLabel).join(", ");
  }
  if (progress.stage === "clean_chunk") {
    return outputs.filter(o => !o.skip_cleanup && o.clean_lane === (progress.language ?? "")).map(destinationLabel).join(", ") || progress.language || "";
  }
  if (!progress.language) return "";
  if (progress.stage === "translate") return progress.language;
  if (progress.stage === "overlay_chunk") {
    return outputs.filter(o => overlayOwner(o) === progress.language).map(destinationLabel).join(", ") || progress.language;
  }
  const matches = outputs.filter(o => (progress.stage === "tts" ? o.tts_lane ?? o.lane : o.lane) === progress.language);
  return matches.map(destinationLabel).join(", ") || progress.language;
}

export function jobStages(job: JobDetailResponse) {
  const rows = (job.stage_progress ?? []).map(p => ({
      name: p.stage, progress: p,
      state: p.failed ? "failed" : p.done === p.total && p.total > 0 ? "completed"
        : job.status === "cancelled" ? "cancelled" : p.running ? "running" : "pending",
    }));
  const stages = new Map(Object.entries({ ...job.stages, ...job.job_stage_states }));
  for (const s of job.pipeline_meta?.stages ?? []) stages.set(s.name, s.state);
  if (job.thumbnail_state) stages.set("thumbnail", job.thumbnail_state);
  if (!rows.length && job.current_stage && !stages.has(job.current_stage)) stages.set(job.current_stage, job.status);
  for (const row of rows) stages.delete(row.name);
  return [...rows, ...Array.from(stages, ([name, raw]) => ({ name, progress: undefined,
    state: raw === "done" ? "completed" : raw === "dead_letter" ? "failed"
      : job.status === "cancelled" && ["pending", "running", "queued", "leased"].includes(raw) ? "cancelled" : raw,
  }))];
}

export function isSideStage(stage: string) {
  return stage === "metadata" || stage === "thumbnail";
}

export function shouldPollJob(job: JobDetailResponse) {
  if (["pending", "running", "waiting_retry", "uploading", "queued", "processing"].includes(job.status)) return true;
  // Legacy jobs default thumbnail_state to pending even without a task.
  return job.status === "ready_local" && jobStages(job).some(({ name, state, progress }) =>
    isSideStage(name) && (["running", "leased"].includes(state) || (state === "pending" && !!progress && progress.total > 0)));
}

export function sideTask(tasks: ReviewTask[], jobId: string, stage: string) {
  if (!jobId || !isSideStage(stage)) return;
  const matches = tasks.filter(t => t.job_id === jobId && t.stage === stage);
  return matches.length === 1 ? matches[0] : undefined;
}
