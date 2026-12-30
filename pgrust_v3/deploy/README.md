# AutoReup V2 0.1.47 on Linux x86-64

Use an isolated host first. No credentials, user data, model weights or external provider runtimes are distributed. The Linux archive contains seven binaries, the UI, migrations, service templates and the PgRust engine with notices. The separate source archive requires Rust and npm dependencies. Verify SHA256.txt before extracting into an empty directory under /opt/autoreup. Check each binary with ldd. Provide Python 3.11+, ffmpeg, ffprobe, download tools and the speech, OCR, translation and synthesis providers required by your profiles.

## Offline staging

Extract into a separate empty staging directory outside the active installation. From its pgrust_v3 directory run only these file checks. Leave service units, running processes and databases untouched. Do not source environment files, run provision.sh, launch binaries or connect to any endpoint during staging.

```sh
(
  set -eu
  sh -n deploy/provision.sh
  set -- migrations/*.sql
  test "$#" -eq 22
  for n in $(seq 1 22); do
    set -- migrations/$(printf '%04d' "$n")_*.sql
    test "$#" -eq 1 && test -s "$1" || exit 1
  done
  test -s migrations/0021_worker_admission.sql
  test -s migrations/0022_series_archive_repair.sql
)
```

## Target database maintenance only

Use a dedicated database and unprivileged service users. Rehearse on an isolated copy first. For upgrades, drain workers, stop all application services and back up the database and artifacts together before changing the schema. Keep the database engine available. Use one migration operator. The controller checks for schema 22 at startup. Provisioning does not migrate the database.

From the verified pgrust_v3 directory choose one client. For PostgreSQL 16 use `client=psql` and ensure pgcrypto is available for 0001. For vendored PgRust 0.4-beta use `client=./vendor/pgrust-0.4-beta-linux-x86_64/bin/psql`. On WSL set `ulimit -s 65536` before starting the PgRust engine. Set TARGET_HOST, TARGET_PORT, TARGET_USER and TARGET_DB explicitly for the approved target. Use a protected password file if needed. Set `mode=upgrade20` for schema 20, `mode=upgrade21` for schema 21 or `mode=clean` only for a newly created empty database. Check the target identity before proceeding.

```sh
target_sql() {
  "${client:?}" -X -w -v ON_ERROR_STOP=1 -h "${TARGET_HOST:?}" -p "${TARGET_PORT:?}"     -U "${TARGET_USER:?}" -d "${TARGET_DB:?}" "$@"
}
target_sql -c 'SELECT current_database(), current_user, inet_server_addr(), inet_server_port()'
```

For upgrades, freeze all writers including Discovery and the controller. Use PostgreSQL 18 dump and restore tools for PgRust 0.4-beta. Set BACKUP to a new absolute directory outside ARTIFACT_ROOT on protected storage. Confirm the mount UUID and save the old binaries, configuration and original inputs separately. Set RESTORE_HOST, RESTORE_PORT, RESTORE_USER and RESTORE_DB to an independently verified empty rehearsal database in an isolated cluster. Never point restore at the active database.

```sh
(
  set -eu
  umask 077
  mkdir "${BACKUP:?}"
  pg_dump -w -h "$TARGET_HOST" -p "$TARGET_PORT" -U "$TARGET_USER" -d "$TARGET_DB" --format=custom -f "$BACKUP/db.dump"
  cp -a "${ARTIFACT_ROOT:?}" "$BACKUP/artifacts"
  pg_restore -w -h "${RESTORE_HOST:?}" -p "${RESTORE_PORT:?}" -U "${RESTORE_USER:?}" -d "${RESTORE_DB:?}" --exit-on-error --single-transaction "$BACKUP/db.dump"
  restored_sql() { "$client" -X -w -v ON_ERROR_STOP=1 -h "$RESTORE_HOST" -p "$RESTORE_PORT" -U "$RESTORE_USER" -d "$RESTORE_DB" -At "$@"; }
  original=$(target_sql -At -c 'SELECT version FROM v_pgrust_schema_version')
  test "$(restored_sql -c 'SELECT version FROM v_pgrust_schema_version')" = "$original"
  count=$(target_sql -At -c 'SELECT count(*) FROM v_current_artifacts')
  restored_sql -c "SELECT json_build_object('path',storage_key,'size_bytes',size_bytes,'sha256',encode(sha256,'hex')) FROM v_current_artifacts" > "$BACKUP/current.jsonl"
  if [ "$count" = 0 ]; then
    test ! -s "$BACKUP/current.jsonl"
  else
    python3 scripts/verify_artifact_backup.py --root "$BACKUP/artifacts" --manifest "$BACKUP/current.jsonl" --expect-count "$count"
  fi
)
```

