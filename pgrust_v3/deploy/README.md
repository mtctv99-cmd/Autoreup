# AutoReup V2 0.1.42 on Linux x86-64

Use an isolated host first. No credentials, user data, model weights or external provider runtimes are distributed. The Linux archive contains six binaries, the UI, migrations, service templates and the PgRust engine with notices. The separate source archive requires Rust and npm dependencies. Verify SHA256.txt before extracting into an empty directory under /opt/autoreup. Check each binary with ldd. Provide Python 3.11+, ffmpeg, ffprobe, download tools and the speech, OCR, translation and synthesis providers required by your profiles.

## Controller

1. Use a separate database and unprivileged service users. On WSL use ulimit -s 65536 for the bundled PgRust 0.4-beta engine. Apply migrations 0001 through 0020 in filename order on a clean DB with psql -X -v ON_ERROR_STOP=1. For upgrade, drain and stop all old workers and services, back up DB and artifacts together and apply only pending migrations. From schema 16 these are 0017, 0018, 0019 and 0020. Restore the previous binaries, matching DB and artifacts together to roll back.
2. Run sh pgrust_v3/deploy/provision.sh controller as root to install units without starting services. Set PGRUST_DATABASE_URL, unique 64-hex operator and worker tokens and the mount UUID in /etc/autoreup/controller.env. Keep these files root-only. Provide the same .pgrust-volume-id UUID marker on the verified shared artifact root, writable by the autoreup group. Mount original sources read-only. See pgrust_v3/docs/runbooks/operations.md for recovery requirements. Set PGRUST_ARTIFACT_VOLUME_ID to a real UUID or remove the entire line for legacy recovery-disabled mode.
3. Start autoreup-controller and verify /api/v2/system/status. Serve fontend_v3/dist with index.html fallback behind an authenticated HTTPS frontend proxy. Keep metrics, operator endpoints and DB private. Enable one autoreup-discovery service on the controller after configuring the scanner and provider credentials. Leave autoreup-upload off unless testing its dry-run mode. No live publisher is configured.

## Media nodes

Run sh pgrust_v3/deploy/provision.sh worker and fill /etc/autoreup/worker.env. Provide only a worker token and a unique stable PGRUST_NODE_ID. Use the same verified mounts and UID/GID permissions across hosts. For remote nodes configure the private HTTPS proxy from worker-proxy.conf.example, restrict its firewall, and require the volume UUID. Do not copy DB or operator credentials. Use python3 pgrust_v3/deploy/worker_manager.py --check with the worker environment exported as the worker account before starting autoreup-workers. Units assume /opt/autoreup and /srv/autoreup. Install providers outside /home.

The Python supervisor starts two mixed Rust workers, one cleaning worker and one download worker by default. PGRUST_POOLS maps enabled roles to [minimum, initial, maximum]. Use equal bounds for fixed counts. Available roles are mixed, download, cpu, gpu, render or a specific media stage. Ensure coverage for the entire workflow. Dashboard desired counts only affect configured roles, clamp to local bounds, and prefer node overrides over global settings. Auto clears the fixed count. When PGRUST_AUTOSCALE=0 this returns to the initial count. With PGRUST_AUTOSCALE=1 keep one minimum worker for telemetry. Every 15 seconds the manager checks eligibility. It adds one after 60 seconds of runnable demand with host headroom, removes one after 300 seconds idle and enforces a 60 second cooldown. Maintenance and API outages suspend scaling. SIGTERM requests drain and waits for children. Allow long renders to finish before stopping storage or the controller.

### Parallel cleaning and optional vocal separation

Mixed workers handle translation, audio and assembly while a separate clean_chunk pool processes video. Older mixed or gpu configurations gain one cleaning worker per listed device by default. To disable cleaning on a specific node, set clean_chunk bounds to [0,0,0]. For two GPUs set PGRUST_LAMA_GPU=1, PGRUST_LAMA_DEVICES=0,1 and clean_chunk bounds [2,2,2]. Each slot handles clean_chunk and separate_audio sequentially. It sets PGRUST_LAMA_DEVICE and, for tiger-onnx, PGRUST_SEP_DEVICE to the same device index. Both slots can run cleaning when separation is off. Set PGRUST_SEP_PRESET=tiger-onnx, PGRUST_SEP_MODEL to the absolute path of tiger.int8.onnx and PGRUST_SEP_BIN to a wrapper launching deploy/sep_tiger.py with PyTorch CUDA, soundfile, NumPy and isolated onnxruntime-gpu 1.23.2. Keep the model license and README beside the weights. Separation is opt-in per channel. The supervisor rejects duplicate indices and excess slots. Leave CUDA_VISIBLE_DEVICES unset. Run one supervisor per host. Check memory before starting fixed workers. Automatic growth checks free memory and utilization on the selected GPU. Active workers renew leases during processing. PGRUST_LEASE_TTL_SECS defaults to 120.

For channel vocal separation set PGRUST_SEP_BIN and PGRUST_SEP_MODEL to absolute paths on all rendering nodes. For tiger-onnx use the sep_tiger.py wrapper and external weights described above. Ensure workers can create .stems alongside source artifacts.

For isolated research tests only, deploy/htdemucs.py accepts the official local HTDemucs checkpoint 955717e8-8726e21a.th, input WAV, output directory and --htdemucs. Use Python 3.11+ with demucs, torch, torchaudio and NumPy. Set PGRUST_SEP_DEVICE to cpu or cuda:1 as appropriate. The adapter checks the checkpoint SHA-256 before loading and never downloads weights. Keep research-only weights disabled in commercial deployments.

## Optional fused LaMa for GPU video

