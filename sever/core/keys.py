"""Redis key schema helpers for the sever pipeline.

All keys follow the schema defined in the design document:
  job:{job_id}                                              → job-level hash
  job:{job_id}:chunk:{chunk_index}                          → chunk-level hash
  job:{job_id}:chunk:{chunk_index}:segment:{segment_index}  → segment-level hash
  inflight:{stage}:{item_id}                                → inflight claim (TTL)
  worker:{worker_id}                                        → worker runtime hash
  job:{job_id}:audit                                        → audit trail list
  queue:{stage}                                             → stage queue (Redis List)
  metrics:{stage}                                           → stage metrics hash
"""


def all_jobs_key() -> str:
    """Return the Redis key for the set of all known job IDs."""
    return "jobs:all"


def active_jobs_key() -> str:
    """Return the Redis key for the set of active (in-pipeline) job IDs."""
    return "jobs:active"


def pipeline_active_jobs_key() -> str:
    """Return the Redis key for the set of active rendering pipeline job IDs."""
    return "pipeline:active_jobs"


def job_key(job_id: str) -> str:
    """Return the Redis key for a job-level hash.

    Args:
        job_id: Unique identifier for the job.

    Returns:
        Redis key string, e.g. ``"job:abc123"``.
    """
    return f"job:{job_id}"


def chunk_key(job_id: str, chunk_index: int) -> str:
    """Return the Redis key for a chunk-level hash.

    Args:
        job_id: Unique identifier for the job.
        chunk_index: Zero-based index of the chunk within the job.

    Returns:
        Redis key string, e.g. ``"job:abc123:chunk:0"``.
    """
    return f"job:{job_id}:chunk:{chunk_index}"


def segment_key(job_id: str, chunk_index: int, segment_index: int) -> str:
    """Return the Redis key for a segment-level hash.

    Args:
        job_id: Unique identifier for the job.
        chunk_index: Zero-based index of the chunk within the job.
        segment_index: Zero-based index of the segment within the chunk.

    Returns:
        Redis key string, e.g. ``"job:abc123:chunk:0:segment:2"``.
    """
    return f"job:{job_id}:chunk:{chunk_index}:segment:{segment_index}"


def no_transcript_key(job_id: str, chunk_index: int, no_transcript_index: int) -> str:
    return f"job:{job_id}:chunk:{chunk_index}:no_transcript:{no_transcript_index}"


def gap_key(job_id: str, chunk_index: int, gap_index: int) -> str:
    return f"job:{job_id}:chunk:{chunk_index}:gap:{gap_index}"


def lang_field(field: str, language: str | None = None) -> str:
    """Return a per-language field name.

    Vietnamese (``"vi"``) uses the bare *field* name for backward
    compatibility.  Any other language gets a ``{field}:{language}``
    suffix so the job hash can hold per-language values simultaneously.

    Examples:
        ``lang_field("tts_state", "vi")`` → ``"tts_state"``
        ``lang_field("tts_state", "th")`` → ``"tts_state:th"``
    """
    if language is None or language == "vi":
        return field
    return f"{field}:{language}"


def stage_retry_field(stage: str, language: str | None = None) -> str:
    base, _, lane = stage.partition(":")
    if base in {"tts", "overlay_chunk", "final_concat", "publish"}:
        return lang_field(f"stage_retry_at:{base}", lane or language)
    return f"stage_retry_at:{base}"


def read_stage_retry_at(fields: dict[str, str], stage: str, language: str | None = None) -> float:
    key = stage_retry_field(stage, language)
    value = fields.get(key)
    base = stage.partition(":")[0]
    if value is None and key == f"stage_retry_at:{base}" and fields.get(f"{base}_state") == "retry_scheduled":
        value = fields.get("stage_retry_at")
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0

def inflight_key(stage: str, item_id: str) -> str:
    """Return the Redis key for an inflight claim record.

    The key is created with a TTL when a worker claims an item and deleted
    when processing completes (success or failure).

    Args:
        stage: Pipeline stage name, e.g. ``"translate"``.
        item_id: Unique identifier for the item being processed.

    Returns:
        Redis key string, e.g. ``"inflight:translate:seg-42"``.
    """
    return f"inflight:{stage}:{item_id}"


def inflight_key_pattern() -> str:
    """Return the Redis scan pattern for inflight claim records."""
    return "inflight:*"


def worker_key(worker_id: str) -> str:
    """Return the Redis key for a worker runtime hash.

    Args:
        worker_id: Unique identifier for the worker process.

    Returns:
        Redis key string, e.g. ``"worker:translate-worker-1"``.
    """
    return f"worker:{worker_id}"


def worker_key_pattern() -> str:
    """Return the Redis scan pattern for worker runtime hashes."""
    return "worker:*"