Use the matching source tree for the verifier and python_worker_sdk. Check job, task and receipt counts against the source. Verify other files including series archives separately. Stop on any failure. Rehearse the following steps on the restored copy first, then reconfirm the intended target and mode. Each file commits separately. Schema 20 requires 0021 then 0022. Schema 21 requires only 0022.

```sh
(
  set -eu
  version() { target_sql -At -c 'SELECT version FROM v_pgrust_schema_version'; }
  case "${mode:?}" in
    upgrade20)
      test "$(version)" = 20
      target_sql -1 -f migrations/0021_worker_admission.sql
      test "$(version)" = 21
      target_sql -1 -f migrations/0022_series_archive_repair.sql ;;
    upgrade21)
      test "$(version)" = 21
      target_sql -1 -f migrations/0022_series_archive_repair.sql ;;
    clean)
      test "$(target_sql -At -c 'SELECT count(*) FROM information_schema.tables WHERE table_schema = current_schema()')" = 0
      for n in $(seq 1 22); do
        target_sql -1 -f migrations/$(printf '%04d' "$n")_*.sql
      done ;;
    *) exit 2 ;;
  esac
  test "$(version)" = 22
  target_sql -c 'SELECT current_admission FROM worker_registry_status LIMIT 0'     -c 'SELECT report_seq FROM worker_report_sequences LIMIT 0'
  target_sql -c 'SELECT due_at FROM series_archive_repairs LIMIT 0'
  test "$(target_sql -At -c 'SELECT count(*) FROM series_archive_cursor WHERE singleton')" = 1
)
```

From verified schema 16 the pending range is 0017 through 0022. Apply each pending file once in order with `target_sql -1 -f` and repeat the final checks. Manual SQL does not populate the Rust migration checksum ledger. On any failure keep application services stopped, inspect the applied state and avoid replaying completed files. To roll back, restore matching binaries, database and artifacts together.

## Controller

1. Proceed only after the target database checks pass and the approved release is installed under /opt/autoreup.
2. Run sh pgrust_v3/deploy/provision.sh controller as root to install units without starting services. Set PGRUST_DATABASE_URL, unique 64-hex operator and worker tokens and the mount UUID in /etc/autoreup/controller.env. Keep these files root-only. Provide the same .pgrust-volume-id UUID marker on the verified shared artifact root, writable by the autoreup group. Mount original sources read-only. See pgrust_v3/docs/runbooks/operations.md for recovery requirements. Set PGRUST_ARTIFACT_VOLUME_ID to a real UUID or remove the entire line for legacy recovery-disabled mode.
3. Start autoreup-controller and verify /api/v2/system/status. Serve fontend_v3/dist with index.html fallback behind an authenticated HTTPS frontend proxy. Keep metrics, operator endpoints and DB private. Enable one autoreup-discovery service on the controller after configuring the scanner and provider credentials. Leave autoreup-upload off unless testing its dry-run mode. No live publisher is configured.

## Single-host specialized-24

Follow [the profile](specialized-24.md) and [Vietnamese operations guide](../docs/worker-operations-vi.md). Use one manager, 24 initial media workers and one separate Discovery service. Keep PGRUST_AUTOSCALE=0 and PGRUST_POOLS unset. Scale manually. The multi-host and autoscaling instructions below apply only to legacy pools. Reserve GPU memory for external TTS and keep PGRUST_TTS_SHARED_MAX_IN_FLIGHT=1 across workers sharing the same local PGRUST_TTS_SHARED_LOCK_DIR. The gate cannot limit other clients.

