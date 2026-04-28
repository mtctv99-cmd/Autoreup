#!/usr/bin/env bash
# Script to launch pipeline workers in separate terminal windows for monitoring.
# This mimics the "legacy" behavior while using the new sever_v2 runtime.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHONPATH="$ROOT_DIR"

# List of pipeline workers to monitor
PIPELINE_WORKERS=(
    "job_init"
    "metadata"
    "download"
    "audio_chunk"
    "stt"
    "translate"
    "tts"
    "qc"
    "video_clip"
    "segment_render"
    "merge"
    "publish"
)

# Control workers (optional, uncomment if needed)
CONTROL_WORKERS=(
    "watcher"
    "observer"
    "recovery"
)

echo "🚀 Starting pipeline workers in separate terminals..."

for worker in "${PIPELINE_WORKERS[@]}"; do
    echo "  -> Launching $worker..."
    # We source .env inside the terminal bash command to ensure all environment variables are present
    gnome-terminal --title="[SEVER-V2] Worker: $worker" -- bash -c "cd '$ROOT_DIR' && set -a && [ -f .env ] && source .env && set +a && PYTHONPATH='$ROOT_DIR' python3 -m sever.runtime worker $worker; exec bash" 2>/dev/null || {
        echo "  ❌ Failed to launch gnome-terminal for $worker. Trying xterm..."
        xterm -T "Worker: $worker" -e "cd '$ROOT_DIR' && set -a && [ -f .env ] && source .env && set +a && PYTHONPATH='$ROOT_DIR' python3 -m sever.runtime worker $worker; bash" &
    }
done

echo "✅ All pipeline workers requested."
echo "💡 Note: You still need to run the API and Supervisor (e.g., via ./run.sh or python3 -m sever.runtime stack)"
