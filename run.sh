#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
BACKEND_DIR="$ROOT_DIR/sever"
FRONTEND_DIR="$ROOT_DIR/fontend_v3"

BACKEND_HOST="${BACKEND_HOST:-0.0.0.0}"
BACKEND_PORT="${BACKEND_PORT:-18001}"
FRONTEND_HOST="${FRONTEND_HOST:-0.0.0.0}"
FRONTEND_PORT="${FRONTEND_PORT:-15173}"
ENV_FILE="${ENV_FILE:-$ROOT_DIR/.env}"
BACKEND_VENV_DIR="${BACKEND_VENV_DIR:-$ROOT_DIR/.venv}"
BACKEND_PYTHON="$BACKEND_VENV_DIR/bin/python"
BACKEND_DEPENDENCIES=(
  fastapi
  uvicorn
  redis
  pydantic
  requests
  httpx
  aiohttp
  av
  pydub
  deep-translator
  torch
  torchaudio
  funasr
  psutil
  cryptography
  DrissionPage
  Pillow
  edge-tts
  gTTS
  websocket-client
  demucs
  torchcodec
  piper-tts
  playwright
  selenium
)

ulimit -n 65535 2>/dev/null || true

if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

export SEVER_ALLOW_FFMPEG_CPU_FALLBACK="${SEVER_ALLOW_FFMPEG_CPU_FALLBACK:-false}"

REDIS_HOST="${REDIS_HOST:-127.0.0.1}"
REDIS_PORT="${REDIS_PORT:-6379}"
REDIS_DB="${REDIS_DB:-0}"
if [[ -z "${REDIS_URL:-}" && -n "${REDIS_PASSWORD:-}" ]]; then
  REDIS_URL="redis://:${REDIS_PASSWORD}@${REDIS_HOST}:${REDIS_PORT}/${REDIS_DB}"
else
  REDIS_URL="${REDIS_URL:-redis://${REDIS_HOST}:${REDIS_PORT}/${REDIS_DB}}"
fi

REDIS_SERVER_BIN="${REDIS_SERVER_BIN:-$(command -v redis-server || true)}"
REDIS_CLI_BIN="${REDIS_CLI_BIN:-$(command -v redis-cli || true)}"
_ensure_redis() {
  if [[ -n "$REDIS_CLI_BIN" && -x "$REDIS_CLI_BIN" ]] && "$REDIS_CLI_BIN" -h "$REDIS_HOST" -p "$REDIS_PORT" ping &>/dev/null; then
    return
  fi
  if timeout 1 bash -c "</dev/tcp/$REDIS_HOST/$REDIS_PORT" &>/dev/null; then
    return
  fi
  if [[ -z "$REDIS_SERVER_BIN" || ! -x "$REDIS_SERVER_BIN" ]]; then
    echo "ERROR: Redis is not running on $REDIS_HOST:$REDIS_PORT and redis-server was not found." >&2
    echo "  Install/start Redis, or set REDIS_SERVER_BIN=/path/to/redis-server." >&2
    exit 1
  fi
  echo "Starting Redis on $REDIS_HOST:$REDIS_PORT ..."
  "$REDIS_SERVER_BIN" --daemonize yes --port "$REDIS_PORT" --bind "$REDIS_HOST" --maxmemory 8gb --maxmemory-policy noeviction 2>&1
  sleep 1
  if [[ -n "$REDIS_CLI_BIN" && -x "$REDIS_CLI_BIN" ]] && ! "$REDIS_CLI_BIN" -h "$REDIS_HOST" -p "$REDIS_PORT" ping &>/dev/null; then
    echo "ERROR: Failed to start Redis on $REDIS_HOST:$REDIS_PORT" >&2
    exit 1
  fi
  echo "Redis started."
}
_ensure_redis

if [[ ! -d "$BACKEND_DIR" ]]; then
  echo "Backend directory not found: $BACKEND_DIR" >&2
  exit 1
fi

if [[ ! -d "$FRONTEND_DIR" ]]; then
  echo "Frontend directory not found: $FRONTEND_DIR" >&2
  exit 1
