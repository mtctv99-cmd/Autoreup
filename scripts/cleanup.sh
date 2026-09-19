#!/usr/bin/env bash
# Script dọn dẹp file tạm, scratch files cũ để giải phóng dung lượng ổ đĩa
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "=== Running disk cleanup ==="

# 1. Dọn dẹp scratch dir
SCRATCH_DIRS=(
  "$ROOT_DIR/data/scratch"
  "/dev/shm/sever_v2/tmp"
  "/tmp/sever_concat"
  "/tmp/sever_overlay"
  "/tmp/sever_tts"
)

for sdir in "${SCRATCH_DIRS[@]}"; do
  if [[ -d "$sdir" ]]; then
    echo "Cleaning old scratch files in $sdir (older than 24h)..."
    find "$sdir" -type f -mtime +1 -delete 2>/dev/null || true
    find "$sdir" -type d -empty -delete 2>/dev/null || true
  fi
done

# 2. Xóa các file .tmp hoặc orphaned faststart mp4
if [[ -d "$ROOT_DIR/output" ]]; then
  echo "Cleaning leftover .tmp files in output..."
  find "$ROOT_DIR/output" -name "*.tmp*" -mtime +1 -delete 2>/dev/null || true
fi

echo "=== Disk cleanup complete ==="
