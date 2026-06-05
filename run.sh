#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$ROOT_DIR/sever"
FRONTEND_DIR="$ROOT_DIR/Fontend"

BACKEND_HOST="${BACKEND_HOST:-0.0.0.0}"
BACKEND_PORT="${BACKEND_PORT:-8001}"
FRONTEND_HOST="${FRONTEND_HOST:-0.0.0.0}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
COPILOT_PORT="${COPILOT_PORT:-8002}"
COPILOT_DIR="${COPILOT_DIR:-$ROOT_DIR/../copilot-server}"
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
  pydub
  deep-translator
  torch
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
)

if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

REDIS_HOST="${REDIS_HOST:-localhost}"
REDIS_PORT="${REDIS_PORT:-6379}"
REDIS_DB="${REDIS_DB:-2}"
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
  "$REDIS_SERVER_BIN" --daemonize yes --port "$REDIS_PORT" --bind "$REDIS_HOST" 2>&1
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
  echo "Creating backend Python environment at $BACKEND_VENV_DIR"
  python -m venv "$BACKEND_VENV_DIR"
fi

"$BACKEND_PYTHON" -m pip install --upgrade pip
  "$BACKEND_PYTHON" -m pip install "${BACKEND_DEPENDENCIES[@]}"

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
    print(f'WARNING: {len(missing)} critical module(s) not found: {', '.join(missing)}', file=sys.stderr)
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
_kill_port "Copilot" "$COPILOT_PORT"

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

# Close leftover terminal viewer windows and worker processes from previous runs
# before starting new ones.  Uses ps+grep (not pkill) to avoid self-matching.
orphan_cleanup() {
  # 1. Kill terminal viewer bash processes (gnome-terminal closes on child exit)
  local term_pids
  term_pids="$(ps -eo pid,args | grep "sever:" | grep -v grep | awk '{print $1}' || true)" || true
  if [[ -n "$term_pids" ]]; then
    echo "Closing $(echo "$term_pids" | wc -w) old terminal window(s)"
    kill -TERM $term_pids 2>/dev/null || true
  fi

  # 2. Kill orphan worker processes
  local worker_pids
  worker_pids="$(ps -eo pid,args | grep "sever\.runtime worker" | grep -v grep | awk '{print $1}' || true)" || true
  if [[ -n "$worker_pids" ]]; then
    echo "Killing $(echo "$worker_pids" | wc -w) orphan worker(s)"
    kill -TERM $worker_pids 2>/dev/null || true
    sleep 1
    local survivors
    survivors="$(ps -eo pid,args | grep "sever\.runtime worker" | grep -v grep | awk '{print $1}' || true)" || true
    if [[ -n "$survivors" ]]; then
      kill -KILL $survivors 2>/dev/null || true
    fi
  fi
}
orphan_cleanup

backend_pid=""
frontend_pid=""

_detect_terminal_emulator() {
  local candidate
  for candidate in gnome-terminal konsole xfce4-terminal mate-terminal lxterminal alacritty kitty xterm; do
    if command -v "$candidate" &>/dev/null; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

_launch_copilot_terminal() {
  local terminal title bash_cmd quoted_cmd
  terminal="$(_detect_terminal_emulator || true)"
  title="copilot-server"
  export COPILOT_DIR COPILOT_PORT
  export COPILOT_TERMINAL_TITLE="$title"
  export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
  bash_cmd='echo -ne "\033]0;${COPILOT_TERMINAL_TITLE}\007"; cd "$COPILOT_DIR" && PORT="$COPILOT_PORT" ./run.sh; exec bash'
  printf -v quoted_cmd "%q" "$bash_cmd"

  case "$terminal" in
    gnome-terminal)
      "$terminal" --title="$title" -- bash -c "$bash_cmd" 2>/dev/null
      ;;
    konsole)
      "$terminal" --title "$title" -e bash -c "$bash_cmd" 2>/dev/null
      ;;
    xfce4-terminal|mate-terminal|lxterminal)
      "$terminal" --title "$title" -e "bash -c $quoted_cmd" 2>/dev/null
      ;;
    alacritty)
      "$terminal" -t "$title" -e bash -c "$bash_cmd" 2>/dev/null
      ;;
    kitty)
      "$terminal" -T "$title" bash -c "$bash_cmd" 2>/dev/null
      ;;
    xterm)
      "$terminal" -T "$title" -e bash -c "$bash_cmd" 2>/dev/null &
      ;;
    *)
      echo "No supported terminal emulator found for Copilot; run manually: (cd '$COPILOT_DIR' && PORT='$COPILOT_PORT' ./run.sh)" >&2
      return 1
      ;;
  esac
}

