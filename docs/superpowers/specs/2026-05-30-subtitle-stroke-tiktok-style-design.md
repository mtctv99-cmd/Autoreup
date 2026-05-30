# Subtitle Stroke — TikTok-style control

**Date:** 2026-05-30
**Scope:** Frontend RenderStudio only (no backend / schema changes)
**Author:** Brainstorming session, approved 2026-05-30

## 1. Motivation

Render profile hiện chỉ có hai control thô cho stroke chữ phụ đề: `Outline` (color picker) và `Outline Width` (input số nguyên px). Người dùng phải tự đoán giá trị px phù hợp với từng font size, default `#000000` / `2px` cho ra stroke quá mảnh trên hầu hết video.

Mục tiêu: cung cấp control giống TikTok (color + thickness slider 0–100% + 4 preset nhanh), mặc định stroke xám khói dày để subtitle nổi rõ trên nền nhiễu mà không cần chỉnh tay.

## 2. Non-goals

- Không thay schema backend.
- Không migrate profile cũ trong DB.
- Không đổi cách `overlay_render_service` xây ASS — service vẫn đọc `outline_width` (px) và `outline_color` y như hiện tại.
- Không thêm shadow/glow/3D — chỉ stroke phẳng.

## 3. Storage model

Vẫn lưu `outline_width` (số px nguyên) và `outline_color` (hex) trong render profile như hiện tại. Slider phần trăm là **UI-only**, quy đổi `pct ↔ px` theo `font_size` của subtitle khi đọc/ghi.

Lý do giữ schema cũ:
- ASS pipeline đã hoạt động, không cần đụng.
- Profile cũ tương thích ngay (slider tự đọc ngược px → pct tương ứng).
- Quy đổi gắn với `font_size` để stroke trông "đậm như nhau" với mọi font size.

### Công thức

```ts
const STROKE_BASE = 0.15; // 100% = 15% chiều cao font

function pctToOutlinePx(pct: number, fontSize: number): number {
  const clamped = Math.min(100, Math.max(0, pct));
  return Math.round(fontSize * STROKE_BASE * clamped / 100);
}

function outlinePxToPct(px: number, fontSize: number): number {
  if (fontSize <= 0) return 0;
  const raw = (px / (fontSize * STROKE_BASE)) * 100;
  return Math.min(100, Math.max(0, Math.round(raw)));
}
```

Bảng tham chiếu:

| font_size | pct=0 | pct=33 (Thin) | pct=66 (Medium) | pct=100 (Thick) |
|-----------|-------|---------------|-----------------|-----------------|
| 18        | 0     | 1             | 2               | 3               |
| 24        | 0     | 1             | 2               | 4               |
| 36        | 0     | 2             | 4               | 5               |
| 48        | 0     | 2             | 5               | 7               |
| 72        | 0     | 4             | 7               | 11              |

## 4. UI design

Trong `RenderStudioPage.tsx`, **thay** block hiện tại:

```tsx
<div>Outline (color picker)</div>
<div>Outline Width (number input)</div>
```

bằng một section "Stroke" gom lại:

```
┌─ Stroke ─────────────────────────────────────────┐
│ Color  [🎨 #5A5A5A]    Thickness  [████████──] 80% │
│                                                   │
│ Presets:  [ None ]  [ Thin ]  [ Medium ]  [▣ Thick ]│
└───────────────────────────────────────────────────┘
```

### Components

- **Color** — `<input type="color">`, ghi vào `subtitle.outline_color`.
- **Thickness** — `<input type="range" min=0 max=100 step=5>`, hiển thị `${pct}%` bên cạnh. Đọc/ghi qua quy đổi pct ↔ `subtitle.outline_width` dùng `subtitle.font_size`.
- **Presets** — 4 nút (`None=0`, `Thin=33`, `Medium=66`, `Thick=100`). Bấm preset chỉ set thickness; không đổi color. Preset đang active (pct nằm trong khoảng ±5 quanh giá trị preset) được highlight bằng `bg-slate-900 text-white`.

### Default values khi tạo profile mới

- `subtitle.outline_color = "#5A5A5A"` (xám khói)
- `subtitle.outline_width = pctToOutlinePx(100, font_size)` — tương đương preset Thick

### Live preview

Khu vực preview hiện tại ở `RenderStudioPage.tsx` dòng ~1141 đã render subtitle với `color`, `fontSize`, `fontFamily`. Bổ sung `WebkitTextStroke: \`${strokePx}px ${outlineColor}\`` (dùng cùng công thức quy đổi) để preview phản ánh stroke. Lý do dùng `-webkit-text-stroke` thay vì `text-shadow`: gần với cách libass burn outline hơn (đường viền đều, không nhòe).

## 5. Files affected

### Modified
- `Fontend/src/pages/RenderStudioPage.tsx`
  - Thêm 2 helper module-scope (ngoài component): `pctToOutlinePx`, `outlinePxToPct`.
  - Thay block "Outline" + "Outline Width" (~dòng 872–873) bằng section Stroke mới.
  - Cập nhật default ở `applyShortfilmSubtitlePreset` (~dòng 582–589) sang `#5A5A5A` + Thick.
  - Mở rộng style preview (~dòng 1144) thêm `WebkitTextStroke`.

### Added
- `Fontend/src/__tests__/subtitle-stroke.test.ts` — unit test cho 2 helper.

### Not touched
- `sever/services/overlay_render_service.py`
- `sever/config/schemas.py`
- `sever/config/runtime_settings.py`
- DB profile cũ — tự tương thích qua quy đổi px → pct.

## 6. Test plan

### Unit (Vitest)
- `pctToOutlinePx(0, 24) === 0`
- `pctToOutlinePx(100, 24) === 4`
- `pctToOutlinePx(100, 48) === 7`
- Round-trip: `outlinePxToPct(pctToOutlinePx(p, 24), 24)` xấp xỉ p (sai số làm tròn ≤ 13%) cho p ∈ {0, 33, 66, 100}.
- Edge: `outlinePxToPct(2, 24)` ≈ 56% (profile cũ default).
- `outlinePxToPct(px, 0)` trả về 0 (guard div-by-zero).
- Clamp: `pctToOutlinePx(150, 24)` === `pctToOutlinePx(100, 24)`.

### Manual
- Mở RenderStudio, tạo profile mới → stroke mặc định xám khói, slider ở 100%, preset Thick highlight.
- Kéo slider → preview stroke đổi độ dày realtime.
- Bấm None / Thin / Medium / Thick → slider nhảy đúng vị trí, preview cập nhật.
- Đổi `font_size` (24 → 48) ở slider Thick → preview stroke dày hơn proportionally.
- Mở profile cũ (`outline_width: 2`, `font_size: 24`) → slider hiển thị khoảng 55%.
- Save profile → lưu vào DB; reload trang → giá trị giữ nguyên.
- Run job render thử 1 clip ngắn → xác nhận video output có stroke đúng màu/độ dày.

### Regression
- `npm run lint`
- `npm test` (full Fontend suite)
- Backend pytest **không cần chạy** — không đụng Python code.

## 7. Rollout

Đổi default chỉ áp dụng cho profile **tạo mới sau** khi merge. Profile cũ giữ nguyên giá trị (slider sẽ phản chiếu pct tương ứng, người dùng có thể chỉnh nếu muốn). Không cần migration script.

## 8. Open questions

Không.
