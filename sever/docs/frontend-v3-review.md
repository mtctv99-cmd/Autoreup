# Frontend v3 Review and Integration Notes

> **[TRẠNG THÁI TÀI LIỆU — CẬP NHẬT 2026-12-22]:** Tài liệu lịch sử dưới đây được giữ nguyên để tham chiếu, nhưng **nhiều thông tin cấu trúc, cổng chạy, CORS và trạng thái endpoint đã sai lệch (`docDrift`)** so với mã nguồn hiện tại:
> - **Thư mục & cấu trúc:** Mã nguồn thực tế nằm tại `Autoreup/fontend_v3/src` (dùng `MonitorPage`, `Jobs/*`, `ShortFilmsPage`, `HunterPage`, `AnalyticsPage`, `Settings/*`, `SettingsHistoryPage`, `BrowserIdentitiesPage`, và vẫn còn file `Autoreup/fontend_v3/src/pages/LogsPage.tsx` chưa gắn route trong `App.tsx:27-46`); `DashboardPage.tsx`, `RenderStudioPage.tsx`, `Sidebar.tsx`, `render_profile_id` đã bị loại bỏ.
> - **CORS & Cổng chạy:** `sever/api/app.py:347-353` đã cài `CORSMiddleware(allow_origins=["*"])`. `fontend_v3/vite.config.ts:4-20` chạy dev ở cổng `15173`, proxy `/api/v2/hunter` tới `127.0.0.1:18091` và `/api`, `/metrics`, `/ws` tới `localhost:18001` (thay cho `8001`/`5173`).
> - **Auth storage:** `fontend_v3/src/lib/api.ts:111-117` và `realtime.ts:13` dùng `sessionStorage` với key `sever_api_key` (không phải `localStorage` `admin_api_key`).
> - **Endpoints & Lỗi mới kiểm toán:** Phần lớn endpoint từng ghi là "legacy-only/disabled" đã được cài đặt ở `crud.py`, `api.py`, `short_films.py`; tuy nhiên tồn tại các lỗi nghiêm trọng mới như `JobDetailPage` lệch schema stage, `AnalyticsPage` đọc sai `/metrics`, `POST /api/v2/voices/test` vỡ contract, `GET /api/providers/` lộ `api_key` plaintext, và `MonitorPage` tạo bão truy vấn N+1 mỗi 8 giây.
> - **Chỉ dẫn mới:** Xem bộ tài liệu chuẩn bị đại tu tại `sever/docs/overhaul/`:
>   - `sever/docs/overhaul/00-OVERHAUL-MASTER-AUDIT.md`
>   - `sever/docs/overhaul/01-RELATED-REPOS-ECOSYSTEM.md`
>   - `sever/docs/overhaul/02-PGRUST-TARGET-ARCHITECTURE.md`
>   - `sever/docs/overhaul/03-STRANGLER-MIGRATION-PLAN.md`

This document describes the current `/media/reup/Data_sv/SVRV/sever/frontend_v3` application in detail so future coding work can continue without rediscovering the structure, API gaps, and configuration decisions.

## 1. Current status

`frontend_v3` is a React/Vite admin UI copied beside the server package:

- Backend package: `/media/reup/Data_sv/SVRV/sever/sever`
- Frontend app: `/media/reup/Data_sv/SVRV/sever/frontend_v3`
- Combined runner: `/media/reup/Data_sv/SVRV/sever/run.sh`

The frontend now starts against the current `sever` backend:

- Backend: `http://localhost:8001`
- Frontend: `http://localhost:5173`
- Frontend dev proxy forwards same-origin requests to the backend.
- Redis uses DB `2` by default to avoid mixing with legacy Redis keys.

Validation already performed:

- Backend tests: `446 passed`
- Frontend build: `npm run build` passes
- Runner syntax: `bash -n run.sh` passes
- Smoke test:
  - `http://localhost:8001/metrics` returns `200`
  - `http://localhost:5173/workers` returns `200` through Vite proxy
  - `http://localhost:5173` returns `200`
  - Browser console has no current runtime errors after switching runner to same-origin proxy mode

## 2. Important runtime decisions

### 2.1 Redis isolation

The legacy Redis DB at index `0` contains keys with types that conflict with `sever` startup resume expectations. Starting `sever` against DB `0` caused:

