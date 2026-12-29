# Single-host specialized-24

Use one manager on one host. Set `PGRUST_AUTOSCALE=0` and leave `PGRUST_POOLS` unset. Multi-host deployment is deferred. For an isolated lab run, leave `autoreup-upload` and external publishers off, use a test TTS endpoint and review local outputs. Stop Discovery separately before global drain. Keep the controller available until outstanding leases finish.

Install both updated unit templates and copy worker-pools-specialized-24.env.example to /etc/autoreup/worker-pools.env. Match PGRUST_NODE_ID to worker.env. Keep all credentials in the respective private files. Both units read the optional shared file last. For manual launch apply the same order. Drain workers before switching, reload systemd and restart controller then workers. Remove the shared file and restart both to roll back. Keep one standalone Discovery for 25 initial processes. Publish is external.

Run worker_manager.py --check as the worker with merged settings and an existing writable lock directory. The workers unit provides /var/lib/autoreup-worker via StateDirectory. Share that directory across all local workers. Check validates configuration only. It does not verify providers or GPU capacity. Keep PCI_BUS_ID and use the same CUDA_VISIBLE_DEVICES mapping across processes, preferably full GPU UUIDs. LaMa and TIGER use visible ordinal 0 by default. GPU admission requires a successful probe, lock and at least 6144 MiB free. Tune the 4096 MiB reserve for external TTS peak usage. External processes can allocate independently. Three TTS workers share one synthesis slot by default.

The example selects CPU STT and LaMa, libx264, and GPU TIGER. Configure PGRUST_SEP_BIN and PGRUST_SEP_MODEL in worker.env. Missing separation binary fails separation. Set PGRUST_LAMA_BIN and PGRUST_LAMA_MODEL for LaMa tasks or they can fail. Set PGRUST_STT_BIN for local STT or configure the service path. For installed CUDA providers change PGRUST_STT_PROVIDER to cuda and PGRUST_LAMA_GPU to 1 in the shared file. Selecting the profile alone does not install or enable CUDA STT or LaMa.

Check /api/scheduler/status for pool_profile, pool_node_id, controllable_roles, pool_bounds, pool_stages and autoscale. These describe controller configuration. Check workers for actual running counts. A mismatch suspends reconciliation. PUT /api/scheduler/scale uses stage, node_id and desired. job_init covers metadata. Zero drains, -1 clears the node setting to inherit global, then initial. Legacy and specialized overrides persist independently across switches. Review existing specialized overrides before reactivation.

## Chọn nền khi lồng tiếng

[Worker manager](worker_manager.py) đặt mặc định `PGRUST_SEP_PRESET=tiger-onnx` và `PGRUST_SEP_DEVICE=0` (CUDA) cho `specialized-24` nếu chưa cấu hình. [Worker chạy trực tiếp](../crates/media/src/bin/pgrust_worker.rs) mặc định dùng `tiger-dnr` khi thiếu cả `--sep-preset` và `PGRUST_SEP_PRESET`.

Bật `separate_vocals=true` để thay lời. Khi tắt, bộ dựng dùng âm thanh gốc. Nếu thiếu cờ ở cả tác vụ và `render_config`, đường dẫn `accompaniment_artifact_path` dạng chuỗi sẽ bật việc dùng nền. Khi dùng nền, [worker](../crates/media/src/worker/separation.rs) ưu tiên tệp được chỉ định, kiểm tra đầu vào, luồng âm thanh và sai lệch thời lượng tối đa 150 ms. Kiểm tra thất bại thì tác vụ báo lỗi. Đổi preset không thay thế tệp này.

- Khi tách mới để giữ nhạc và hiệu ứng, dùng `tiger-onnx` với `sep_tiger.py` INT8. Adapter cộng phổ nhạc và hiệu ứng. Worker chỉ nhận tệp thường `no_vocals.wav` trong thư mục `stems-<UUID>` mới của lần chạy. Chỉ có `music.wav` sẽ báo `missing_background_stem` dù adapter trả mã 0.
- Với `tiger-dnr`, Charon dùng `tiger_music`. Worker chọn tệp thường đầu tiên theo thứ tự `no_vocals.wav`, `accompaniment.wav`, `instrumental.wav`, `music.wav`. Nếu chỉ có nhạc, tác vụ vẫn có thể thành công và thiếu hiệu ứng.
- Tác vụ `separate_audio` tạo nền trực tiếp. Khi bộ dựng tự tách vì thiếu đường dẫn nền, nó có thể dùng lại nền hợp lệ trong `.stems`. Chỉ `tiger-onnx` dùng khóa `stereo-44100-v2` để bỏ qua nền cũ có thể chỉ chứa nhạc. Các preset khác vẫn dùng `stereo-44100-v1`.

