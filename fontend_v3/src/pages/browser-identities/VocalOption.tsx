export function VocalOption({ checked, onChange }: { checked: boolean; onChange: (value: boolean) => void }) {
  return (
    <label className="flex cursor-pointer items-start gap-3 rounded-xl border border-border bg-surface px-3 py-3 sm:col-span-2">
      <input type="checkbox" className="mt-1 accent-primary" checked={checked} onChange={e => onChange(e.target.checked)} />
      <span className="space-y-1 text-xs leading-relaxed text-content-muted">
        <span className="block text-sm font-medium text-content">Tách giọng gốc, giữ nhạc nền</span>
        <span className="block">{checked
          ? "Máy xử lý cần cài bộ tách giọng và mô hình. Video chỉ có phụ đề sẽ chỉ còn âm nền."
          : "Khi có lời thuyết minh, âm gốc sẽ nhỏ lại. Video chỉ có phụ đề vẫn giữ nguyên âm gốc."}</span>
        <span className="block">Chế độ âm thanh gốc luôn giữ nguyên bản thu.</span>
      </span>
    </label>
  );
}