```text
redis.exceptions.ResponseError: WRONGTYPE Operation against a key holding the wrong kind of value
```

`run.sh` now defaults to:

```env
REDIS_DB=2
```

This keeps `sever` runtime keys isolated from old projects. Do not change back to DB `0` unless the DB is cleaned or migrated.

Root env file:

```text
/media/reup/Data_sv/SVRV/sever/.env
```

Current expected shape:

```env
REDIS_PASSWORD=<local redis password>
REDIS_DB=2
```

`run.sh` builds a Redis URL from these values:

```text
redis://:<password>@localhost:6379/2
```

### 2.2 CORS vs Vite proxy

The backend does not currently install CORS middleware. Direct browser calls from `http://localhost:5173` to `http://localhost:8001` are blocked by CORS.

Therefore development should use same-origin proxying:

- Browser calls `/workers`, `/metrics`, `/api/...` on `localhost:5173`.
- Vite proxy forwards those requests to `localhost:8001`.
- `run.sh` starts Vite with `VITE_API_BASE_URL` empty so `src/lib/api.ts` builds relative URLs.

If you want direct frontend-to-backend calls later, add explicit backend CORS config instead of relying on this proxy.

## 3. How to run

From the parent project directory:

```bash
/media/reup/Data_sv/SVRV/sever/run.sh
```

Useful optional env overrides:

```bash
BACKEND_PORT=8001 FRONTEND_PORT=5173 REDIS_DB=2 /media/reup/Data_sv/SVRV/sever/run.sh
```

`run.sh` behavior:

1. Loads `/media/reup/Data_sv/SVRV/sever/.env` if present.
2. Builds `REDIS_URL` from `REDIS_PASSWORD`, `REDIS_HOST`, `REDIS_PORT`, and `REDIS_DB` if `REDIS_URL` is not already set.
3. Installs frontend dependencies if `frontend_v3/node_modules` is missing.
4. Starts backend with:

```bash
python -m sever.runtime api --host 0.0.0.0 --port 8001
```

5. Starts frontend with:

```bash
npm run dev -- --host 0.0.0.0 --port 5173 --strictPort
```

`--strictPort` is intentional. If port `5173` is occupied, Vite exits instead of silently moving to `5174`/`5175`, because silent port hopping made smoke tests and user instructions confusing.

## 4. Project structure

Source files:

```text
src/
  App.tsx
  main.tsx
  index.css
  App.css
  __tests__/api.test.ts
  assets/react.svg
  components/
    BilibiliLoginCard.tsx
    LogViewer.tsx
    ProviderManager.tsx
    WorkerProgress.tsx
    layout/
      AppLayout.tsx
      Header.tsx
      Sidebar.tsx
    theme/
      ThemeProvider.tsx
  lib/
    api.ts
    renderStudio.ts
    utils.ts
  pages/
    BrowserIdentitiesPage.tsx
    DashboardPage.tsx
    LogsPage.tsx
    PlaylistsPage.tsx
    RenderStudioPage.tsx
    SettingsPage.tsx
    UploadQueuePage.tsx
```

Config files:

```text
package.json
vite.config.ts
tailwind.config.js
postcss.config.js
eslint.config.js
tsconfig*.json
.env
.env.example
```

Generated/vendor directories currently exist in the copied frontend:

```text
node_modules/
dist/
```

For git hygiene, do not commit `node_modules/` or `dist/`. They are runtime/build artifacts.

## 5. Tech stack

From `package.json`:

- React `19.2.0`
- React DOM `19.2.0`
- React Router DOM `7.13.1`
- Vite `7.3.1`
- TypeScript `~5.9.3`
- Tailwind CSS `3.4.19`
- lucide-react icons
- Vitest + Testing Library
- ESLint 9 flat config

Scripts:

```bash
npm run dev          # Vite dev server
npm run dev:frontend # same as dev
npm run build        # tsc -b && vite build
npm run lint         # eslint .
npm run preview      # vite preview
npm run test         # vitest run
npm run test:watch   # vitest
```

## 6. Routing

Routes are defined in `src/App.tsx` under `AppLayout`:

