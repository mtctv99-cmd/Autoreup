#!/bin/sh
# Run with the worker environment exported. No API, DB or external traffic.
set -eu
: "${PGRUST_LAMA_BIN:?}" "${PGRUST_LAMA_MODEL:?}" "${ORT_DYLIB_PATH:?}"
test -x "$PGRUST_LAMA_BIN" && test -s "$PGRUST_LAMA_MODEL" && test -s "$ORT_DYLIB_PATH" || exit 1
work=$(mktemp -d)
trap 'rm -f "$work/image.png" "$work/mask.png" "$work/output.png"; rmdir "$work"' EXIT
ffmpeg -nostdin -v error -f lavfi -i testsrc2=size=512x512 -frames:v 1 -threads 1 "$work/image.png"
ffmpeg -nostdin -v error -f lavfi -i color=black:size=512x512 -vf drawbox=x=190:y=350:w=120:h=40:color=white:t=fill -frames:v 1 -threads 1 "$work/mask.png"
"$PGRUST_LAMA_BIN" "$PGRUST_LAMA_MODEL" "$work/image.png" "$work/mask.png" "$work/output.png"
test "$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=s=x:p=0 "$work/output.png")" = 512x512
