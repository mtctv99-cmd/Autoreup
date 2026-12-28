import type { JobDetailResponse, JobOutput, StageProgress } from "../../lib/types";

export function jobOutputs(job: JobDetailResponse): JobOutput[] {
  if (job.outputs?.length) return job.outputs;
  const lanes = job.lanes?.length ? job.lanes.map(l => l.language) : job.target_languages ?? [];
  return lanes.filter(Boolean).map(lane => ({ lane, target_language: lane }));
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

export function stageTargets(progress: Pick<StageProgress, "stage" | "language">, outputs: JobOutput[]) {
  if (progress.stage === "separate_audio") {
    return outputs.filter(o => o.shared_separation ?? o.separate_vocals).map(o => o.channel_id || o.lane).join(", ");
  }
  if (progress.stage === "clean_chunk") {
    return outputs.filter(o => o.clean_lane === (progress.language ?? "")).map(o => o.channel_id || o.lane).join(", ") || progress.language || "";
  }
  if (!progress.language) return "";
  if (progress.stage === "translate") return progress.language;
  const matches = outputs.filter(o => (progress.stage === "tts" ? o.tts_lane ?? o.lane : o.lane) === progress.language);
  return matches.map(o => o.channel_id || o.lane).join(", ") || progress.language;
}

export function jobStages(job: JobDetailResponse) {
  if (job.stage_progress?.length) {
    return job.stage_progress.map(p => ({
      name: p.stage, progress: p,
      state: p.failed ? "failed" : p.running ? "running" : p.done === p.total && p.total > 0 ? "completed"
        : job.status === "cancelled" ? "cancelled" : "pending",
    }));
  }
  const stages = new Map(Object.entries({ ...job.stages, ...job.job_stage_states }));
  for (const s of job.pipeline_meta?.stages ?? []) stages.set(s.name, s.state);
  if (job.current_stage && !stages.has(job.current_stage)) stages.set(job.current_stage, job.status);
  return Array.from(stages, ([name, state]) => ({ name, state, progress: undefined }));
}