| Route | Page | Current sever status |
| --- | --- | --- |
| `/` | `DashboardPage` | Partially connected: loads workers only; job creation disabled |
| `/queue` | `UploadQueuePage` | Disabled/marked unavailable; no initial legacy API calls |
| `/playlists` | `PlaylistsPage` | Disabled/marked unavailable; no initial legacy API calls |
| `/browser-identities` | `BrowserIdentitiesPage` | Disabled/marked unavailable; no initial legacy API calls |
| `/browser-identities/:profileId` | `BrowserIdentitiesPage` | Disabled/marked unavailable; no initial legacy API calls |
| `/render-studio` | `RenderStudioPage` | Disabled/marked unavailable; no initial legacy API calls |
| `/render-studio/:profileId` | `RenderStudioPage` | Disabled/marked unavailable; no initial legacy API calls |
| `/logs` | `LogsPage` | Disabled/marked unavailable; no initial legacy API calls |
| `/settings` | `SettingsPage` | Partially connected: loads workers only; provider/settings actions disabled or not connected |

## 7. Layout and navigation

### 7.1 `AppLayout.tsx`

Responsibilities:

- Maintains mobile sidebar open/closed state.
- Renders `Sidebar` fixed on desktop and toggleable on mobile.
- Renders route content with `<Outlet />`.

### 7.2 `Sidebar.tsx`

Navigation groups:

```text
Operations:
  Jobs -> /
  Upload Queue -> /queue
  Playlists -> /playlists

Studio:
  Browser Identities -> /browser-identities
  Render Studio -> /render-studio

System:
  Settings -> /settings
  Logs -> /logs
```

Bottom action buttons call:

```text
POST /api/system/control/start
POST /api/system/control/restart
POST /api/system/control/stop
```

These are legacy-only right now. `sever` does not currently expose these endpoints. If keeping the buttons, either:

1. Disable them until a system-control contract is added to `/api/v2`, or
2. Add a clean `/api/v2/system/control/{action}` endpoint later.

Do not add compatibility-only `/api/system/control/*` unless the project explicitly chooses a legacy shim layer.

## 8. API client

Main file:

```text
src/lib/api.ts
```

Key behavior:

- `getDefaultApiBaseUrl()` returns:
  - `VITE_API_BASE_URL` if set
  - empty string in dev mode, so Vite proxy handles requests
  - `http://localhost:8001` as production fallback
- `API_BASE_URL` is the normalized base URL with trailing slashes removed.
- `apiRequest<T>(path, init)`:
  - Adds `X-API-Key` if `VITE_API_KEY` or localStorage key exists.
  - JSON-serializes plain object request bodies.
  - Parses JSON responses into an envelope-like structure.
  - Returns `payload.data ?? payload`.
  - Throws readable errors using `detail`, `message`, or `statusText`.

API key storage:

```text
localStorage key: admin_api_key
```

Functions:

```ts
getApiKey(): string | null
setApiKey(key: string | null): void
```

Display helpers:

```ts
toVietnamTime(value): string
normalizeWorkerItem(raw): WorkerRuntimeItem
statusTone(status): string
statusClassName(status): string
getLogs(params): Promise<LogEntry[]>
getJobLogs(jobId, limit): Promise<LogEntry[]>
getErrorLogs(limit): Promise<LogEntry[]>
searchLogs(keyword, limit): Promise<LogEntry[]>
clearLogs(confirm): Promise<{ deleted_keys: number }>
```

The log helpers still point to `/api/system/logs`, which is not a current `sever` endpoint.

## 9. API endpoint inventory

### 9.1 Currently reachable through `sever`

These endpoints exist in the current backend and can be proxied by Vite:

```text
GET /workers
GET /metrics
GET /jobs
POST /jobs
GET /jobs/{job_id}
GET /jobs/{job_id}/audit
POST /jobs/{job_id}/retry
GET /api/v2/jobs
GET /api/v2/jobs/{job_id}
GET /api/v2/jobs/{job_id}/audit
GET /api/v2/workers
GET /api/v2/worker-control
POST /api/v2/worker-control/{worker_name}
GET /api/v2/metrics
GET /api/v2/system/status
POST /api/v2/actions/jobs/{job_id}/retry
```

Prefer `/api/v2/*` for new frontend work.

### 9.2 Frontend endpoints still legacy-only

These are still referenced by the frontend but are not part of the current `sever` API contract:

