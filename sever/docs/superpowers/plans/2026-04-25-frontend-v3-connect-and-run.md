# Frontend v3 Connect and Run Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `/media/reup/Data_sv/SVRV/sever/frontend_v3` connect to the current `sever` backend and add a top-level runner that starts backend and frontend together.

**Architecture:** Keep backend changes minimal and avoid adding legacy compatibility endpoints. Point the frontend dev proxy/env at the current backend port `8001`, prevent legacy-only pages from hammering missing endpoints, and add a root `run.sh` orchestration script outside the Python package. Use current backend API as the source of truth while leaving deeper server/API cleanup for the next phase.

**Tech Stack:** Python/FastAPI backend (`python -m sever.runtime api`), React/Vite frontend (`npm run dev`), Bash runner.

---

## File Structure

- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/vite.config.ts` — proxy `/api`, `/jobs`, `/workers`, `/metrics` to backend port `8001`.
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/.env.example` — document `VITE_API_BASE_URL=http://localhost:8001`.
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/.env` — point local frontend at `http://localhost:8001` for direct browser calls.
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/lib/api.ts` — default production fallback to `8001` and expose a typed helper for unavailable legacy features.
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/pages/DashboardPage.tsx` — switch the initial dashboard calls to endpoints that exist in sever where practical, and isolate unavailable legacy panels.
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/pages/SettingsPage.tsx` — stop automatic calls to legacy settings/provider/profile endpoints during initial load.
- Create: `/media/reup/Data_sv/SVRV/sever/run.sh` — start backend and frontend together with cleanup on exit.

### Task 1: Point frontend development at sever backend

**Files:**
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/vite.config.ts`
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/.env.example`
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/.env`
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/lib/api.ts`

- [ ] **Step 1: Read current config files**

Run:
```bash
python - <<'PY'
from pathlib import Path
for path in [
    '/media/reup/Data_sv/SVRV/sever/frontend_v3/vite.config.ts',
    '/media/reup/Data_sv/SVRV/sever/frontend_v3/.env.example',
    '/media/reup/Data_sv/SVRV/sever/frontend_v3/.env',
    '/media/reup/Data_sv/SVRV/sever/frontend_v3/src/lib/api.ts',
]:
    print(f'--- {path} ---')
    print(Path(path).read_text())
PY
```
Expected: files show old port `5678` or `8000`.

- [ ] **Step 2: Update Vite proxy**

Replace `/media/reup/Data_sv/SVRV/sever/frontend_v3/vite.config.ts` with:
```ts
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const backendTarget = process.env.VITE_BACKEND_PROXY_TARGET || 'http://localhost:8001'
const backendWsTarget = backendTarget.replace(/^http/, 'ws')

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': {
        target: backendTarget,
        changeOrigin: true,
      },
      '/jobs': {
        target: backendTarget,
        changeOrigin: true,
      },
      '/workers': {
        target: backendTarget,
        changeOrigin: true,
      },
      '/metrics': {
        target: backendTarget,
        changeOrigin: true,
      },
      '/ws': {
        target: backendWsTarget,
        ws: true,
      },
    },
  },
})
```

- [ ] **Step 3: Update frontend env examples**

Set `/media/reup/Data_sv/SVRV/sever/frontend_v3/.env.example` to:
```env
# API base URL for direct browser requests.
# Leave VITE_API_BASE_URL empty during Vite dev if you want same-origin proxying.
VITE_API_BASE_URL=http://localhost:8001

# Optional admin API key if backend auth is enabled.
VITE_API_KEY=
```

Set `/media/reup/Data_sv/SVRV/sever/frontend_v3/.env` to:
```env
VITE_API_BASE_URL=http://localhost:8001
```

- [ ] **Step 4: Update API default fallback**

In `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/lib/api.ts`, change the production fallback from:
```ts
return 'http://localhost:5678';
```
to:
```ts
return 'http://localhost:8001';
```

- [ ] **Step 5: Verify no hardcoded old backend port remains in frontend source/config**

Run:
```bash
grep -R "localhost:5678\|localhost:8000" -n /media/reup/Data_sv/SVRV/sever/frontend_v3/src /media/reup/Data_sv/SVRV/sever/frontend_v3/vite.config.ts /media/reup/Data_sv/SVRV/sever/frontend_v3/.env* || true
```
Expected: no matches.

### Task 2: Stop initial frontend load from calling missing legacy endpoints

**Files:**
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/pages/DashboardPage.tsx`
- Modify: `/media/reup/Data_sv/SVRV/sever/frontend_v3/src/pages/SettingsPage.tsx`

- [ ] **Step 1: Locate startup API calls**

Run:
```bash
grep -R "apiRequest" -n /media/reup/Data_sv/SVRV/sever/frontend_v3/src/pages/DashboardPage.tsx /media/reup/Data_sv/SVRV/sever/frontend_v3/src/pages/SettingsPage.tsx
```
Expected: Dashboard and Settings show calls to legacy endpoints like `/api/providers`, `/api/settings`, `/api/profiles/browser`, `/api/render-profiles`.

- [ ] **Step 2: Keep only server-ready calls in Dashboard initial load**

Edit `DashboardPage.tsx` so the initial dashboard loading path uses existing backend endpoints only:
```ts
const [statsResult, workersResult] = await Promise.allSettled([
  apiRequest<JobStats>('/metrics'),
  apiRequest<{ workers: WorkerData[] }>('/workers/'),
]);
```
For data currently loaded from `/api/render-profiles`, `/api/profiles/voices`, and `/api/profiles/browser`, initialize empty arrays instead of calling the backend during page load.