Schema 22 is mandatory even with archive repair off. Only opt in with PGRUST_SERIES_ARCHIVE_REPAIR=1 on the PostgreSQL controller after verifying the volume, FFmpeg tools, disk space and CPU budget. The background task can copy, probe, concatenate and decode entire short-film series. Stop the controller before backup.

## Media nodes (legacy pools)

Run sh pgrust_v3/deploy/provision.sh worker and fill /etc/autoreup/worker.env. Provide only a worker token and a unique stable PGRUST_NODE_ID. Use the same verified mounts and UID/GID permissions across hosts. For remote nodes configure the private HTTPS proxy from worker-proxy.conf.example, restrict its firewall, and require the volume UUID. Do not copy DB or operator credentials. Use /opt/autoreup/pgrust_v3/bin/worker_supervisor --check --bin-dir /opt/autoreup/pgrust_v3/bin with the worker environment exported as the worker account before starting autoreup-workers. Units assume /opt/autoreup and /srv/autoreup. Install providers outside /home.

The native supervisor starts two mixed Rust workers, one cleaning worker and one download worker by default. PGRUST_POOLS maps enabled roles to [minimum, initial, maximum]. Use equal bounds for fixed counts. Available roles are mixed, download, cpu, gpu, render or a specific media stage. Ensure coverage for the entire workflow. Dashboard desired counts only affect configured roles, clamp to local bounds, and prefer node overrides over global settings. Auto clears the fixed count. When PGRUST_AUTOSCALE=0 this returns to the initial count. With PGRUST_AUTOSCALE=1 keep one minimum worker for telemetry. Every 15 seconds the supervisor checks eligibility. It adds one after 60 seconds of runnable demand with host headroom, removes one after 300 seconds idle and enforces a 60 second cooldown. Maintenance and API outages suspend scaling. Drain through the controller before stopping. SIGTERM starts the bounded child shutdown grace. Allow long renders to finish before stopping storage or the controller.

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
    tar -xf autoreup-0.1.47-linux.tar.gz -C "$work"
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
    sudo systemd-run --quiet --wait --pipe --collect -p User=autoreup-worker -p Group=autoreup -p EnvironmentFile=/etc/autoreup/worker.env -p EnvironmentFile=-/etc/autoreup/worker-pools.env /opt/autoreup/pgrust_v3/bin/worker_supervisor --check --bin-dir /opt/autoreup/pgrust_v3/bin
    sudo systemctl enable --now autoreup-workers

After checking drain state, leases and worker admission, enable Discovery on its designated host with `sudo systemctl enable --now autoreup-discovery`.

Check service logs with journalctl -u autoreup-workers. Restart the supervisor after any worker.env change. To stop intake during maintenance, drain workers before shutting down the controller.

## Native supervisor packaging and parallel trial

The archive root contains pgrust_v3/bin/worker_supervisor beside download_worker and pgrust_worker. Extract the complete archive into /opt/autoreup for the production unit paths. Keep all seven ELF files executable. The unit loads worker.env then optional worker-pools.env and explicitly selects this bin directory. No Python process manages worker pools. deploy/worker_manager.py remains a reference and rollback implementation. Python is still required by configured AI, fused LaMa, separation, browser and delivery helpers.

Preserve PGRUST_POOL_PROFILE, PGRUST_POOLS, count bounds, autoscale cooldowns, PGRUST_LAMA_DEVICES and separation device settings from the approved configuration. Do not replace a production profile with example values. Preflight validates the effective configuration. Keep root-only environment permissions and permanent provider paths.

Package and independently review before production cutover. For a parallel trial extract into /opt/autoreup-trial. Prepare /etc/autoreup/trial-worker.env and optional trial-worker-pools.env with a unique PGRUST_NODE_ID, isolated test controller/database and artifact/source mounts. Do not let the trial claim production jobs. Configure writable caches under /var/lib/autoreup-worker or approved artifact paths. After trial authorization run on the trial host only.

    sudo systemd-run --unit=autoreup-workers-trial --collect --property=User=autoreup-worker --property=Group=autoreup --property=WorkingDirectory=/opt/autoreup-trial/pgrust_v3 --property=EnvironmentFile=/etc/autoreup/trial-worker.env --property=EnvironmentFile=-/etc/autoreup/trial-worker-pools.env --property=KillMode=mixed --property=TimeoutStopSec=3700 /opt/autoreup-trial/pgrust_v3/bin/worker_supervisor --bin-dir /opt/autoreup-trial/pgrust_v3/bin
    sudo journalctl -u autoreup-workers-trial