```text
GET/POST/DELETE /api/providers/*
GET/POST /api/settings/*
GET /api/settings/test-tier
GET/POST/DELETE /api/profiles/browser/*
GET /api/profiles/render
GET /api/profiles/voices
GET/POST/DELETE /api/playlists/*
GET /api/accounts
GET/POST/DELETE /api/render-profiles/*
GET/POST/DELETE /api/upload-queue/*
GET/DELETE /api/system/logs
POST /api/system/control/{start|stop|restart}
GET/POST /api/bilibili/*
GET/POST /api/short-films
```

These should not be recreated as ad-hoc legacy shims unless the team explicitly accepts a compatibility layer. The cleaner path is to define new `/api/v2` contracts by domain.

## 10. Page-by-page review

### 10.1 DashboardPage

File:

```text
src/pages/DashboardPage.tsx
```

Purpose:

- Shows high-level job/worker summary.
- Provides a create-job form.
- Shows worker progress via `WorkerProgress`.

Current sever connection:

- Loads worker summaries from `GET /api/v2/workers`.
- Loads render profiles from `GET /api/render-profiles/`, voices from `GET /api/profiles/voices`, and upload targets from `GET /api/profiles/browser?type=upload`.
- Create-job submit posts to `POST /api/v2/jobs` with the current server payload: `source_url`, `download_type`, `render_profile_id`, optional `voice_id`, `target_channels`, `upload_immediately`, and `series_title_reuse`.
- `download_type=video` is the direct-video path. For Bilibili URLs that include an episode parameter such as `p=2`, keeping the type as `video` prevents the job-init worker from delegating the URL to watcher short-film/playlist scan.

Operational recipe: re-add Bilibili direct video job:

```json
{
  "source_url": "https://www.bilibili.com/video/BV1nN4y1U7k4/?spm_id_from=333.788.videopod.episodes&p=2",
  "download_type": "video",
  "render_profile_id": "shorts",
  "target_channels": [],
  "upload_immediately": false,
  "series_title_reuse": false
}
```

Frontend alignment:

- The Dashboard type selector uses `video`, `playlist`, and `short_film`, matching `JobInitWorker.supported_download_types()`.
- The render profile selector sends the selected profile id. The local short render profile id is `shorts` (`Shorts` in the UI), not `short`.
- If no render profile is selected, the Dashboard falls back to the first profile returned by the API, so operators should explicitly choose `Shorts` for this recipe.

Recommended next work:

1. Keep Dashboard job creation tests pinned to `/api/v2/jobs` and the exact payload fields above.
2. Add a regression test for Bilibili `p=2` + `download_type=video` + `render_profile_id=shorts` if this recipe becomes a frequent operation.
3. Consider a UI hint or default-profile preference if operators should always use `Shorts` for direct Bilibili episode jobs.

### 10.2 SettingsPage

File:

```text
src/pages/SettingsPage.tsx
```

Purpose:

- Shows worker runtime summary.
- Previously managed AI providers, shared translation tiers, and Bilibili profile overrides.

Current sever connection:

- Loads worker list from `GET /workers`.
- Normalizes workers with `normalizeWorkerItem`.
- Provider/settings/system profile loads are disabled.
- Worker action buttons currently show messages instead of calling missing legacy endpoints.
- Tier save/test and Bilibili profile override save show messages instead of calling missing settings endpoints.

Important internal setting model:

```ts
type SettingsSection = 'workers' | 'tiers';
```

Shared tier config shape:

```ts
type TranslationTierConfig = {
  provider: string;
  model: string;
  enabled: boolean;
  base_url?: string;
  api_key?: string;
  provider_id?: number;
  provider_name?: string;
  batch_size?: number;
};
```

Default fallback tier:

```ts
{
  provider: 'google',
  model: 'google',
  enabled: true,
  base_url: '',
  api_key: '',
  batch_size: 100,
}
```

Normalization supports old fragmented keys:

```text
shared_tier_configs
workers.SHARED_TIER_CONFIGS
translate_tier_configs
metadata_tier_configs
```

This is useful for migrating old settings, but long term the backend should expose one canonical settings shape.

Recommended next work:

1. Replace `GET /workers` with `GET /api/v2/workers`.
2. Add clean worker control using `POST /api/v2/worker-control/{worker_name}`.
3. Decide whether provider/tier settings belong in `sever` backend. If yes, create `/api/v2/settings` with one canonical schema.
4. Remove legacy fallback branches once the backend canonical schema exists.