- [ ] **Step 3: Disable Dashboard create actions that depend on unavailable legacy endpoints**

For buttons/forms that submit to `/api/playlists`, `/api/short-films`, or `/api/jobs/` with old payloads, make the handler set a visible error message:
```ts
setError('Chức năng này chưa được nối với API sever mới.');
```
Do not call those endpoints until a new API contract is defined.

- [ ] **Step 4: Keep Settings worker calls and skip unavailable settings calls**

Edit `SettingsPage.tsx` so initial load only calls `/workers/` for now:
```ts
const workersResponse = await apiRequest<{ workers: WorkerItem[] }>('/workers/');
setWorkers(workersResponse.workers || []);
setProviders([]);
setSettings(null);
setSystemProfiles([]);
```

- [ ] **Step 5: Disable Settings actions for legacy-only endpoints**

For handlers that call `/api/providers`, `/api/settings`, or `/api/profiles/browser`, replace the backend call with a visible message:
```ts
setMessage('Chức năng này chưa được nối với API sever mới.');
```
Leave worker start/stop/scale actions only if they call endpoints that exist in the current backend; otherwise disable them too.

- [ ] **Step 6: Run frontend build**

Run:
```bash
cd /media/reup/Data_sv/SVRV/sever/frontend_v3 && npm run build
```
Expected: TypeScript and Vite build pass.

### Task 3: Add top-level run.sh

**Files:**
- Create: `/media/reup/Data_sv/SVRV/sever/run.sh`

- [ ] **Step 1: Create the runner script**

Create `/media/reup/Data_sv/SVRV/sever/run.sh`:
```bash
#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$ROOT_DIR/sever"
FRONTEND_DIR="$ROOT_DIR/frontend_v3"

BACKEND_HOST="${BACKEND_HOST:-0.0.0.0}"
BACKEND_PORT="${BACKEND_PORT:-8001}"
FRONTEND_HOST="${FRONTEND_HOST:-0.0.0.0}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
REDIS_URL="${REDIS_URL:-redis://localhost:6379}"

backend_pid=""
frontend_pid=""

cleanup() {
  if [[ -n "$frontend_pid" ]] && kill -0 "$frontend_pid" 2>/dev/null; then
    kill "$frontend_pid" 2>/dev/null || true
  fi
  if [[ -n "$backend_pid" ]] && kill -0 "$backend_pid" 2>/dev/null; then
    kill "$backend_pid" 2>/dev/null || true
  fi
}

trap cleanup EXIT INT TERM

if [[ ! -d "$BACKEND_DIR" ]]; then
  echo "Backend directory not found: $BACKEND_DIR" >&2
  exit 1
fi

if [[ ! -d "$FRONTEND_DIR" ]]; then
  echo "Frontend directory not found: $FRONTEND_DIR" >&2
  exit 1
fi

if [[ ! -d "$FRONTEND_DIR/node_modules" ]]; then
  echo "Installing frontend dependencies..."
  (cd "$FRONTEND_DIR" && npm install)
fi

echo "Starting sever backend on http://$BACKEND_HOST:$BACKEND_PORT"
(
  cd "$BACKEND_DIR/.."
  REDIS_URL="$REDIS_URL" python -m sever.runtime api --host "$BACKEND_HOST" --port "$BACKEND_PORT"
) &
backend_pid=$!

echo "Starting frontend_v3 on http://$FRONTEND_HOST:$FRONTEND_PORT"
(
  cd "$FRONTEND_DIR"
  VITE_API_BASE_URL="${VITE_API_BASE_URL:-http://localhost:$BACKEND_PORT}" npm run dev -- --host "$FRONTEND_HOST" --port "$FRONTEND_PORT"
) &
frontend_pid=$!

wait -n "$backend_pid" "$frontend_pid"
```

- [ ] **Step 2: Make script executable**

Run:
```bash
chmod +x /media/reup/Data_sv/SVRV/sever/run.sh
```
Expected: script becomes executable.

- [ ] **Step 3: Validate script syntax**

Run:
```bash
bash -n /media/reup/Data_sv/SVRV/sever/run.sh
```
Expected: no output and exit code 0.

### Task 4: Smoke test backend and frontend together

**Files:**
- No source changes unless the smoke test reveals a concrete issue.

- [ ] **Step 1: Run Python tests**

Run:
```bash
cd /media/reup/Data_sv/SVRV/sever/sever && pytest -q
```
Expected: all tests pass.

- [ ] **Step 2: Start both apps**

Run:
```bash
/media/reup/Data_sv/SVRV/sever/run.sh
```
Expected: backend starts on `8001`; frontend starts on `5173`.

- [ ] **Step 3: Open frontend in browser**

Open:
```text
http://localhost:5173
```
Expected: app shell loads and Dashboard/Settings do not crash.

- [ ] **Step 4: Confirm old backend is not used**

In browser network/devtools or terminal logs, confirm there are no requests to:
```text
localhost:5678
```
Expected: zero requests to old backend port.

---

## Self-Review

- Spec coverage: the plan connects frontend to backend, stops obvious legacy endpoint calls during initial load, adds `run.sh`, and validates both apps.
- Placeholder scan: no TBD/TODO placeholders remain.
- Type consistency: frontend types are kept in existing files; backend command matches CLAUDE.md `python -m sever.runtime api` with host/port options expected from current runtime CLI.
