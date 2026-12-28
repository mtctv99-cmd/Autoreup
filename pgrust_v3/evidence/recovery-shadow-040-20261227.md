# 0.1.40 Linux service validation, 27 December 2026

The final release binaries passed two short strict LaMa trials with real
file-reading RapidOCR and a separate concurrent two-job test. The three
executables and 19 migration files matched the Linux archive byte for byte.
Each run used a new UUID-marked workspace and a disposable loopback PostgreSQL
16 Alpine database, schema 19, on one Ubuntu WSL host. No production service,
remote download, GPU or upload was used. Each run stopped the workers, control
plane and container. A final process and container check found none remaining.
Timings start before the first job submission and exclude sidecar model loading.

## Short-clip regression and strict cleanup

The original 2-second, 2 fps clip failed before cleanup on both 0.1.38 and
0.1.39 when the OCR CLI tried to read frame_13.png. The prior results remain
in strict-lama-service-20261227.md. FFmpeg had successfully exited without
writing samples 13–16 beyond the last video frame. The new worker passes
only nonempty files to OCR and votes over that set. If no samples exist, it
tries the first frame at zero and reports a sampling failure if still empty.

Each new test used one worker, one subtitle_only chunk targeting vi, real
CPU FunASR and RapidOCR, and an image echo adapter (thumbnail check_skipped).
There were zero translation or TTS requests. POST /api/v2/settings/activate
returned 200 for inpaint_engine=lama, remove_sub=true, remove_watermark=true,
flip=false, zoom=1, logo (72,72,88,40) and subtitle (216,500,144,32) in
x,y,width,height order. POST /v1/jobs used local H.264/AAC with SeACo sample
speech, 640x640 gray background and white test bars. RapidOCR checked and
opened 12 PNG files per job (samples 1–12). The explicit regions determined
where the Rust engine looked for strokes. These are synthetic mask tests.

| White bar sizes, logo / subtitle | ready_local, s | CPU infer_ms | Logo / subtitle MAE before | Logo / subtitle MAE after |
| --- | ---: | ---: | --- | --- |
| 72x24 / 128x16, previously failing file | 29.438 | 18712.474 | 127 / 127 | 87.894 / 76.287 |
| 72x4 / 128x4, previous fixture OCR input | 29.208 | 19500.733 | 127 / 127 | 3.014 / 3.000 |

Both jobs committed task 7 overlay_chunk with the following cleanup fields
and then task 8 final_concat. Each worker processed eight tasks.

    {"engine":"lama","gpu":false,"frames":4,"inferences":8,
     "logo_frames":4,"subtitle_frames":4,"context_resize":true}

All four frames were decoded in each source, overlay and final. MAE covers
all decoded BGR samples in each bar at (80,80) and (224,508) relative to six
background rows starting 16 pixels above that bar, same x range, per channel
and frame. The thin result matches the previous fixture OCR output byte for
byte. Thick solid bars retain bright centers. Their five-pixel-inset mean
values were 254.75 and 254.21 against background 128. This is consistent
with the stroke mask in crates/ai_engines_linux/inpaint_lama_bin/src/video.rs
(glyph_mask) and crates/ai_engines/src/dialogue.rs (logo_stroke). At 640p
they test contrast three pixels away and the mask expands two pixels from
detected strokes. A uniform interior beyond this reach has no seed. The
explicit rectangles bound the search, without forcing every pixel into the
mask. The run confirms real inference but does not establish that large
opaque logos will disappear or that automatic region detection is accurate.

## Concurrent jobs with the original comparison fixture

The archived 0.1.38 baseline remains unchanged from recovery-shadow-20261227.md.
Both jobs on schema 16 failed overlay commits with HTTP 400. The rerun used
the same source SHA-256, two workers on one node, one chunk per job, vi,
two render threads, libx264, real local FunASR, RapidOCR and Piper ngoc_huyen,
fixed translation and echoed thumbnails (check_skipped). No strict LaMa
profile was activated in this concurrent test. Each job reached ready_local
and thumbnail done. Logs showed 32 OCR files, two STT calls, one translation,
one TTS and worker shutdown counters 12 and 6.

| Workflow | Elapsed s | Final task | Video frames | Video / audio seconds |
| --- | ---: | ---: | ---: | --- |
| tts_dubbed | 18.270 | 16 | 136 | 4.533333 / 4.544000 |
| subtitle_only | 19.639 | 18 | 136 | 4.533333 / 4.522667 |

Both finals were H.264/AAC. The source has 135 frames. All final files passed
ffmpeg -v error -xerror -i FILE -f null - and stream durations were read with
ffprobe -v error -show_entries stream=codec_name,duration,nb_frames -of csv FILE.
Single-host samples do not measure cluster throughput or establish lip-sync,
translation quality, GPU behavior or power-loss durability.

## SHA-256

    0867558d1326850627bb0006d633e46167c69e07557b574011259cfa1fc9ecf8  autoreup-0.1.40-linux.tar.gz
    cca2d8ad50e7389dccec5ff8671223eb8c8881875e5c71980c6c06cf1255f534  control_plane
    c10e83ee9f0b30286dfe741c55678298e9dd300a7643cb5bc0795f0c2b6e142a  pgrust_worker
    b66c45856ddb5a20917b50028ece6ce2e9b0c8133fa963ee2201f2c265f26d4e  inpaint_lama_bin
    1faef5301d78db7dda502fe59966957ec4b79dd64e16f03ed96913c7a4eb68d6  lama_fp32.onnx
    6c1585d1bbf45b0712ea4a21b705c5fcb4ba04ff2e30f1fbf81a49faf658638f  libonnxruntime.so.1.32.0
    81358ef47b3aa4e884c6948a1e136db7c27a9573da41f28f5b4438523e378c57  thick source
    6e6bcd507daf3455d7f38180dd58b7febea70bb25a3b8e16f25b91b8c907f389  thick final
    79ec6ce6378e86a8fc713580028710af1c30dfa1ca47098b4e4e20d3e957f6d1  thin source
    ae525ffa7f714dd7f092fade05b1573d239f3ac715d36af6520679857de31932  thin final
    87ccb89353fb896da3a894aa77d02e663dde3487db61066426ce678ae192a57b  concurrent source
    982ea63b77bf0ae36194a4982a4c41ae2601ea8a67e06d402037be1eeff6fd3c  tts_dubbed final
    e215e377968bd499c6639d79a354cd4b04bbb27dc17a0f685059ecc5decedb15  subtitle_only final
