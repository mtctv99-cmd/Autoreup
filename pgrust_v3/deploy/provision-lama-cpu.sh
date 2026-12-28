#!/bin/sh
# Stage only the known local ONNX Runtime distribution and model, offline.
set -eu
if [ "$#" -ne 3 ] || [ "$(uname -sm)" != 'Linux x86_64' ]; then
    echo 'Linux x86_64: provision-lama-cpu.sh /path/lama_fp32.onnx /path/onnxruntime /absolute/new-directory' >&2
    exit 2
fi
case "$3" in /*) ;; *) exit 2;; esac
manifest=$(realpath "$(dirname "$0")/lama-cpu.sha256")
umask 077
mkdir "$3"
install -m 0600 "$1" "$3/lama_fp32.onnx"
for name in libonnxruntime.so.1.32.0 libonnxruntime_providers_shared.so; do
    install -m 0600 "$2/capi/$name" "$3/$name"
done
for name in LICENSE ThirdPartyNotices.txt; do
    install -m 0600 "$2/$name" "$3/$name"
done
cd "$3"
sha256sum --check "$manifest"
install -m 0600 "$manifest" SHA256.txt
printf 'PGRUST_LAMA_MODEL=%s/lama_fp32.onnx\nORT_DYLIB_PATH=%s/libonnxruntime.so.1.32.0\nPGRUST_LAMA_GPU=0\n' "$PWD" "$PWD" > lama-cpu.env