fi

if [[ ! -x "$BACKEND_PYTHON" ]]; then
  if [[ "${SEVER_INSTALL_DEPENDENCIES:-true}" != "true" ]]; then
    echo "Existing Python environment is required when dependency installation is disabled." >&2
    exit 1
  fi
  echo "Creating backend Python environment at $BACKEND_VENV_DIR"
  python -m venv "$BACKEND_VENV_DIR"
fi

if [[ "${SEVER_INSTALL_DEPENDENCIES:-true}" == "true" ]]; then
  "$BACKEND_PYTHON" -m pip install --upgrade pip
  "$BACKEND_PYTHON" -m pip install "${BACKEND_DEPENDENCIES[@]}"
fi

echo "Verifying backend Python environment at $BACKEND_PYTHON ..."
"$BACKEND_PYTHON" -c "
import sys, importlib

CRITICAL_MODULES = {
    'fastapi', 'uvicorn', 'redis', 'pydantic', 'requests', 'httpx',
    'PIL', 'torch', 'funasr', 'pydub', 'DrissionPage', 'edge_tts',
    'gtts', 'cryptography', 'psutil', 'websocket',
}

missing = []
for mod in sorted(CRITICAL_MODULES):
    try:
        importlib.import_module(mod)
    except ImportError:
        missing.append(mod)
if missing:
    missing_names = ', '.join(missing)
    print(f'WARNING: {len(missing)} critical module(s) not found: {missing_names}', file=sys.stderr)
    print('The affected workers (STT, TTS, etc.) may fail at runtime.', file=sys.stderr)
else:
    print('All critical modules verified.')
" 2>&1 || echo "  (non-fatal: import check failed)"

# Ensure FFmpeg shared libraries are resolvable for torchcodec.
# The av package bundles FFmpeg libs with hashed SONAMEs; create symlinks
# with standard names so torchcodec's bundled loaders can find them.
_AV_LIBS="$BACKEND_VENV_DIR/lib/python3.12/site-packages/av.libs"
if [[ -d "$_AV_LIBS" ]]; then
  for _f in "$_AV_LIBS"/libavutil-*.so.*; do
    _soname=$(basename "$_f" | sed 's/-[a-f0-9]*//')
    _major=$(echo "$_soname" | grep -oP '\.so\.\K[0-9]+' || true)
    _base=$(echo "$_soname" | sed 's/\.so\..*/.so/')
    [[ -z "$_major" ]] && continue
    [[ -e "$_AV_LIBS/${_base}.${_major}" ]] && continue
    ln -sf "$(basename "$_f")" "$_AV_LIBS/${_base}.${_major}"
  done
fi

export LD_LIBRARY_PATH="$_AV_LIBS${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

_kill_port() {
  local label="$1" port="$2"
  local pids
  pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
  [[ -z "$pids" ]] && return
  # Refuse to signal a listener belonging to another checkout or service.
  "$BACKEND_PYTHON" - "$ROOT_DIR" $pids <<'PY'
import pathlib, sys, psutil
root = pathlib.Path(sys.argv[1]).resolve()
for value in sys.argv[2:]:
    try:
        cwd = pathlib.Path(psutil.Process(int(value)).cwd()).resolve()
        if cwd not in (root, root / 'fontend_v3'):
            raise RuntimeError(f'Port listener {value} belongs to another application: {cwd}')
    except psutil.NoSuchProcess:
        pass
PY
  echo "$label port $port in use. Stopping: $pids"
  kill -TERM $pids 2>/dev/null || true
  sleep 1
  pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
  if [[ -n "$pids" ]]; then
    echo "$label port $port still busy. Force killing: $pids"
    kill -KILL $pids 2>/dev/null || true
  fi
}

_kill_port "Backend" "$BACKEND_PORT"
_kill_port "Frontend" "$FRONTEND_PORT"

mkdir -p "$ROOT_DIR/logs"