Keep the complete pgrust_v3/crates/ai_engines_linux/inpaint_lama_bin/fused directory from the Linux archive. Use a private Python environment with Python 3.12, torch 2.8.0+cu128, Triton 3.4.0, NumPy 2.0.2, ONNX 1.24.0 and a writable local Triton cache. The tested ONNX installation uses ml_dtypes 0.7.0 and protobuf 7.37.1. These packages, the GPU runtime and the model are provisioned separately. Check the model digest in fused/README.md. No package upgrades run at startup.

Keep the working CUDA ONNX Runtime configuration for fallback. Set PGRUST_LAMA_GPU=1 and PGRUST_LAMA_DEVICE=0 for the first visible device. Set both PGRUST_LAMA_PYTHON and PGRUST_LAMA_FUSED_RUNNER to absolute paths as shown in lama.env.example. The worker must inherit these values. Check the video report for fused_inferences and fused_fallback. Remove both path variables to return to ONNX Runtime only.

For a queue-free smoke test, export the settings above and run the following command with a local, disposable video plan containing at least one masked region. Give the plan a fresh output path. Confirm the report shows nonzero fused_inferences and no fused_fallback. Inspect the repaired frames before starting workers.

    "$PGRUST_LAMA_BIN" "$PGRUST_LAMA_MODEL" --video /absolute/path/to/smoke.json

Leave PGRUST_LAMA_REUSE=off for production. The independent experimental g6 setting can reduce inference calls but introduced localized differences in the comparison clip. Review output frame by frame before opting in.

## Strict LaMa on a test node

Use the separately authorized local CPU companion autoreup-0.1.40-lama-cpu.tar.gz. It contains Carve lama_fp32.onnx and Linux x86-64 ONNX Runtime CPU 1.32.0 with notices. Transfer only when permitted. Extract under /opt/providers/lama-cpu as the worker into a private empty directory. Alternatively run deploy/provision-lama-cpu.sh /path/lama_fp32.onnx /path/to/onnxruntime /opt/providers/lama-cpu from pgrust_v3 as the worker with write access to the parent. The second argument is the installed Python package directory containing capi, LICENSE and ThirdPartyNotices.txt. Only the exact versions in deploy/lama-cpu.sha256 pass.

    cd /opt/providers/lama-cpu
    sha256sum -c /opt/autoreup/pgrust_v3/deploy/lama-cpu.sha256
    export PGRUST_LAMA_BIN=/opt/autoreup/pgrust_v3/bin/inpaint_lama_bin
    export PGRUST_LAMA_MODEL=$PWD/lama_fp32.onnx ORT_DYLIB_PATH=$PWD/libonnxruntime.so.1.32.0 PGRUST_LAMA_GPU=0
    /opt/autoreup/pgrust_v3/deploy/check-lama.sh

Add those four resolved absolute values to worker.env without export. For a separate CUDA host see lama.env.example, which requires matching external GPU runtime and libraries. CPU verification does not validate CUDA. Use deploy/lama-profile.json as a partial update to an isolated test profile. Leave inpaint_regions unset for automatic detection. Set cleanup in each language override as needed. Strict lama fails if dependencies are absent. Check the cleanup report and rendered frames. For diagnosis use inpaint_lama_bin model.onnx --plan lama.json, and use --video for video repair. No upload is needed.

## Isolated smoke test on the build workstation

Open Ubuntu with `wsl -d Ubuntu` from Windows. Copy the verified Linux archive into the current Linux directory. Keep the private companion on the authorized machine. These commands leave services stopped and do not contact the controller.

    set -eu
    private=/home/ubuntu/.local/share/autoreup-v2-lama
    archive=autoreup-0.1.40-lama-cpu.tar.gz
    (cd "$private" && sha256sum -c "$archive.sha256")
    work=$(mktemp -d)
    tar -xf autoreup-0.1.42-linux.tar.gz -C "$work"
    mkdir "$work/lama"
    tar -xf "$private/$archive" -C "$work/lama"
    (cd "$work/lama" && sha256sum -c ../pgrust_v3/deploy/lama-cpu.sha256)
    export PGRUST_LAMA_BIN="$work/pgrust_v3/bin/inpaint_lama_bin"
    export PGRUST_LAMA_MODEL="$work/lama/lama_fp32.onnx"
    export ORT_DYLIB_PATH="$work/lama/libonnxruntime.so.1.32.0"
    export PGRUST_LAMA_GPU=0
    "$work/pgrust_v3/deploy/check-lama.sh"

On another authorized host, transfer the private archive and adjacent .sha256 through a private authenticated channel and point private to that folder. The archive SHA-256 is 50f20e5f930843ad606d9e03946a869562d3835dd11d28181d039bd1b0ab2528. Verify before extracting. The standalone release excludes those dependencies. Automatic cleanup can choose blur when LaMa is unconfigured. Use the strict profile for a LaMa trial and verify the report.

## Activate the provisioned services

On a systemd host with the database ready, verified mounts, configured service environments and permanent provider paths, run the controller commands on the controller host. Run the final two commands on each configured media host. The environment file stays root-only. The account receives its contents from systemd. For discovery, use only isolated test sources during validation.

    sudo systemctl enable --now autoreup-controller
    sudo systemctl enable --now autoreup-discovery
    sudo systemd-run --quiet --wait --pipe --collect -p User=autoreup-worker -p Group=autoreup -p EnvironmentFile=/etc/autoreup/worker.env /usr/bin/python3 /opt/autoreup/pgrust_v3/deploy/worker_manager.py --check
    sudo systemctl enable --now autoreup-workers

Check service logs with journalctl -u autoreup-workers. Restart the manager after any worker.env change. To stop intake during maintenance, drain workers before shutting down the controller.
