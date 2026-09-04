# Design Spec: Browser Profile Tags, Notes, and Platform Filter

**Date:** 2026-09-04  
**Scope:** Browser Identity / Channel Management (Backend & fontend_v3)

## 1. Overview
Enable labelling browser profiles/channels with tags (content genres, production styles) and free-text notes, and make platform statistics pill badges clickable to filter channels in the list view.

## 2. Backend Changes
- **Target File:** `sever/api/services/profiles.py`
- Add `"tags"` and `"notes"` to `BROWSER_PROFILE_CONFIG_FIELDS`.
- Update `flatten_browser_profile()`:
  - `tags`: parse JSON array or list, default `[]`.
  - `notes`: string, default `""`.
- Update `upload_target_from_browser_profile()`:
  - Propagate `tags` and `notes` to the upload target dictionary.

## 3. Frontend Data Model
- **Target File:** `fontend_v3/src/pages/browser-identities/types.ts`
  - Extend `BrowserProfile` with:
    - `tags?: string[];`
    - `notes?: string;`

## 4. UI/UX Changes

### 4.1 Interactive Platform Filter Pills (`BrowserIdentityListPage.tsx`)
- State `selectedPlatform: string | null` (null = All).
- Make `Total: N` pill and each platform pill (`FB`, `TK`, `YT`) clickable buttons:
  - Active state: highlighted with border/accent (`bg-primary/10 border-primary text-primary`).
  - Clicking an active platform clears filter (back to All).
  - List filters sections so only matching platform groups are displayed.

### 4.2 Tags & Notes in Channel Editor (`BrowserIdentitiesPage.tsx`)
- In the General tab:
  - **Tags section**:
    - Preset chips: `Hoạt hình`, `Người đóng`, `Tranh cát`, `Truyện tranh động`, `Tu tiên`, `Hài hước`, `Drama`, `Sinh tồn`, `Giám bảo`, `Y đạo`, `Shorts`, `Phim dài`.
    - Clicking chip toggles tag in/out of profile.
    - Free-form tag input: type and press Enter/comma to add custom tag.
    - Selected tags shown as removable pills.
  - **Notes section**:
    - Multi-line textarea for notes.
- Included in `saveBrowserProfile()` PUT payload.

### 4.3 Tags & Notes in Channel Card (`BrowserIdentityListPage.tsx`)
- On each card:
  - Display tag pills under channel name/type.
  - If `notes` exists, display note icon + text snippet or tooltip.
- Add Profile modal:
  - Support setting initial tags and notes.

## 5. Verification
- Verify backend accepts and persists `tags` and `notes`.
- Verify clicking platform pills filters the list dynamically.
- Verify saving tags and notes from editor tab updates Redis/SQLite and reloads properly.
