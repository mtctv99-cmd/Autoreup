#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FRONTEND_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROJECT_ROOT="$(cd "${FRONTEND_DIR}/.." && pwd)"
BACKEND_LOG="/tmp/antigravity-backend.log"
API_PORT="8000"
REDIS_PORT="6379"
REDIS_CONTAINER="antigravity-dev-redis"

ensure_redis() {
    if ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":${REDIS_PORT}$"; then
        echo "Redis is already listening on port ${REDIS_PORT}"
        return
    fi

    if ! command -v docker >/dev/null 2>&1; then
        echo "Redis is not running and Docker is unavailable."
        exit 1
    fi

    if ! docker info >/dev/null 2>&1; then
        echo "Docker is installed but the daemon is not running."
        exit 1
    fi

    existing_state="$(docker inspect -f '{{.State.Running}}' "${REDIS_CONTAINER}" 2>/dev/null || true)"
    if [ "${existing_state}" = "true" ]; then
        echo "Redis container ${REDIS_CONTAINER} is already running"
        return
    fi

    if [ -n "${existing_state}" ]; then
        echo "Starting existing Redis container ${REDIS_CONTAINER}..."
        docker start "${REDIS_CONTAINER}" >/dev/null
    else
        echo "Starting Redis container ${REDIS_CONTAINER}..."
        docker run -d \
            --name "${REDIS_CONTAINER}" \
            -p "${REDIS_PORT}:6379" \
            redis:6-alpine \
            redis-server --appendonly yes >/dev/null
    fi

    for _ in {1..20}; do
        if ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":${REDIS_PORT}$"; then
            echo "Redis is ready on 127.0.0.1:${REDIS_PORT}"
            return
        fi
        sleep 0.5
    done

    echo "Redis failed to start on port ${REDIS_PORT}"
    exit 1
}

cd "${PROJECT_ROOT}"

ensure_redis

echo "Starting backend via start_all.sh..."
bash ./start_all.sh >"${BACKEND_LOG}" 2>&1 &
BACKEND_PID=$!

echo "Waiting for backend on port ${API_PORT}..."
for _ in {1..16}; do
    if ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":${API_PORT}$"; then
        echo "Backend is ready on http://localhost:${API_PORT}"
        cd "${FRONTEND_DIR}"
        echo "Starting Vite frontend..."
        exec vite
    fi

    if ! kill -0 "${BACKEND_PID}" 2>/dev/null; then
        break
    fi

    sleep 0.5
done

echo "Backend failed to start. Recent log output:"
if [ -f "${BACKEND_LOG}" ]; then
    sed -n '1,160p' "${BACKEND_LOG}"
else
    echo "No backend log found at ${BACKEND_LOG}"
fi

exit 1
