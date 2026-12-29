# Isolated specialized-24 smoke

Only the designated runner should start this lab. Use a trusted local Linux Docker daemon with runc, private PID namespace, amd64 and no GPU injection. Use Python 3.10+ and PowerShell from pgrust_v3. Provision the disposable Ubuntu 24.04 runtime image ahead of the offline test. Image provisioning needs Ubuntu package access or an equivalent prebuilt local image. The test itself never builds or pulls an image.

    Set-Location scripts/shadow_specialized
    python -B -m unittest -v test_shadow
    docker build --tag pgrust-shadow:local --file Dockerfile .
    if ($LASTEXITCODE) { throw 'Image unavailable' }
    $release = Read-Host 'Verified current Linux release directory'
    python -B run.py --disposable-shadow --release $release
    if ($LASTEXITCODE) { throw 'Shadow failed' }

The release path is an example contract with the build runner. Point it at the Windows-visible staged Linux release directory from the same source snapshot, including current scheduler, manager and maintenance changes. For cross-target output use target/x86_64-unknown-linux-gnu/release under that temporary build instead. Copy out of a build container first if necessary. Require control_plane, download_worker, pgrust_worker and discovery_worker without extensions, linked for the runtime image. ELF validation does not establish freshness or provenance. Do not use the 0.1.42 bundle as test input. Its bin and deploy layout is reproduced here. No upload binary, scanner, models, Python providers, .env or host volumes are needed.

The launcher streams a fixed tar allowlist into executable tmpfs. No published ports, host DB, external network, hardware devices or Docker socket mounts. The lab requires PID 1, a read-only root, private tmpfs, only lo and free loopback ports. It starts a new trust-auth PostgreSQL 16 cluster on 55432 solely inside this ephemeral namespace, creates pgrust_shadow, applies all controller-registered SQL migrations (no migration checksum backfill) and starts the authenticated controller on 8088. Never expose this cluster. Credentials are generated in memory. Workers receive only worker authorization. Discovery uses an empty cursor table, a disabled scanner and its own tagged SQL connection. No separation executable is configured, so GPU admission does not suppress idle registration. No media jobs exist until the manager has exited and all children are gone. PID 1 exit destroys the namespace and Docker removes the container. Watchdog limit is 420 seconds.

Expect 24, 20, 24 actual manager children plus one independent Discovery each time. Check exact executable names, registry stages, unique worker boots, advancing last_seen_at from idle claims, replacement boots after clearing job_init and tts overrides, and repeated Discovery cursor queries. Idle claims are a liveness check only. No active lease heartbeat, busy drain, provider throughput, upload or GPU execution is covered. After idle SIGTERM drain a synthetic local job exercises maintenance review, forbidden, stale, invalid delay, delayed retry and replay. A PASS line and exit 0 are required. Failure output omits child logs and response bodies by design.

Only the controller and Discovery receive STATE_DIRECTORY=/var/lib/autoreup-controller on a separate empty 1 MiB tmpfs. The lab rejects missing, persistent or nested state mounts. The operator scheduler endpoint must progress from unknown to fresh, with advancing last_success_at_ms and zero idle counts. The private discovery-status.json must match the launched PID, executable, kernel boot ID and process start ticks. Check 24 distinct registered worker IDs and empty profile_backlog before drain. After retry checks, terminate and reap Discovery and require stopped while the last cycle is still recent. This checks process death without waiting for the stale timeout.

Budget four CPUs, 4 GiB RAM, 512 PIDs and 3 GiB tmpfs within the memory cap. Reported RSS sums worker processes and double counts shared pages. CPU cores are worker user plus system ticks divided by elapsed time and ticks per second. Both exclude controller, manager, database and Discovery. These short idle samples are not sizing estimates for real workloads.

Local image inspection pins the run to its reported image ID. SHA-256 covers archived release binaries. The disposable container shares one clock across probes and PostgreSQL. Each complete fleet sample allows 5000 ms for active registry entries and the separate 1 s Discovery poll. Drained rows are excluded. Maxima are per fleet phase.
