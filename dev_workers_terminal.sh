#!/usr/bin/env bash
# Script to launch pipeline + control workers in separate terminal windows for monitoring.
# Usage:
#   ./dev_workers_terminal.sh                          # 1 instance per worker type
#   ./dev_workers_terminal.sh --scale stt=5 tts=3      # scale specific workers
#   ./dev_workers_terminal.sh --scale-all 2             # scale ALL workers to 2

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHONPATH="$ROOT_DIR"
BACKEND_VENV_DIR="${BACKEND_VENV_DIR:-$ROOT_DIR/.venv}"
BACKEND_PYTHON="$BACKEND_VENV_DIR/bin/python"

# ---- Configurable defaults ----
# Pipeline workers and their default instance counts
declare -A SCALE_MAP=(
    ["job_init"]=1
    ["metadata"]=1
    ["download"]=1
    ["audio_chunk"]=1
    ["stt"]=1
    ["translate"]=1
    ["tts"]=1
    ["overlay_chunk"]=1
    ["publish"]=1
)

# Control workers (always 1 instance each except watcher)
CONTROL_WORKERS=(
    "watcher"
    "observer"
    "recovery"
)

# ---- Parse arguments ----
SCALE_ALL=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --scale)
            shift
            while [[ $# -gt 0 && "$1" != -* ]]; do
                key="${1%%=*}"
                val="${1#*=}"
                if [[ "$val" == "$1" ]]; then
                    echo "ERROR: --scale requires key=value format (e.g. stt=5)"
                    exit 1
                fi
                SCALE_MAP["$key"]="$val"
                shift
            done
            ;;
        --scale-all)
            SCALE_ALL="$2"
            shift 2
            ;;
        *)
            echo "Usage: $0 [--scale stt=5 tts=3 ...] [--scale-all N]"
            exit 1
            ;;
    esac
done

if [[ -n "$SCALE_ALL" ]]; then
    for key in "${!SCALE_MAP[@]}"; do
        SCALE_MAP["$key"]="$SCALE_ALL"
    done
fi

# ---- Launch workers ----
if [[ ! -x "$BACKEND_PYTHON" ]]; then
    echo "ERROR: backend Python not found: $BACKEND_PYTHON" >&2
    echo "Run ./run.sh once to create/install the backend environment." >&2
    exit 1
fi

echo "Starting workers in separate terminals..."
TERMINAL_CMD="gnome-terminal"

# Detect available terminal emulator
for candidate in gnome-terminal konsole xfce4-terminal mate-terminal xterm; do
    if command -v "$candidate" &>/dev/null; then
        TERMINAL_CMD="$candidate"
        break
    fi
done

_launch_one() {
    local name="$1" instance="$2" total="$3" env_preamble="$4"
    local title="[SEVER] $name"
    [[ "$total" -gt 1 ]] && title="[SEVER] $name #$instance"
    local bash_cmd="cd '$ROOT_DIR' && ${env_preamble} PYTHONPATH='$ROOT_DIR' '$BACKEND_PYTHON' -m sever.runtime worker $name; exec bash"

    case "$TERMINAL_CMD" in
        gnome-terminal)
            if "$TERMINAL_CMD" --title="$title" -- bash -c "$bash_cmd" 2>/dev/null; then
                echo "  -> $title"
            else
                echo "  !! Failed to launch $title"
            fi
            ;;
        konsole)
            if "$TERMINAL_CMD" --title="$title" -e bash -c "$bash_cmd" 2>/dev/null; then
                echo "  -> $title"
            else
                echo "  !! Failed to launch $title"
            fi
            ;;
        xfce4-terminal|mate-terminal)
            if "$TERMINAL_CMD" --title="$title" -e "bash -c '$bash_cmd'" 2>/dev/null; then
                echo "  -> $title"
            else
                echo "  !! Failed to launch $title"
            fi
            ;;
        xterm)
            "$TERMINAL_CMD" -T "$title" -e "bash -c '$bash_cmd'" &
            echo "  -> $title (background)"
            ;;
    esac
}

ENV_PREAMBLE="set -a && [ -f .env ] && source .env 2>/dev/null; set +a;"

# Pipeline workers
for worker in "${!SCALE_MAP[@]}"; do
    count="${SCALE_MAP[$worker]}"
    for ((i=1; i<=count; i++)); do
        _launch_one "$worker" "$i" "$count" "$ENV_PREAMBLE"
    done
done

# Control workers
for worker in "${CONTROL_WORKERS[@]}"; do
    _launch_one "$worker" 1 1 "$ENV_PREAMBLE"
done

echo "Done. All workers launched."
echo "Note: You still need the API/Supervisor (run.sh or $BACKEND_PYTHON -m sever.runtime stack)"
