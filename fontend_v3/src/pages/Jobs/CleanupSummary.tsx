import { Card, CardTitle } from "../../components/ui";
import type { JobDetailResponse, JobOutput, QualityCheck } from "../../lib/types";
import { stageLabel, stageTargets } from "./outputs";

const table = "w-full whitespace-nowrap text-left text-xs [&_td]:p-2 [&_th]:p-2";
const usd = (value: number) => value.toLocaleString("vi-VN", { maximumSignificantDigits: 6 }) + " USD";
function check(q?: QualityCheck) {
  if (!q || q.status === "not_measured") return "Chưa đo";
  if (q.status === "ok") return "Không có cảnh báo";
  return <strong className="text-amber-600">Cần xem lại {q.suspect}/{q.samples} mẫu</strong>;
}

export function CleanupSummary({ job, outputs }: { job: JobDetailResponse; outputs: JobOutput[] }) {
  const { cleanup_reports: reports = [], stage_attempts: attempts = [], cost_estimate: cost } = job;
  const showDeferrals = attempts.some(a => a.capacity_deferrals != null);
  const rows = reports.flatMap(r => r.cleanup && r.cleanup.engine !== "reused" ? [{ ...r, cleanup: r.cleanup }] : []);
  const finals = reports.filter(r => r.stage === "final_concat");
  const warnings = rows.filter(r => r.cleanup.qa?.status === "warning").length;
  if (!rows.length && !finals.length && !attempts.length && !cost) return null;
  return (
    <Card inset className="space-y-3 text-sm">
      <CardTitle>Chất lượng và chi phí xử lý</CardTitle>
      {finals.map(r => <p key={r.language} className={r.qa?.status === "warning" ? "text-amber-600" : "text-content-muted"}>
        {stageTargets(r, outputs)} · Chênh lệch thời lượng âm thanh và hình ảnh · {r.qa?.drift_ms == null || r.qa.status === "not_measured" ? "Chưa đo" :
          (r.qa.status === "warning" ? "Cảnh báo · " : "") + r.qa.drift_ms + " ms (ngưỡng " + r.qa.threshold_ms + " ms)"}
      </p>)}
      {rows.length > 0 && <details>
        <summary className="cursor-pointer">Kiểm tra {rows.length} đoạn đã làm sạch {warnings > 0 && <strong className="text-amber-600">· {warnings} đoạn cần xem lại</strong>}</summary>
        <p className="mt-2 text-xs text-content-muted">Cảnh báo dựa trên mẫu hình ảnh. Hãy xem lại đoạn được đánh dấu để xác nhận.</p>
        <div className="overflow-x-auto">
          <table className={table}>
            <thead><tr><th>Đoạn</th><th>Kênh</th><th>Phụ đề còn sót</th><th>Logo còn sót</th><th>Nhòe hình</th><th>Bộ xử lý</th><th>Khung hình</th><th>Suy luận (ms)</th><th>Làm sạch (ms)</th></tr></thead>
            <tbody>{rows.map(({ cleanup: c, ...r }) => (
              <tr key={[r.stage, r.language, r.chunk_index].join(":")}>
                <td>{r.chunk_index + 1}</td><td>{stageTargets(r, outputs) || "—"}</td>
                <td>{check(c.qa?.subtitle)}</td><td>{check(c.qa?.logo)}</td><td>{check(c.qa?.blur)}</td>
                <td>{c.backend || c.engine} {c.gpu === true && "GPU"} {c.fused_fallback ? "(dự phòng)" : ""}</td>
                <td>{c.frames ?? "—"}</td><td>{c.infer_ms ?? "—"}</td><td>{c.elapsed_ms ?? "—"}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      </details>}
      {cost && <div className="space-y-1 text-xs text-content-muted">
        <p>Ước tính GPU làm sạch · {cost.cleanup_gpu_usd == null ? "Chưa tính được" : usd(cost.cleanup_gpu_usd)} · {cost.cleanup_gpu_infer_ms == null ? "Chưa đo thời gian GPU" : cost.cleanup_gpu_infer_ms + " ms"} · {cost.gpu_usd_per_hour == null ? "Chưa đặt đơn giá GPU" : usd(cost.gpu_usd_per_hour) + "/giờ"}</p>
        <p>Chỉ tính thời gian suy luận GPU của các đoạn đã lưu ở phiên bản hiện tại. Chi phí AI · {cost.ai_usd == null ? "Chưa có dữ liệu thanh toán" : usd(cost.ai_usd)}</p>
      </div>}
      {attempts.length > 0 && <details>
        <summary className="cursor-pointer">Lịch sử xử lý · {attempts.reduce((n, a) => n + a.attempts, 0)} lượt chạy · {attempts.reduce((n, a) => n + a.retries, 0)} lượt thử lại{showDeferrals && <> · {attempts.reduce((n, a) => n + (a.capacity_deferrals ?? 0), 0)} lần hoãn do thiếu tài nguyên</>}</summary>
        <p className="mt-2 text-xs text-content-muted">Thời gian cộng dồn các lượt đã kết thúc trên mọi phiên bản, kể cả các lượt chạy song song.</p>
        <div className="overflow-x-auto"><table className={table}>
          <thead><tr><th>Công đoạn</th><th>Kênh / ngôn ngữ</th><th>Lượt chạy</th><th>Thử lại</th>{showDeferrals && <th>Hoãn do thiếu tài nguyên</th>}<th>Cộng dồn (ms)</th></tr></thead>
          <tbody>{attempts.map(a => <tr key={a.stage + ":" + a.language}><td>{stageLabel(a.stage)}</td><td>{stageTargets(a, outputs) || "—"}</td><td>{a.attempts}</td><td>{a.retries}</td>{showDeferrals && <td>{a.capacity_deferrals ?? "-"}</td>}<td>{a.finished_wall_ms ?? "—"}</td></tr>)}</tbody>
        </table></div>
      </details>}
    </Card>
  );
}
