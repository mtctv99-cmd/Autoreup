# Subtitle Stroke — CapCut-style preset buttons

**Date:** 2026-05-30
**Scope:** Frontend RenderStudio only (no backend / schema changes)
**Author:** Brainstorming session, approved 2026-05-30

## 1. Motivation

Render profile hiện có hai control thô cho stroke chữ phụ đề: `Outline` (color picker) và `Outline Width` (input số nguyên px). Người dùng phải tự đoán giá trị px phù hợp với từng font size, default `#000000` / `2px` cho ra stroke quá mảnh trên hầu hết video.

Mục tiêu: giữ nguyên 2 control cũ, **thêm 4 preset button** (kiểu CapCut: None / Thin / Medium / Thick) bên dưới để set nhanh `outline_width` theo `font_size`. Đổi default stroke khi tạo profile mới sang xám khói (`#5A5A5A`) + Thick.

## 2. Non-goals

- Không thay schema backend.
- Không migrate profile cũ trong DB.
- Không đổi cách `overlay_render_service` xây ASS — service vẫn đọc `outline_width` (px) và `outline_color` y như hiện tại.
- Không thêm slider phần trăm — chỉ 4 preset button.
- Không bỏ field `Outline Width` thô — vẫn giữ cho người dùng nâng cao.

## 3. Storage model

Không đổi schema. Preset button là UI-only, khi bấm sẽ ghi giá trị px vào `subtitle.outline_width` theo `subtitle.font_size`:

| Preset | px công thức            | font_size 24 | font_size 36 | font_size 48 |
|--------|-------------------------|--------------|--------------|--------------|
| None   | 0                       | 0            | 0            | 0            |
| Thin   | `round(font_size*0.05)` | 1            | 2            | 2            |
| Medium | `round(font_size*0.10)` | 2            | 4            | 5            |
| Thick  | `round(font_size*0.15)` | 4            | 5            | 7            |

Preset đang active được highlight nếu `outline_width` khớp với công thức ±1px (cho phép sai số làm tròn).

## 4. UI design

### Vị trí

Trong `RenderStudioPage.tsx` section Subtitle, thêm một dòng mới ngay **dưới** grid chứa Fill / Outline / Outline Width / Shadow (~dòng 870–874). Không thay/đụng các control cũ.

```
[ Fill ]  [ Outline color ]  [ Outline Width: 5 ]  [ Shadow: 2 ]

Stroke preset:  [ None ]  [ Thin ]  [ Medium ]  [▣ Thick ]
```

### Components

- 4 nút bấm `<button type="button">` xếp ngang, style giống nút "Shortfilm bold outline" hiện có:
  - **None** → set `outline_width = 0`
  - **Thin** → set `outline_width = round(font_size * 0.05)`
  - **Medium** → set `outline_width = round(font_size * 0.10)`
  - **Thick** → set `outline_width = round(font_size * 0.15)`
- Nút active (px khớp công thức ±1): `bg-slate-900 text-white`. Nút inactive: `border border-slate-200 text-slate-700 hover:bg-slate-50`.
- Click không đổi `outline_color` — chỉ thay `outline_width`.

### Default values khi tạo profile mới

Trong `applyShortfilmSubtitlePreset` (~dòng 579–599) đã có sẵn cấu hình. Tách logic default profile riêng nằm ngoài scope spec này.

Spec này đổi:
- Default `outline_color` trong nguồn tạo profile mới (kiểm tra `lib/renderStudio.ts` `ensureRenderProfile`) từ `#000000` → `#5A5A5A`.
- Default `outline_width` đặt = `round(font_size * 0.15)` (Thick) thay vì giá trị cứng `2`.

### Preview (dòng 1139+)

Đã có `WebkitTextStroke` đọc `outline_color` + `outline_width` (dòng 1151–1153). Không cần đụng — bấm preset, slider px đổi, preview tự cập nhật.

## 5. Files affected

### Modified
- `Fontend/src/pages/RenderStudioPage.tsx`
  - Thêm 4 preset button trong section Subtitle (sau dòng ~874).
  - Logic onClick chỉ set `outline_width` theo công thức từ `font_size` hiện tại.
  - Highlight preset đang active dựa trên `outline_width` so với công thức ±1px.
- `Fontend/src/lib/renderStudio.ts` (nếu chứa default `outline_color`/`outline_width`)
  - Đổi default `outline_color`: `#000000` → `#5A5A5A`.
  - Đổi default `outline_width`: hardcoded → `round(font_size * 0.15)`.

### Added
- `Fontend/src/__tests__/subtitle-stroke-preset.test.ts` — unit test cho công thức preset + active detection.

### Not touched
- `sever/services/overlay_render_service.py`
- `sever/config/schemas.py`
- `sever/config/runtime_settings.py`
- DB profile cũ — không migration, người dùng tự bấm preset nếu muốn.

## 6. Test plan

### Unit (Vitest)
- `strokePresetPx('none', 24) === 0`
- `strokePresetPx('thin', 24) === 1`
- `strokePresetPx('medium', 24) === 2`
- `strokePresetPx('thick', 24) === 4`
- `strokePresetPx('thick', 48) === 7`
- `activeStrokePreset(0, 24) === 'none'`
- `activeStrokePreset(2, 24) === 'medium'` (khớp công thức)
- `activeStrokePreset(3, 24) === null` (không preset nào khớp ±1)

### Manual
- Mở RenderStudio, tạo profile mới → stroke màu xám khói, preset Thick highlight.
- Bấm None → `outline_width` về 0, preview mất stroke.
- Bấm Thin / Medium / Thick → `outline_width` đổi đúng px theo `font_size`, preview update realtime.
- Đổi `font_size` từ 24 → 48 sau khi đã chọn Thick → preset Thick vẫn highlight, `outline_width` tự update.
- Profile cũ có `outline_width: 2`, `font_size: 24` → preset Medium highlight.
- Save profile → DB lưu px; reload → giữ nguyên.

### Regression
- `cd Fontend && npm run lint && npm test`

## 7. Rollout

Default mới chỉ áp dụng khi tạo profile mới. Profile cũ giữ nguyên. Không cần migration script.

## 8. Open questions

Không.