### 10.3 UploadQueuePage

File:

```text
src/pages/UploadQueuePage.tsx
```

Purpose:

- Manages upload execution queue.
- Shows pending/uploading/done/failed entries.
- Supports retry/cancel/open/requeue.

Current backend status:

Still legacy-only. Initial load calls:

```text
GET /api/upload-queue/stats
GET /api/upload-queue/entries
GET /api/jobs?statuses=completed&statuses=published&statuses=publish_failed&limit=1000
GET /api/profiles/browser?type=upload
```

Actions call:

```text
GET /api/upload-queue/open/{channel_id}/{job_id}
POST /api/upload-queue/retry/{channel_id}/{job_id}
DELETE /api/upload-queue/cancel/{channel_id}/{job_id}
POST /api/upload-queue/requeue
```

Recommended next work:

- Disable this route in navigation until upload queue exists in `sever`, or create `/api/v2/upload-queue` as a real backend domain.
- If upload is not part of `sever` core yet, do not build compatibility shims.

### 10.4 PlaylistsPage

File:

```text
src/pages/PlaylistsPage.tsx
```

Purpose:

- Manages playlist records and videos.
- Loads render profiles, accounts, voices, playlists.
- Supports playlist scan, delete, reorder, and process actions.

Current backend status:

Legacy-only. Important calls include:

```text
GET /api/profiles/render
GET /api/accounts
GET /api/profiles/voices
GET /api/playlists
GET /api/playlists/{playlistId}/videos?limit=100
POST /api/playlists/{playlistId}/rescan
DELETE /api/playlists/{playlistId}
POST /api/playlists/{playlistId}/reorder
```

Recommended next work:

- Hide route until a playlist domain exists in the server, or define `/api/v2/playlists` intentionally.
- Avoid mixing playlist management into worker code. Server-side playlist logic should live in API services/domain services, not stage workers.

### 10.5 BrowserIdentitiesPage

File:

```text
src/pages/BrowserIdentitiesPage.tsx
```

Purpose:

- Manages browser profiles and login/check flows.
- Supports profile open, health check, YouTube login check, refresh cookies, create/edit/delete.

Current backend status:

Legacy-only. Important calls include:

```text
GET /api/profiles/browser
POST /api/profiles/browser
POST /api/profiles/browser/{profileId}/open
GET /api/profiles/browser/{profileId}/youtube-login-check
POST /api/profiles/browser/refresh-youtube-cookies
DELETE /api/profiles/browser/{profileId}
PUT/PATCH /api/profiles/browser/{profileId}
GET /api/profiles/browser/{profileId}/health
```

Recommended next work:

- Decide whether browser identity management belongs in `sever` or an external service.
- If it belongs in `sever`, design a dedicated `/api/v2/browser-profiles` contract.
- Keep worker code out of profile CRUD. Workers should consume already-resolved profile config.

### 10.6 RenderStudioPage

File:

```text
src/pages/RenderStudioPage.tsx
```

Purpose:

- Edits render profiles used for video composition.
- Uses the rich profile model from `src/lib/renderStudio.ts`.

Current backend status:

Legacy-only. Calls:

```text
GET /api/render-profiles/
POST /api/render-profiles/
PUT/PATCH /api/render-profiles/{id}
DELETE /api/render-profiles/{id}
```

Important configuration areas in render profiles:

- Final speed
- Sync thresholds and margins
- Output scale and orientation
- Crop dimensions and offsets
- Horizontal/vertical video settings
- Flip
- Background blur
- Blur regions
- Subtitle font, size, color, outline, position, alignment, bold
- Logo path, scale, opacity, position, manual coordinates, margins
- Lip sync model and resize factor
- TTS voice/rate/volume
- Translation target language and tier configs

Recommended next work:

- Treat render profiles as a first-class settings/config domain if still required.
- Add `/api/v2/render-profiles` only after defining how profiles map to `sever` worker inputs.
- Do not let render workers become profile CRUD owners.

### 10.7 LogsPage and LogViewer

Files:

```text
src/pages/LogsPage.tsx
src/components/LogViewer.tsx
src/lib/api.ts
```

Purpose:

- Shows system logs with filters and auto-refresh.

Current backend status:

Legacy-only. `src/lib/api.ts` log helpers call:

```text
GET /api/system/logs
DELETE /api/system/logs?confirm=true
```

