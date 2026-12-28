# Optional legacy sever queue bridge

The shipped service stays in dry-run mode. This command adapter only speaks to the legacy gateway at 127.0.0.1 on the configured port. It requires Python 3.11+ and the same absolute artifact paths on both sides. Keep final MP4 files immutable and available until the legacy queue finishes. The gateway applies its own channel privacy, schedule and uploader settings. Review them before approval.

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