# Cleanup deletes Redis jobs and output files. Opt in explicitly.
if [[ "${SEVER_RUN_CLEANUP:-false}" == "true" && "${SEVER_SKIP_CLEANUP:-true}" != "true" ]]; then
  echo "Running cleanup (set SEVER_RUN_CLEANUP=false or SEVER_SKIP_CLEANUP=true to skip)..."
  "$ROOT_DIR/scripts/cleanup.sh" 2>/dev/null || echo "  cleanup skipped (first run?)"
fi

if [[ ! -d "$FRONTEND_DIR/node_modules" ]]; then
  echo "Installing frontend dependencies..."
  (cd "$FRONTEND_DIR" && npm install)
fi

# Reuse checkout-scoped worker ownership checks at startup and shutdown.
orphan_cleanup() {
  PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}" "$BACKEND_PYTHON" -c \
    'from sever.control.process_manager import adopt_orphan_workers; adopt_orphan_workers()'
}
orphan_cleanup

backend_pid=""
frontend_pid=""

cleanup() {
  local killed=0
  if [[ -n "${backend_pid:-}" ]]; then
    kill "$backend_pid" 2>/dev/null && killed=1
  fi
  if [[ -n "${frontend_pid:-}" ]]; then
    kill "$frontend_pid" 2>/dev/null && killed=1
  fi
  # Give processes time to shut down gracefully (worker kill timeout is 5s)
  [[ "$killed" -eq 1 ]] && sleep 3
  orphan_cleanup || true
  if [[ -n "${backend_pid:-}" ]]; then
    wait "$backend_pid" 2>/dev/null || true
  fi
  if [[ -n "${frontend_pid:-}" ]]; then
    wait "$frontend_pid" 2>/dev/null || true
  fi
}

trap cleanup EXIT INT TERM

_wait_for_backend() {
  local url="http://127.0.0.1:$BACKEND_PORT/api/v2/playlists"
  local i
  for i in {1..600}; do
    if ! kill -0 "$backend_pid" 2>/dev/null; then
      echo "Backend exited before becoming ready." >&2
      exit 1
    fi
    if "$BACKEND_PYTHON" - "$url" <<'PY' >/dev/null 2>&1
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=1) as r:
        raise SystemExit(0 if r.status < 500 else 1)
except Exception:
    raise SystemExit(1)
PY
    then
      return
    fi
    sleep 0.5
  done
  echo "Backend not ready on port $BACKEND_PORT." >&2
  exit 1
}

# Mở terminal cho mỗi worker. orphan_cleanup sẽ đóng chúng khi start lại.
# Tắt bằng: SEVER_WORKER_CONSOLE=false ./run.sh

echo "Starting backend on http://$BACKEND_HOST:$BACKEND_PORT"
PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}" REDIS_URL="$REDIS_URL" \
  LD_LIBRARY_PATH="${LD_LIBRARY_PATH}" \
  SEVER_WORKER_CONSOLE="${SEVER_WORKER_CONSOLE:-true}" \
  "$BACKEND_PYTHON" -m sever.runtime stack --host "$BACKEND_HOST" --port "$BACKEND_PORT" &
backend_pid=$!

_wait_for_backend

echo "Starting frontend on http://$FRONTEND_HOST:$FRONTEND_PORT"
(
  cd "$FRONTEND_DIR"
  if [[ "${SEVER_FRONTEND_MODE:-dev}" == "production" ]]; then
    if [[ ! -f dist/index.html ]]; then
      echo "Production frontend is missing: build fontend_v3 before starting." >&2
      exit 1
    fi
    VITE_BACKEND_PROXY_TARGET="http://127.0.0.1:$BACKEND_PORT" \
      npm run preview -- --host "$FRONTEND_HOST" --port "$FRONTEND_PORT" --strictPort
  else
    VITE_BACKEND_PROXY_TARGET="http://127.0.0.1:$BACKEND_PORT" \
      npm run dev -- --host "$FRONTEND_HOST" --port "$FRONTEND_PORT"
  fi
) &
frontend_pid=$!

wait "$backend_pid" "$frontend_pid"
