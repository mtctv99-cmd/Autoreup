# 0.1.39 strict LaMa service smoke, 27 December 2026

One isolated Ubuntu WSL control_plane and pgrust_worker used the archived
0.1.39 binaries, a fresh loopback PostgreSQL 16 Alpine container (schema 19),
a fresh UUID-marked workspace, and the local 0.1.39 CPU companion. No upload
worker ran. The temporary container and service processes were stopped.

POST /api/v2/settings/activate returned 200 with remove_sub and remove_watermark
true, inpaint_engine=lama, zoom=1, flip=false, and explicit logo (72,72,88,40)
and subtitle (216,500,144,32) rectangles in x,y,width,height order. POST /v1/jobs
submitted one subtitle_only job targeting vi with one chunk. The input was two
seconds of 640x640 gray H.264 at 2 fps with white bars (80,80,72,4) and
(224,508,128,4), plus AAC from the local SeACo example asr_example.wav.
FunASR ran once on CPU. Translation and TTS calls were zero. The thumbnail
adapter echoed the image (check_skipped). A fixture OCR CLI returned fixed
lines without reading files. Explicit regions drove cleanup. This trial does
not test OCR accuracy, real-scene quality, GPU speed, or thumbnail generation.

The job reached ready_local with thumbnail done in 23.080 s after submission.
The observed worker child was inpaint_lama_bin (PID 191109). The committed
overlay_chunk task 7 contained the following cleanup fields.

    {"engine":"lama","gpu":false,"frames":4,"inferences":8,
     "infer_ms":17355.558065,"logo_frames":4,"subtitle_frames":4,
     "context_resize":true}

FFmpeg -v error -xerror -i FILE -f null - decoded the source, overlay and
final_concat task 8 output successfully. OpenCV decoded four 640x640 frames
each. For each bar, mean absolute error over all BGR channels against the
mean of the six background rows starting 16 pixels above the bar (same x
span, per frame and channel) fell from 127 to 3.014 for the logo and 127 to
3.000 for the subtitle. All four frames had the same measurements.

## Boundaries observed during setup

An earlier 24-frame, 12 fps CPU attempt was still running at the harness
120-second cutoff and was stopped. A separate 2 fps test with 24- and
16-pixel-high bars and real RapidOCR failed on missing frame_13.png before
cleanup. The archived 0.1.38 worker with a file-size-checking OCR stub failed
on the same PNG with identical input. Both FFmpeg 6.1.1 and the archived
workers were tested locally. Seeking to floor(duration_ms * i / 17) for
i=1..16 with -ss before -i and -frames:v 1 returned zero status throughout
but omitted samples 13–16 at 2 s / 2 fps and sample 16 at 0.4 s / 30 fps.
All samples existed at 2 s / 12 fps, 2 s / 30 fps and 10 s / 30 fps. The
successful fixture OCR run above bypassed this file-read problem.

## SHA-256

    f00295fdad03fd26aabe8f4cd0112f16c9e94a693539a6c27066044c2833ccd8  autoreup-0.1.39-linux.tar.gz
    e1ef2c0438f30309ab5404d038e0c50a92558d50befe30263f714c1139a171e3  control_plane
    cb04ea1181fe6937588d8c9132fbce96aa89c3075969d51f21e725e52be9351c  pgrust_worker
    d5718eecf688be97de7a7a7e48938e241539deee8b4ad6e45042ac0bf61844ce  inpaint_lama_bin
    1faef5301d78db7dda502fe59966957ec4b79dd64e16f03ed96913c7a4eb68d6  lama_fp32.onnx
    6c1585d1bbf45b0712ea4a21b705c5fcb4ba04ff2e30f1fbf81a49faf658638f  libonnxruntime.so.1.32.0
    79ec6ce6378e86a8fc713580028710af1c30dfa1ca47098b4e4e20d3e957f6d1  strict source
    ae525ffa7f714dd7f092fade05b1573d239f3ac715d36af6520679857de31932  strict final
    81358ef47b3aa4e884c6948a1e136db7c27a9573da41f28f5b4438523e378c57  OCR edge-case source
