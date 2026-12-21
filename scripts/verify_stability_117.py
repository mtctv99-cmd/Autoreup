"""Offline stability gate. Requires locally provisioned Docker images; never pulls."""
import argparse
from hashlib import sha256
import os
from pathlib import Path
import shutil  # retained for callers checking that executable lookup is not used
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
# No PATH lookup, default Docker daemon, or inherited Docker context. Populate only
# after separate approval: (absolute CLI path, CLI SHA256, private Unix socket path,
# daemon ID, allowlisted source snapshot SHA256). Windows named pipes are not accepted.
APPROVED_ENGINE = None
# Read once at runner load; never re-open a potentially replaced runner for mounting.
RUNNER_BYTES = Path(__file__).read_bytes()
SANDBOX = ['--rm', '--pull', 'never', '--runtime', 'runc', '--network', 'none', '--read-only',
           '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '-e', 'NVIDIA_VISIBLE_DEVICES=void']
PYTHON = ['--entrypoint', '/usr/bin/env']
CLEAN = ['-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=/tmp', 'SEVER_HWACCEL=off',
         'SEVER_RENDER_GPU=none', 'CUDA_VISIBLE_DEVICES=', 'NVIDIA_VISIBLE_DEVICES=void',
         'REDIS_URL=unix:///sock/redis.sock', 'PYTHON_DOTENV_DISABLED=1']


# IDs are pinned by the gate maintainer after explicit offline approval; no caller allowlist.
APPROVED_IMAGE_PAIRS = frozenset()
SOURCE = """
sever/__init__.py
sever/adapters.py
sever/adapters_audio_chunk.py
sever/adapters_download.py
sever/adapters_metadata.py
sever/adapters_stt.py
sever/adapters_translate.py
sever/adapters_tts.py
sever/api/__init__.py
sever/api/services/__init__.py
sever/api/services/actions.py
sever/api/services/jobs.py
sever/api/services/profiles.py
sever/api/services/system.py
sever/api/services/upload_queue.py
sever/api/services/workers.py
sever/browser_controller/__init__.py
sever/browser_controller/worker.py
sever/config/__init__.py
sever/config/activation.py
sever/config/dynamic.py
sever/config/runtime_settings.py
sever/config/schemas.py
sever/config/static.py
sever/control/process_manager.py
sever/control/reconciler.py
sever/control/registry.py
sever/control/runtime.py
sever/core/__init__.py
sever/core/audio_native.py
sever/core/blackboard.py
sever/core/contracts.py
sever/core/enums.py
sever/core/event_emitter.py
sever/core/events.py
sever/core/exceptions.py
sever/core/ffmpeg.py
sever/core/heartbeat.py
sever/core/hwaccel.py
sever/core/inflight.py
sever/core/keys.py
sever/core/language_routing.py
sever/core/lua_scripts.py
sever/core/metrics.py
sever/core/queue_consumer.py
sever/core/revisions.py
sever/core/stage_readiness.py
sever/core/stage_worker_base.py
sever/core/transitions.py
sever/core/url_utils.py
sever/core/watcher_state.py
sever/core/worker_runtime.py
sever/data/db.py
sever/notify/__init__.py
sever/notify/webhook.py
sever/recovery/__init__.py
sever/recovery/audit.py
sever/recovery/candidate_builder.py
sever/recovery/classifier.py
sever/recovery/models.py
sever/recovery/parent_hold.py
sever/recovery/recovery_executor.py
sever/recovery/recovery_worker.py
sever/recovery/series_doctor.py
sever/recovery/snapshot.py
sever/recovery/stuck_job_sweeper.py
sever/recovery/tts_gap_reconciler.py
sever/services/__init__.py
sever/services/admin_config.py
sever/services/audio_chunk_service.py
sever/services/audio_separation_service.py
sever/services/bilibili_scraper_service.py
sever/services/bilibili_service.py
sever/services/bilibili_source_service.py
sever/services/browser_broker.py
sever/services/browser_profile_sessions.py
sever/services/iqiyi_source_service.py
sever/services/metadata_service.py
sever/services/overlay_render_service.py
sever/services/publish_service.py
sever/services/qc_service.py
sever/services/raw_audio_store.py
sever/services/subtitle_policy.py
sever/services/translation_service.py
sever/services/tts_service.py
sever/services/upload_schedule.py
sever/services/watcher.py
sever/services/watcher_job_queue.py
sever/services/watermark_vision_service.py
sever/startup/__init__.py
sever/startup/resume.py
sever/startup/sanitize.py
sever/telemetry/__init__.py
sever/telemetry/client.py
sever/workers/__init__.py
sever/workers/audio_chunk_worker.py
sever/workers/downloader/__init__.py
sever/workers/downloader/monitor.py
sever/workers/downloader/strategies/__init__.py
sever/workers/downloader/strategies/base.py
sever/workers/downloader/strategies/bbdown.py
sever/workers/downloader/strategies/browser.py
sever/workers/downloader/utils.py
sever/workers/job_init_worker.py
sever/workers/publish_bridge.py
sever/workers/watcher_command_handler.py
sever/workers/watcher_worker.py
""".split()
TESTS = ("sever/tests/test_stability_117_review.py", "sever/tests/test_stability_117_followup.py",
         "sever/tests/test_stability_117_blockers.py")
REQUIRED = (
    *(f"{TESTS[0]}::test_startup_replay_is_claimable_and_idempotent[{case}]" for case in
      ("pending-running", "running-interrupted", "retry_scheduled-running")),
    f"{TESTS[0]}::test_audio_worker_handoff_survives_lost_consumer_and_fences_stale_revision",
    f"{TESTS[0]}::test_priority_metadata_index_covers_physical_queue",
    *(f"{TESTS[0]}::test_scan_stale_index_does_not_clear_live_queue_state[{race}]" for race in ("enqueue", "claim")),
    *(f"{TESTS[1]}::test_overlay_defer_fences_target_and_preserves_sibling[{race}]" for race in
      ("revision", "lease", "sibling-queue", "sibling-lease")),
    f"{TESTS[1]}::test_large_queue_miss_does_not_reread_or_clear_unproved_membership",
    f"{TESTS[1]}::test_terminal_does_not_mutate_new_metadata_revision",
    f"{TESTS[1]}::test_recovery_cycle_continues_after_worker_recreation",
    f"{TESTS[1]}::test_video_checkpoint_resume_is_byte_identical_and_source_bound",
    f"{TESTS[1]}::test_audio_nvenc_capacity_parks_without_business_retry",
    *(f"{TESTS[2]}::{name}" for name in (
        'test_audio_metadata_commit_survives_lost_reply', 'test_stale_normal_audio_delivery_keeps_slot',
        'test_source_replaced_between_audio_and_video_is_rejected', 'test_nvenc_driver_error_survives_busy_failover',
        'test_large_lane_gap_readmits_once_even_if_enqueue_races[False]',
        'test_large_lane_gap_readmits_once_even_if_enqueue_races[True]',
        'test_segment_scan_and_execution_do_not_drop_slice_tails',
        'test_startup_defer_leaves_concurrent_revision_and_legacy_sibling[chunk]',
        'test_startup_defer_leaves_concurrent_revision_and_legacy_sibling[segment]',
        'test_gate_rejects_hardlinked_source_snapshot', 'test_audio_cutover_drains_before_legacy_rollback',
        'test_audio_commit_enqueues_stt_atomically_for_non_vi_job',
        'test_parked_normal_audio_reclaims_slot_on_claim_after_cooldown',
        'test_startup_resume_does_not_overwrite_concurrent_new_owner[chunk]',
        'test_startup_resume_does_not_overwrite_concurrent_new_owner[segment]',
        'test_large_lane_gap_covers_due_retry_scheduled',
        'test_retry_preserves_observed_revision_and_rejects_revision_bump',
        'test_audio_wav_split_is_isolated_by_lease_token',
    )),
)


def targeted_tests():
    os.chdir(ROOT)
    os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    sys.path.insert(0, str(ROOT))
    import pytest

    passed = set()
    blocked = set()

    class MustPass:
        def pytest_runtest_logreport(self, report):
            if report.skipped or report.failed or getattr(report, 'wasxfail', False):
                blocked.add(report.nodeid)
            elif report.when == 'call' and report.passed:
                passed.add(report.nodeid)

    result = pytest.main([*REQUIRED, '-p', 'pytest_asyncio.plugin', '-p', 'no:cacheprovider'], plugins=[MustPass()])
    missing = set(REQUIRED) - (passed - blocked)
    if missing:
        print('Missing PASS: ' + ', '.join(sorted(missing)), flush=True)
    return int(result) or (2 if missing else 0)


def snapshot_bytes(root, name):
    path = root / name
    if path.resolve().relative_to(root).as_posix() != name:
        raise ValueError('source path is outside its allowlist entry')

    def fingerprint(info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('source must be a single-link regular file')
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    before = fingerprint(path.lstat())
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if fingerprint(os.fstat(stream.fileno())) != before:
            raise ValueError('source changed before snapshot')
        payload = stream.read()
        if fingerprint(os.fstat(stream.fileno())) != before or fingerprint(path.lstat()) != before:
            raise ValueError('source changed during snapshot')
    return payload


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--redis-only', action='store_true', help='run Redis regressions and benchmark; full remains unverified')
    parser.add_argument('--redis-image', help='approved offline Redis fixture image ID (sha256:...)')
    parser.add_argument('--suite-image', help='approved clean CPU test image ID (sha256:...)')
    args = parser.parse_args()
    if (args.redis_image, args.suite_image) not in APPROVED_IMAGE_PAIRS:
        print('gate exit=2: cần image IDs bất biến đã duyệt riêng cho fixture Redis và test CPU', flush=True)
        return 2
    if APPROVED_ENGINE is None or os.name != 'posix':
        print('gate exit=2: chưa có Docker CLI và daemon fixture Unix socket được duyệt', flush=True)
        return 2
    docker, cli_digest, socket, daemon_id, source_digest = APPROVED_ENGINE
    try:
        cli, endpoint = Path(docker), Path(socket)
        if (not cli.is_absolute() or cli.resolve() != cli or not endpoint.is_absolute()
                or endpoint.resolve() != endpoint or not stat.S_ISSOCK(endpoint.stat().st_mode)
                or endpoint.parent.stat().st_uid != os.getuid() or endpoint.parent.stat().st_mode & 0o077):
            raise ValueError('unapproved Docker CLI/socket')
        cli_bytes = snapshot_bytes(cli.parent, cli.name)
        if sha256(cli_bytes).hexdigest() != cli_digest:
            raise ValueError('unapproved Docker CLI digest')
    except (OSError, ValueError):
        print('gate exit=2: không xác nhận được Docker CLI/socket đã duyệt', flush=True)
        return 2

    def run(label, argv, *, capture=False, stdin=None, timeout=60):
        try:
            done = subprocess.run(argv, cwd=workspace, stdin=stdin or subprocess.DEVNULL,
                                  capture_output=capture, timeout=timeout, env=client_env)
            print(f'{label} exit={done.returncode}', flush=True)
            return done
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f'{label} exit=2: {type(exc).__name__}', flush=True)
            return subprocess.CompletedProcess(argv, 2, b'')

    def d(label, *options, **kwargs):
        info = endpoint.lstat()
        parent_info = endpoint.parent.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or (info.st_dev, info.st_ino) != endpoint_identity
                or (parent_info.st_dev, parent_info.st_ino) != endpoint_parent_identity
                or parent_info.st_uid != os.getuid() or parent_info.st_mode & 0o077):
            print('gate exit=2: fixture socket đã đổi; không thao tác daemon', flush=True)
            return subprocess.CompletedProcess([], 2, b'')
        return run(label, [str(sealed_cli), '--config', str(config), '--host', f'unix://{socket}', *options], **kwargs)

    # Entry script and manifest are trusted runner code; attest the mounted source/tests separately.
    names = (*SOURCE, *TESTS, 'scripts/stability_117_redis.py', 'pytest.ini')
    with tempfile.TemporaryDirectory(prefix='stability-117-') as directory:
        workspace = Path(directory)
        src, config = workspace / 'src', workspace / 'docker-config'
        src.mkdir(mode=0o700)
        config.mkdir(mode=0o700)
        sealed_cli = workspace / 'docker'
        sealed_cli.write_bytes(cli_bytes)
        sealed_cli.chmod(0o500)
        client_env = {'HOME': str(workspace), 'DOCKER_CONFIG': str(config), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}
        digest = sha256()
        try:
            for name in sorted(names):
                payload = snapshot_bytes(ROOT, name)
                digest.update(name.encode() + b'\0' + sha256(payload).digest())
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                (src / name).write_bytes(payload)
            if digest.hexdigest() != source_digest:
                raise ValueError('source snapshot does not match approval')
            (src / 'scripts/verify_stability_117.py').write_bytes(RUNNER_BYTES)
        except (OSError, ValueError):
            print('gate exit=2: snapshot allowlist không khớp bản đã duyệt', flush=True)
            return 2
        info = endpoint.lstat()
        parent_info = endpoint.parent.lstat()
        endpoint_identity = (info.st_dev, info.st_ino)
        endpoint_parent_identity = (parent_info.st_dev, parent_info.st_ino)
        identity = d('Verify fixture daemon', 'info', '--format', '{{.ID}}', capture=True)
        if identity.returncode or identity.stdout.decode().strip() != daemon_id:
            print('gate exit=2: daemon không khớp định danh fixture đã duyệt', flush=True)
            return 2
        mount = ['--mount', f'type=bind,src={src},dst=/src,readonly']
        created = d('Redis volume create', 'volume', 'create', capture=True)
        if created.returncode:
            return 2
        vol = created.stdout.decode().strip()
        sock = ['--mount', f'type=volume,src={vol},dst=/sock,volume-nocopy']
        container = ''
        try:
            result = d('Redis start', 'run', '-d', *SANDBOX, *sock, '--entrypoint', 'redis-server',
                       args.redis_image, '--port', '0', '--unixsocket', '/sock/redis.sock', '--unixsocketperm', '700',
                       '--save', '', '--appendonly', 'no', '--dir', '/sock', capture=True)
            if result.returncode:
                print('gate exit=2: cần ảnh Redis 7 local và Docker chạy được', flush=True)
                return 2
            container = result.stdout.decode().strip()
            for _ in range(5):
                if d('Redis ping', 'exec', container, 'redis-cli', '-e', '-s', '/sock/redis.sock', 'PING',
                     capture=True, timeout=5).returncode == 0:
                    break
                time.sleep(0.5)
            else:
                return 2
            isolated = ['run', '-i', *SANDBOX, '--tmpfs', '/tmp:rw,exec', *sock, *mount, *PYTHON]
            regression = d('Redis regression + benchmark', *isolated, args.suite_image,
                           *CLEAN, 'python', '-I', '-B', '/src/scripts/stability_117_redis.py', timeout=120)
            if args.redis_only:
                print('Full CI sever/tests: không chạy (--redis-only); node ID trọng yếu vẫn bắt buộc', flush=True)
            targeted = d('Exact node gate', *isolated, args.suite_image, *CLEAN, 'python', '-I', '-B', '-c',
                         'import runpy; raise SystemExit(runpy.run_path("/src/scripts/verify_stability_117.py")["targeted_tests"]())',
                         timeout=120)
            print('Full CI sever/tests: báo riêng, không phải kết quả gate này', flush=True)
            return regression.returncode or targeted.returncode
        finally:
            if container:
                d('Redis stop', 'stop', container, capture=True)
            d('Redis volume remove', 'volume', 'rm', vol, capture=True)


if __name__ == '__main__':
    raise SystemExit(main())