Recommended next work:

- Prefer `/api/v2/system/logs` if logs are part of this backend.
- Decide whether logs come from Redis event/audit streams or local files.
- Keep destructive log clearing behind explicit confirmation and backend-side guardrails.

### 10.8 BilibiliLoginCard

File:

```text
src/components/BilibiliLoginCard.tsx
```

Purpose:

- Bilibili QR login/import/refresh UI.

Current backend status:

Legacy-only. Calls:

```text
GET /api/bilibili/status
GET /api/bilibili/qr-poll?qrcode_key=...
POST /api/bilibili/qr-generate
POST /api/bilibili/refresh?profile_name=...
POST /api/bilibili/import-cookies
```

Recommended next work:

- Keep this component out of core sever flow unless Bilibili login is explicitly part of the product.
- If needed, design a narrow `/api/v2/auth/bilibili` or `/api/v2/browser-profiles/{id}/bilibili/*` contract.

### 10.9 ProviderManager

File:

```text
src/components/ProviderManager.tsx
```

Purpose:

- Create/delete/connect AI provider endpoints.
- Presets include OpenAI, Anthropic, Gemini, Groq, DeepSeek, Together, Mistral, Ollama, Google, and custom.

Current backend status:

Legacy-only. Calls:

```text
POST /api/providers/
POST /api/providers/{id}/connect
DELETE /api/providers/{id}
```

Important preset fields:

```ts
{
  value: string;
  label: string;
  provider_type: 'openai_compatible' | 'ollama' | 'google';
  url: string;
  needsKey: boolean;
}
```

Recommendation:

- Do not wire provider management until backend config authority is settled.
- The final backend should store provider config in one canonical runtime settings model, not split across frontend-only local state and worker env variables.

## 11. Theme and styling system

### 11.1 Theme provider

File:

```text
src/components/theme/ThemeProvider.tsx
```

Theme modes:

```ts
type ThemeMode = 'light' | 'dark' | 'system';
type ResolvedTheme = 'light' | 'dark';
```

Persistence:

```text
localStorage key: agstudio-v3-theme-mode
```

DOM attributes:

```text
html[data-theme='light' | 'dark']
html[data-theme-mode='light' | 'dark' | 'system']
```

The provider listens to `prefers-color-scheme` changes and updates the document dataset.

### 11.2 CSS tokens

File:

```text
src/index.css
```

Light theme root variables:

```text
--app-background
--app-surface
--app-surface-elevated
--app-surface-muted
--app-sidebar
--app-sidebar-accent
--app-text
--app-muted
--app-border
--app-border-strong
--app-overlay
--app-primary-soft
--app-primary-strong
--app-card-shadow
--app-card-shadow-hover
--app-shell-gradient
```

Dark theme overrides are defined under:

```css
html[data-theme='dark'] { ... }
```

Shared component classes:

```css
.card
.heading-1
```

### 11.3 Tailwind extension

File:

```text
tailwind.config.js
```

Custom theme values:

```js
colors: {
  background: '#F9FAFB',
  surface: '#FFFFFF',
  primary: {
    DEFAULT: '#F43F5E',
    50: '#FFF1F2',
    100: '#FFE4E6',
  },
  sidebar: '#F9FAFB',
}
fontFamily: {
  sans: ['Inter', 'system-ui', 'sans-serif'],
}
boxShadow: {
  soft: '...',
  card: '...',
}
```

## 12. Configuration and settings inventory

### 12.1 Environment variables

Frontend env:

```env
VITE_API_BASE_URL=http://localhost:8001
VITE_API_KEY=
```

During `run.sh`, `VITE_API_BASE_URL` is intentionally empty unless explicitly overridden so Vite proxy is used and CORS is avoided.

Vite proxy env:

```env
VITE_BACKEND_PROXY_TARGET=http://localhost:8001
```

If unset, `vite.config.ts` defaults to `http://localhost:8001`.

Backend/root env used by `run.sh`:

```env
REDIS_PASSWORD=<password>
REDIS_DB=2
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_URL=<optional full override>
BACKEND_HOST=0.0.0.0
BACKEND_PORT=8001
FRONTEND_HOST=0.0.0.0
FRONTEND_PORT=5173
ENV_FILE=/media/reup/Data_sv/SVRV/sever/.env
```

### 12.2 In-browser localStorage

