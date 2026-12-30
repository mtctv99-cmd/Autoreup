# Optional legacy sever queue bridge

The shipped launcher defaults to disabled. This command adapter only speaks to the legacy gateway at 127.0.0.1 on the configured port. It requires Python 3.11+ and the same absolute artifact paths on both sides. Keep final MP4 files immutable and available until the legacy queue finishes. The gateway applies its own channel privacy, schedule and uploader settings. Review them before approval.

For a separately authorized rollout, install sever_upload.py as an executable (LF, mode 0755) on the controller. Select its absolute path as PGRUST_UPLOAD_ADAPTER_CMD. The upload worker requires explicit --live without --dry-run and sets PGRUST_SEVER_WORKER_LIVE on its child. Never set that marker manually. Supply the gateway's SEVER_API_KEY via protected service environment, PGRUST_ARTIFACT_ROOT as an absolute directory and PGRUST_SEVER_CONFIG as a protected JSON file outside the artifact tree. Example with dispatch disabled follows.

~~~json
{
  "enabled": false,
  "port": 8000,
  "ledger": "/var/lib/autoreup-controller/sever-receipts.sqlite",
  "approvals": {
    "<exact delivery_items.intent_key>": {
      "channel_id": "<destination equal to profile_id>",
      "platform": "youtube",
      "title": "<reviewed title>",
      "final_artifact_key": "<relative final MP4 path>",
      "sha256": "<lowercase SHA-256 of reviewed MP4>"
    }
  }
}
~~~

The enabled boolean must be true for gateway access. Only eligible ready or retry_wait rows can submit. Review drafts remain untouched. Keep one controller and one durable local SQLite ledger across all processes and upgrades. Do not rotate or discard it. A committed reservation prevents a duplicate POST after a crash. A missing task receipt, failed task, 404, or unrecognized publication URL requires checking the legacy queue and actual channel before any operator intervention. Never clear a reservation to retry blindly. When a receipt exists the adapter polls even after removal of the individual approval. Only matching done tasks with recognized platform video URLs confirm. The gateway lacks an idempotency key, so a lost receipt cannot be automatically reconstructed. Existing legacy uploads may continue after stopping this worker.

Run python tests/test_sever_upload.py -v from this directory for isolated loopback tests using fake data and an ephemeral local server.

## Database authorization

The protected config approvals map remains optional compatibility support. Normal publication uses the durable database snapshot passed by the trusted command worker. Manual approval does not require a second per-intent file edit. GET /api/v2/deliveries/review lists planned items. POST /api/v2/deliveries/approve uses the existing operator bearer token and requires exact delivery_id, intent_key, final_revision, final_artifact_key and sha256. The transaction commits the transition, delivery.approved audit and delivery.authorized snapshot together. Concurrent repeated approval returns replayed. A stale artifact is rejected.

Optional metadata accepts title, description, caption, tags, publish_mode, scheduled_time and thumbnail_path/thumbnail_sha256 together. Paths are relative to the artifact root and file hashes are verified before enqueue. Profile/account identity always comes from the selected delivery. There is no dedicated approval UI button in this patch.

Explicit selected upload profiles require config.delivery_plan_enabled=true and matching language or intake output lane/channel. config.auto_publish_enabled defaults to false. When true, only a newly inserted final intent gets profile_auto authorization. Replaying an existing final does not promote or authorize historical rows. Optional config.publish_metadata uses the same typed fields. No policy is enabled by this patch.

The authorization snapshot is a trusted local process contract. Protect the executable, database, service environment and ledger. Keep delivery.authorized outbox records retained while delivery is active. The bridge enabled flag and worker --live flag remain explicit deployment controls.

## Launcher handoff

The packaged deploy/upload_launcher.py and autoreup-upload.service provide the runnable controller integration. See deploy/README.md and the shipped upload.env.example and sever-upload.json.example. Publication is disabled by default. Live operation requires both explicit launcher confirmation and enabled gateway configuration. The launcher supports --check and --once for isolated validation. No production activation is included.


Start and supervise the separate upload_worker on the controller hosting the legacy gateway. Stop it with the controller. Use a unique PGRUST_UPLOAD_WORKER_ID per instance. Supply PGRUST_DATABASE_URL, PGRUST_UPLOAD_ADAPTER_CMD, PGRUST_SEVER_CONFIG, PGRUST_ARTIFACT_ROOT and protected SEVER_API_KEY. For Windows or a nonexecutable script, select Python 3.11+ as adapter command and pass --adapter-arg /absolute/path/sever_upload.py. The repeatable adapter argument flag avoids shell command parsing.

PGRUST_UPLOAD_ADAPTER_TIMEOUT defaults to 300 seconds. Set PGRUST_PROFILE_LEASE_TTL to at least timeout plus 60 seconds, for example 420. Optional PGRUST_UPLOAD_POLL_MS defaults to 1000. Leave --live absent until authorized. PGRUST_SEVER_WORKER_LIVE is set only on the adapter child by the command adapter.

The legacy gateway and queue consumer must already run. YouTube retains the Python OAuth/Data API uploader. TikTok and Facebook retain the Python browser workers, profiles, cookies, retries and logging. All platforms require an explicitly selected matching legacy channel and a session_ready response. The gateway currently also checks YouTube profile/session readiness. An OAuth-only account failing that preflight needs a separately reviewed legacy adjustment. No account or secret changes are included.

Keep one durable SQLite ledger shared across bridge processes and upgrades. Keep final MP4 and thumbnail files immutable and available at the same absolute paths in both services. This implementation contains no historical queue sweep and no bulk approval.

## Database contract validation

From pgrust_v3 run cargo test -p delivery and cargo test -p control_plane --test publish_http. Provision a disposable PostgreSQL database on 127.0.0.1, apply every ordered migrations/*.sql with the project migration runner, set PGRUST_TEST_DATABASE_URL, then run cargo test -p delivery --test publish_contract -- --nocapture. The new contract covers three platforms, exact snapshot, concurrent approval, audit and authorization, default-off auto policy and historical replay. Without the variable it prints SKIP and performs no DB assertions. Uniquely named fixtures remain in the disposable database.
