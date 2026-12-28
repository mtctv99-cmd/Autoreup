# Local media trial on 27 December 2026

Two jobs reached ready_local on the 0.1.39 Linux release build. The prior packaged
0.1.38 build stopped at both overlay commits. This is a single WSL Ubuntu host
and a compatibility check. It cannot establish throughput improvement, cluster
capacity, physical power-loss behavior or parity with the deployed 117 server.
The comparison used the available local Linux distribution as the baseline.

## Method

Each run used an isolated postgres:16-alpine container on a random loopback port,
all matching SQL migrations in order, a fresh workspace with a UUID marker,
control_plane and two pgrust_worker processes on the same node. Both jobs were
submitted back to back through POST /v1/jobs with one explicit chunk, vi target,
two render threads, libx264 and local file intake. The fixture combined FFmpeg
testsrc2 at 640x360 and 30 fps with the local SeACo example asr_example.wav,
encoded as H.264/AAC with -shortest. Both runs had the same input SHA-256.
No production DB, publishing or download was involved. Containers were stopped.

The temporary Linux harness adapted scripts/verify_pgrust_rust_e2e.py sidecars.
FunASR, Piper ngoc_huyen and a RapidOCR CLI adapter ran locally on CPU. Translation
returned fixed Vietnamese samples. The final harness echoed image requests and
thumbnail quality checks were skipped. The video fixture had no deliberate mask
and no LaMa model configured. The image benchmark below was separate.

The initial test lacked --ocr-bin and failed with ocr_bin_unconfigured on both
versions. With the adapter, schema 16 on 0.1.38 rejected tasks 15 and 16 with
HTTP 400 invalid stage output kind, attempt path or source timeline. Pre-fix
0.1.39 showed the same failure. Real rendered_chunk output included cleanup,
an object that strict deserialization rejected. The fix accepts that optional
diagnostic object and keeps path and unknown-field checks. With the original
thumbnail fallback, the corrected intermediate build finished at 31.558 and
47.986 seconds. An obsolete task_id diagnostic query then failed and was
corrected to id. Its failure did not affect the captured ready_local states.

## Final schema 19 run

Elapsed wall times start before first submission and include queueing. Both
workers were running before submission. Sidecar model loading is excluded.
The control plane logged a checked empty volume at boot. Two STT, one translation
and one TTS request completed. Worker shutdown counters were 6 and 12.

| Mode | Seconds | Done | Failed | Leased | Thumbnail | Final task | Video / audio seconds |
| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |
| tts_dubbed | 18.612 | 10 | 0 | 0 | done | 16 | 4.533333 / 4.544000 |
| subtitle_only | 19.678 | 8 | 0 | 0 | done | 18 | 4.533333 / 4.522667 |

Both final lanes had has_final=true and zero remaining chunks. Both outputs
passed ffmpeg -v error -xerror -i FILE -f null - and ffprobe showed H.264/AAC.
Source video had 135 frames at 4.500 s and audio 4.523 s. Each output had 136
frames. The extra frame and under-11 ms stream-duration difference are observed
values. No manual lip-sync or translation quality rating was performed.

| SHA-256 item | Digest |
| --- | --- |
| Fixture | 87ccb89353fb896da3a894aa77d02e663dde3487db61066426ce678ae192a57b |
| 038 control_plane | 9a727a916a8d3d49fda604e5a4a6fd8d2d8d1d148cda4602a34a4ad43e25fb5a |
| 038 worker | b59a658039577dfe42c7c215e30df2b2e9133af16b395106224538616c9278c0 |
| 039 control_plane | e1ef2c0438f30309ab5404d038e0c50a92558d50befe30263f714c1139a171e3 |
| 039 worker | cb04ea1181fe6937588d8c9132fbce96aa89c3075969d51f21e725e52be9351c |
| Dubbed | baa4b149450226d97da64666ed7b38cef4e38f8cb8ffd20d338221e8b9c343ae |
| Subtitle | e215e377968bd499c6639d79a354cd4b04bbb27dc17a0f685059ecc5decedb15 |

## Independent image comparison

Ran the final inpaint_lama_bin with lama_fp32.onnx, input.png, mask.png and a
new output path for each ref case in quality-ab-20261225. The 0.1.39 companion
used CPU ONNX Runtime 1.32.0. Compared decoded pixels with the corresponding
sub case input using the nonzero mask. The references contain synthetic lettering
over real frames. Older outputs come from the saved comparison and include a
Python ONNX implementation of the legacy technique, without running server 117.

| Frame | Telea MAE | Python ONNX MAE | Rust 035 MAE | Rust 039 MAE | 039 inference ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 5 | 28.742 | 18.939 | 19.726 | 19.726 | 2185.3 |
| 600 | 7.288 | 1.979 | 2.257 | 2.257 | 2317.2 |
| 1050 | 5.526 | 4.285 | 5.746 | 5.746 | 2215.1 |

Outside-mask changes were zero. Rust averaged 9.243 against 8.401 for Python
and 13.852 for Telea. Telea scored better than Rust on frame 1050. Three stills
cannot determine temporal quality or GPU speed. The final image binary digest
was d5718eecf688be97de7a7a7e48938e241539deee8b4ad6e45042ac0bf61844ce.

## Boundary and fleet review

The automatic planner uses a fixed grid and selects silence of at least 500 ms
with a 200 ms quiet margin on both sides where possible. For silence ending at
300 s and starting at 298 s the regression expects 299.8 s. Rust and Python use
the same rule. Adjacent cuts do not duplicate PCM. Without suitable silence a
hard grid cut can still split words. The single-chunk trial did not exercise
this planner. Separate tests cover grid, silence and audio padding.

The manager revalidates mount identity each poll, drains via SIGTERM and waits
for child exit before reusing a slot. The trial launched workers directly. No
remote provisioning, autoscaler soak, physical GPU exhaustion or multi-host
failure was simulated. NVENC session limits cover encodes. Sidecar inference and
LaMa compute need independent VRAM capacity planning.