[Nghe đối chiếu nền và bản dựng](../docs/audio-comparison-vi.md#giữ-nhạc-và-hiệu-ứng-khi-thay-lời-thoại) trước khi phát hành.

## Optional CPU TIGER on Linux

The CPU lock is nonblocking. A competing adapter using the same lock fails immediately. The lock does not reserve CPU cores or exclude unrelated workloads.

During a planned maintenance window, stage the bundled adapter from the project root on an executable filesystem. Use LF line endings and retain the first line `#!/usr/bin/env python3`. The worker's PATH must select Python with CPU PyTorch, ONNX Runtime and the adapter's audio dependencies installed.

~~~sh
sudo install -D -m 0755 deploy/sep_tiger.py /opt/autoreup/bin/sep_tiger.py
sudo chmod +x /opt/autoreup/bin/sep_tiger.py
sudo -u autoreup-worker test -x /opt/autoreup/bin/sep_tiger.py
~~~

Set PGRUST_SEP_MODEL in worker.env to the absolute path of the verified tiger.int8.onnx checkpoint. Replace the corresponding settings in the shared worker-pools.env, which loads last.

~~~ini
PGRUST_SEP_BIN=/opt/autoreup/bin/sep_tiger.py
PGRUST_SEP_PRESET=tiger-onnx
PGRUST_SEP_DEVICE=cpu
PGRUST_GPU_LOCK_DIR=/var/lib/autoreup-worker
~~~

Rust executes the script directly with --tiger-onnx --device cpu. Keep the exact filename and absolute path. The specialized profile defaults to tiger-onnx on device 0. Without the profile the preset defaults to tiger-dnr. CPU separation leaves GPU admission active for CUDA LaMa.

Point every worker and manual adapter invocation on the host at the same writable lock directory on the same filesystem. Leave pgrust-tiger-cpu.lock in place. It serializes CPU TIGER runs. Budget at least 10 GiB of available RAM after accounting for peak TTS and other workloads, including under any cgroup limit. Allow 6 GiB for the model and 4 GiB of free reserve. External TTS shares host RAM and can allocate independently. Run the manager check above before switching workers. Leave the TTS service unchanged.

## TTS capacity and optional disk cache

Keep autoscaling off. The profile keeps PGRUST_TTS_MAX_IN_FLIGHT=1 per worker and defaults PGRUST_TTS_SHARED_MAX_IN_FLIGHT to 1 across all three TTS processes, even without the example settings. Manual scaling to six workers leaves that shared cap unchanged. Values 1 through 6 are valid. Legacy pools leave sharing disabled when the limit is unset and require an explicit PGRUST_TTS_SHARED_LOCK_DIR if enabled.

Use the same limit and absolute local lock directory for all participating processes under one service user. The profile defaults to PGRUST_GPU_LOCK_DIR/tts (/var/lib/autoreup-worker/tts under systemd, locks/tts in the isolated lab). Startup and --check create the final directory with mode 0700 under an existing trusted parent. Existing directories must be worker-owned and mode 0700. Verify the filesystem is local. Avoid shared artifact mounts and network storage. Drain and stop all participants before changing settings. Never remove or replace numbered lock files or their directory during use.

The provider waits up to 120 seconds for a slot and holds it through response body handling, releasing it on completion or cancellation. The guard is independent of the optional cache. Duplicate uncached requests remain possible. Other hosts, clients using different lock directories and external TTS server activity are outside this limit. A cancelled request may continue on the server.

Disk caching is off by default. Enable it only where retention of speech is permitted. Files contain unencrypted audio even though filenames are hashed. Use a trusted local filesystem, exclude the cache from sync and backups, and isolate tenants with separate worker configurations, accounts and roots. Leave caching off if one pool serves unrelated tenants.

1. After systemd creates the worker's private `/var/lib/autoreup-worker` state directory (0700), create the cache root as root with `install -d -m 0700 -o autoreup-worker -g autoreup /var/lib/autoreup-worker/tts-cache`.
2. In the installed shared file, uncomment `PGRUST_TTS_CACHE_DIR=/var/lib/autoreup-worker/tts-cache` and set `PGRUST_TTS_MODEL_REVISION` to the deployed model or voice build identifier. The absolute directory alone enables persistence. Use the same explicit revision across workers sharing that root. Drain and restart workers to apply changes.
3. On an in-place model or voice change, drain and stop all workers sharing the root, change the revision and clear only the cache's `tts-v1` subdirectory before restarting. Changing the revision prevents reuse but leaves old audio on disk. To disable persistence, unset `PGRUST_TTS_CACHE_DIR` in all worker environment files and restart workers. For removal, clear the same subdirectory while workers are stopped.

A successfully decoded and saved speech line can survive a later batch failure or worker restart. Reuse requires matching normalized speech, voice, language, synthesis speed, provider endpoint, model, revision, tier and credential context. Missing or invalid entries fall back to synthesis. Writes evict the oldest modified entries within each of 16 shards (64 MiB and 512 entries each, up to 1 GiB including digests). There is no time-based expiry.

## Reading worker counts

Each pool_bounds entry gives [minimum, initial, maximum]. All minima are zero. The API rejects counts above the role maximum. The manager also clamps positive overrides to local bounds. Check `journalctl -u autoreup-workers` for changes to `worker counts` every polling cycle (normally 15 seconds). Omitted roles count as zero within each map.

- `desired` gives effective process targets after overrides. The initial total is 24.
- `active` counts local children without a pending stop, including busy or starting workers. Check API heartbeats and leases for readiness and work in progress.
- `draining` counts children sent SIGTERM that have yet to exit. Scale-down signals excess slots once, even when busy. Allow their leases to finish. Restoring the target cannot cancel termination. The manager replaces a requested slot only after observing its exit.

During global scheduler drain, `desired` is null. The manager observes exits and leaves surviving children alone. It defers replacements and scale changes until the first successful poll after resume. A status outage or profile mismatch also suspends scaling, so earlier logs may be stale.