Before starting, use the same properties with --wait --pipe, a separate unit name and append --check to validate without launching children. Observe node/role/slot identities, counts, idle and cooldown behavior, devices, child restarts, drain completion and provider grandchildren. Leave shared TTS services untouched.

Drain through the controller while it is available, wait for active leases/tasks to finish, then run systemctl stop autoreup-workers-trial. Service stop is bounded shutdown and can interrupt media tasks. PGRUST_SUPERVISOR_SHUTDOWN_SECONDS defaults to 30 and is capped at 3600. TimeoutStopSec=3700 allows that maximum plus probe/reap overhead. KillMode=mixed sends TERM to the supervisor first and lets systemd kill remaining cgroup processes at timeout. Verify provider grandchildren exit normally and test forced-stop cleanup before production. Never shorten the unit timeout below grace plus overhead.

For rollback drain and stop the Rust unit, verify its cgroup is empty, then restore the complete prior verified release, unit and protected environment files. Run systemctl daemon-reload and the prior check command before starting its unit. The saved Python unit may invoke deploy/worker_manager.py using the prior release runtime. Never run both managers with the same node ID. Do not roll back schema or shared TTS as part of supervisor rollback.

The reusable packaging entrypoint is scripts/release/package.py with adjacent pinned layout.json. Run --check against a reviewed snapshot first. It requires worker_supervisor as a seventh x86-64 ELF and includes native SDK sources in the source archive. Explicitly review omitted paths and update the allowlist. The release operator synchronizes versions and supplies separately validated binaries, UI and documents. No build or deployment is performed by these integration edits.

## Packaged upload launch

The upload unit now calls deploy/upload_launcher.py. Its default mode is disabled and exits successfully without opening a database or gateway. Provisioning installs upload.env and sever-upload.json only when absent. Existing files are preserved. Use Python 3.11 or later. For the isolated V2 gateway and consumer, follow [the external upload runtime guide](EXTERNAL_UPLOAD_RUNTIME.md).

For an isolated deployment, fill controller.env with the isolated database and artifact root. Keep upload.env mode 0600. Set PGRUST_UPLOAD_MODE=dry-run to exercise queue handling without submission. For actual publication, an operator must set PGRUST_UPLOAD_MODE=live, PGRUST_UPLOAD_LIVE_CONFIRM=I_ACCEPT_LIVE_UPLOAD, a protected SEVER_API_KEY and an absolute PGRUST_SEVER_CONFIG whose enabled field is true. Match its loopback port to the configured gateway. Set PGRUST_UPLOAD_OPERATOR_ONLY=true to restrict the worker to operator-approved requests. Keep the durable ledger and configuration outside the artifact root. Keep final artifacts immutable. The shipped JSON has enabled=false.

Run /usr/bin/python3 /opt/autoreup/pgrust_v3/deploy/upload_launcher.py --check in the intended service environment before starting autoreup-upload. This validates settings without DB or gateway traffic. The unit runs the same preflight. The live command invokes the packaged upload_worker with the Python bridge as separate arguments, adapter timeout 300 seconds and profile lease TTL 420 seconds. Overrides require TTL at least timeout plus 60 seconds. A unique worker ID is configured in upload.env. No shell parsing is used. After isolated validation and separate production authorization, the operator can start the unit with systemctl start autoreup-upload. This release does not start it or approve historical delivery rows.

Manual approvals and opt-in profile auto publication remain separate database controls described in crates/delivery/SEVER_UPLOAD.md. Leaving the launcher disabled prevents dispatch even when a profile has auto publication enabled. Disabling the launcher for future starts does not terminate an already running worker. Drain and stop that unit before changing active publication policy.
# Intended FunASR STT launch

For the selected release STT backend, follow [the complete warm FunASR profile](FUNASR.md). It provides explicit offline model configuration, worker backend matching and bounded readiness. Provisioning remains inactive until an operator chooses to start services. Existing pool and TTS settings are preserved.