Frontend uses:

```text
admin_api_key
agstudio-v3-theme-mode
```

`admin_api_key` is used by `apiRequest` as `X-API-Key`.

`agstudio-v3-theme-mode` stores `light`, `dark`, or `system`.

### 12.3 Settings page domains

Current UI settings domains:

1. Worker runtime display and future controls.
2. Worker Bilibili profile overrides.
3. AI provider registry.
4. Shared translation tier chain.

Only worker runtime display is currently connected to `sever`.

The other three require a backend settings contract before they should be fully enabled.

## 13. Integration strategy recommended from here

### Phase 1: Make the shell honest

- Disable or badge routes that still call legacy-only APIs.
- Keep Dashboard and Settings visible because they partially work.
- Add clear “not connected to sever yet” empty states to Upload Queue, Playlists, Browser Identities, Render Studio, Logs, Provider Manager.

### Phase 2: Move reads to `/api/v2`

- Dashboard workers: `/api/v2/workers`
- Dashboard metrics: `/api/v2/metrics`
- Dashboard jobs: `/api/v2/jobs`
- Settings system status: `/api/v2/system/status`
- Settings worker control: `/api/v2/worker-control`

### Phase 3: Define missing backend domains intentionally

Do not recreate all legacy endpoints blindly. Add only domains that belong in `sever`:

- `/api/v2/settings` for canonical runtime settings
- `/api/v2/render-profiles` if render profiles remain part of sever inputs
- `/api/v2/logs` if log viewing is needed
- `/api/v2/upload-queue` only if publishing/upload is in sever scope
- `/api/v2/browser-profiles` only if browser automation is in sever scope
- `/api/v2/playlists` only if playlist ingestion is in sever scope

### Phase 4: Remove legacy assumptions from frontend models

Once `/api/v2` contracts exist:

- Remove old `/api/...` paths.
- Remove fallback normalization for legacy settings keys.
- Rename frontend types to match backend response models.
- Add tests around `apiRequest`, route-specific adapters, and settings normalization.

## 14. Concrete next coding checklist

1. Add a `FeatureUnavailable` component.
2. Use it in routes that are legacy-only.
3. Replace Sidebar backend action buttons with disabled controls or `/api/v2/system/status` display.
4. Switch Dashboard to `/api/v2/workers`, `/api/v2/metrics`, and `/api/v2/jobs`.
5. Switch Settings worker display to `/api/v2/workers`.
6. Add Settings worker desired-count controls using `/api/v2/worker-control/{worker_name}`.
7. Decide the canonical backend schema for settings/provider/tier configuration.
8. Only after that, reconnect ProviderManager and tier save/test buttons.
9. Decide whether Render Studio profiles belong in `sever` or should remain outside.
10. Remove copied `dist/` and `node_modules/` from git tracking if they appear staged.

## 15. Known risks

- The frontend still contains many active legacy pages. Navigating to them may show request errors until they are disabled or reconnected.
- `frontend_v3/.env` sets `VITE_API_BASE_URL=http://localhost:8001`; when using `npm run dev` directly, this causes direct calls and will hit CORS unless backend CORS is added. Use `run.sh` for now, or clear `VITE_API_BASE_URL` for Vite proxy mode.
- `run.sh` depends on local Redis credentials in `/media/reup/Data_sv/SVRV/sever/.env`.
- Redis DB `2` is currently chosen because it was empty. If another service starts using DB `2`, pick another isolated DB and update `.env`.
- Sidebar system control buttons still point at missing legacy endpoints.
- Logs page still points at missing legacy log endpoints.

## 16. Verification commands

Backend tests:

```bash
cd /media/reup/Data_sv/SVRV/sever/sever && pytest -q
```

Frontend build:

```bash
cd /media/reup/Data_sv/SVRV/sever/frontend_v3 && npm run build
```

Run both:

```bash
/media/reup/Data_sv/SVRV/sever/run.sh
```

Smoke checks:

```bash
python - <<'PY'
import urllib.request
for url in ['http://localhost:8001/metrics', 'http://localhost:5173/workers', 'http://localhost:5173']:
    with urllib.request.urlopen(url, timeout=2) as response:
        print(url, response.status)
PY
```

Expected:

```text
http://localhost:8001/metrics 200
http://localhost:5173/workers 200
http://localhost:5173 200
```