cleanup() {
  local killed=0
  if [[ -n "$backend_pid" ]]; then
    kill "$backend_pid" 2>/dev/null && killed=1
  fi
  if [[ -n "$frontend_pid" ]]; then
    kill "$frontend_pid" 2>/dev/null && killed=1
  fi
  # Kill copilot server when sever shuts down
  local copilot_server_pid
  copilot_server_pid="$(lsof -tiTCP:"$COPILOT_PORT" -sTCP:LISTEN 2>/dev/null || true)"
  if [[ -n "$copilot_server_pid" ]]; then
    echo "Shutting down copilot server (pid=$copilot_server_pid)..."
    kill -TERM "$copilot_server_pid" 2>/dev/null || true
    sleep 1
    copilot_server_pid="$(lsof -tiTCP:"$COPILOT_PORT" -sTCP:LISTEN 2>/dev/null || true)"
    if [[ -n "$copilot_server_pid" ]]; then
      kill -KILL "$copilot_server_pid" 2>/dev/null || true
    fi
  fi
  # Close copilot terminal window
  for wid in $(xdotool search --name "copilot-server" 2>/dev/null); do
    xdotool windowclose "$wid" 2>/dev/null || true
  done
  # Give processes time to shut down gracefully (worker kill timeout is 5s)
  [[ "$killed" -eq 1 ]] && sleep 3
  # Kill any lingering worker processes that survived parent shutdown
  local leftover
  leftover="$(ps -eo pid,args | grep "sever\.runtime worker" | grep -v grep | awk '{print $1}' || true)" || true
  if [[ -n "$leftover" ]]; then
    kill -TERM $leftover 2>/dev/null || true
    sleep 1
    leftover="$(ps -eo pid,args | grep "sever\.runtime worker" | grep -v grep | awk '{print $1}' || true)" || true
    if [[ -n "$leftover" ]]; then
      kill -KILL $leftover 2>/dev/null || true
    fi
  fi
  # Close any lingering terminal viewer windows (sever workers + copilot)
  for wid in $(xdotool search --name "sever:" 2>/dev/null; xdotool search --name "copilot-server" 2>/dev/null); do
    xdotool windowclose "$wid" 2>/dev/null || true
  done
  # Fallback: kill bash processes showing sever: or copilot-server titles
  local term_pids
  term_pids="$(ps -eo pid,args | grep -E "sever:|copilot-server" | grep -v grep | awk '{print $1}' || true)" || true
  if [[ -n "$term_pids" ]]; then
    kill -TERM $term_pids 2>/dev/null || true
  fi
  wait "$backend_pid" "$frontend_pid" 2>/dev/null || true
}

trap cleanup EXIT INT TERM

_wait_for_backend() {
  local url="http://127.0.0.1:$BACKEND_PORT/api/v2/playlists"
  local i
  for i in {1..240}; do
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
(cd "$FRONTEND_DIR" && VITE_API_BASE_URL="${VITE_API_BASE_URL:-}" \
  npm run dev -- --host "$FRONTEND_HOST" --port "$FRONTEND_PORT" --strictPort) &
frontend_pid=$!

if [[ -x "$COPILOT_DIR/run.sh" ]]; then
  echo "Opening copilot server terminal for http://127.0.0.1:$COPILOT_PORT"
  _launch_copilot_terminal || true
else
  echo "Copilot server script not found at $COPILOT_DIR/run.sh — skipping" >&2
fi

wait -n "$backend_pid" "$frontend_pid"
cleanup