def worker_id_from_key(key: str) -> str:
    """Return a worker id from a Redis worker runtime key."""
    return key[len("worker:"):]


def recovery_lock_key(item_id: str) -> str:
    """Return the Redis key for a recovery deduplication lock."""
    return f"recovery_lock:{item_id}"


def recovery_lock_key_pattern() -> str:
    """Return the Redis scan pattern for recovery deduplication locks."""
    return "recovery_lock:*"


def audit_key(job_id: str) -> str:
    """Return the Redis key for a job's audit trail list.

    Audit records are appended with RPUSH and read with LRANGE.

    Args:
        job_id: Unique identifier for the job.

    Returns:
        Redis key string, e.g. ``"job:abc123:audit"``.
    """
    return f"job:{job_id}:audit"


def queue_key(stage: str) -> str:
    """Return the Redis key for a stage's work queue (Redis List).

    Args:
        stage: Pipeline stage name, e.g. ``"stt"``.

    Returns:
        Redis key string, e.g. ``"queue:stt"``.
    """
    return f"queue:{stage}"


def priority_queue_key(stage: str) -> str:
    """Return the priority sibling key for *stage* (``queue:{stage}:priority``)."""
    return f"queue:{stage}:priority"


def stage_queue_keys(stage: str) -> list[str]:
    """Return every physical queue key that can hold items for *stage*.

    Stages listed in ``PRIORITY_QUEUE_STAGES`` have a ``queue:{stage}:priority``
    sibling drained before the base queue; recovery, cleanup and metrics must
    consider BOTH keys or priority-lane items become invisible to them.
    """
    from sever.core.contracts import PRIORITY_QUEUE_STAGES

    if stage in PRIORITY_QUEUE_STAGES:
        return [priority_queue_key(stage), queue_key(stage)]
    return [queue_key(stage)]


def metrics_key(stage: str) -> str:
    """Return the Redis key for a stage's metrics hash.

    Args:
        stage: Pipeline stage name, e.g. ``"tts"``.

    Returns:
        Redis key string, e.g. ``"metrics:tts"``.
    """
    return f"metrics:{stage}"


def latency_key(stage: str) -> str:
    """Return the Redis key for a stage's latency Sorted Set.

    Args:
        stage: Pipeline stage name, e.g. ``"tts"``.

    Returns:
        Redis key string, e.g. ``"latency:tts"``.
    """
    return f"latency:{stage}"


def worker_control_key(worker_name: str) -> str:
    """Return the Redis key for a worker type's desired control state."""
    return f"sv2:worker-control:{worker_name}"


# ---------------------------------------------------------------------------
# Watcher & Playlist Keys (Compatibility with Legacy Watcher)
# ---------------------------------------------------------------------------

def watcher_queue() -> str:
    return "queue:watcher"


def playlist_sources_all() -> str:
    return "source:playlist:all"


def playlist_source_key(playlist_id: str) -> str:
    return f"source:playlist:{playlist_id}"


def playlist_source_queue_key(playlist_id: str) -> str:
    return f"source:playlist:{playlist_id}:queue"


def playlist_source_seen_key(playlist_id: str) -> str:
    return f"source:playlist:{playlist_id}:seen"


def watcher_source_jobs_key(source_id: str) -> str:
    """Secondary index: Redis Set chứa job_id của từng watcher source."""
    return f"watcher:source:{source_id}:jobs"


def series_episodes_key(series_key: str) -> str:
    """ZSET: score = episode_number, value = job_id cho từng series."""
    return f"series:{series_key}:episodes"


def shortfilm_batches_all() -> str:
    return "batch:shortfilm:all"


def shortfilm_batch_key(batch_id: str) -> str:
    return f"batch:shortfilm:{batch_id}"


def shortfilm_batch_episodes_key(batch_id: str) -> str:
    return f"batch:shortfilm:{batch_id}:episodes"


def shortfilm_batch_seen_key(batch_id: str) -> str:
    return f"batch:shortfilm:{batch_id}:seen"


# ---------------------------------------------------------------------------
# System Logs & Identities
# ---------------------------------------------------------------------------

def system_logs_key() -> str:
    """Return the Redis key for the system-wide log list."""
    return "logs:system"


def browser_profiles_all_key() -> str:
    """Return the Redis key for the set of all browser profile IDs."""
    return "sv2:profiles:browser:all"


def browser_controller_commands_key() -> str:
    return "sv2:browser-controller:commands"


def browser_profile_key(profile_id: str) -> str:
    """Return the Redis key for a specific browser profile hash."""
    return f"sv2:profiles:browser:{profile_id}"


def tts_voices_all_key() -> str:
    """Return the Redis key for the list of available TTS voices."""
    return "sv2:profiles:voices:all"
