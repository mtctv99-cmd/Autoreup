"""BlackboardClient — async Redis Blackboard access layer for sever.

All workflow state reads and writes go through this client so that key
construction, enum validation, and transition enforcement are centralised
in one place.

Usage::

    import redis.asyncio as aioredis
    from sever.core.blackboard import BlackboardClient

    redis_client = aioredis.from_url("redis://localhost:6379")
    bb = BlackboardClient(redis_client)

    status = await bb.get_job_status("job-123")
    await bb.set_job_status("job-123", JobStatus.PENDING, JobStatus.RUNNING)
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timezone
from typing import Any, Optional

import redis.asyncio as aioredis
from redis.exceptions import WatchError

from sever.core.contracts import (
    CHUNK_STAGE_FIELDS,
    JOB_STAGE_FIELDS,
    PIPELINE_STAGES,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGE_FIELDS,
    validate_queue_item,
    stage_item_aliases,
    normalize_target_languages,
    normalize_audio_job_item,
)
from sever.core.enums import JobStatus, StageState
from sever.core.events import AuditTrailRecord
from sever.core.keys import active_jobs_key, all_jobs_key, audit_key, chunk_key, gap_key, inflight_key, job_key, lang_field, no_transcript_key, pipeline_active_jobs_key, queue_key, segment_key, series_episodes_key
from sever.core.lua_scripts import LUA_CAS_HASH_FIELD, LUA_CREATE_JOB, LUA_ENQUEUE_DEDUP, LUA_RECOVERY_SCHEDULE
from sever.core.transitions import validate_job_transition, validate_stage_transition

logger = logging.getLogger(__name__)

# Mặc định đặt TTL 14 ngày cho các job đã kết thúc hoàn toàn (không bao gồm ready_for_upload/uploading).
_DEFAULT_REDIS_JOB_TTL_SECONDS = 14 * 86400
_FINAL_EXPIRE_JOB_STATUSES = frozenset({
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
    JobStatus.UPLOADED,
    JobStatus.UPLOAD_FAILED,
})


from sever.config.static import get_redis_job_ttl_seconds


def _stage_field(stage: str) -> str:
    return stage if stage.endswith("_state") else f"{stage}_state"


def _audio_replay_row(raw, job_id: str, revision: str) -> dict | None:
    try:
        item = json.loads(raw)
    except ValueError:
        return None
    if (isinstance(item, dict) and item.get("job_id") == job_id
            and str(item.get("revision", "0")) == revision):
        return item
    return None


class BlackboardClient:
    """Async client for reading and writing workflow state on the Redis Blackboard.

    All write helpers enforce the state transition matrix before persisting
    changes.  Inflight claim records are serialised as JSON strings so that
    the full payload is stored in a single Redis key (with TTL).

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
    """

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        # ``register_script`` lets the client cache the SHA1 and use EVALSHA
        # automatically on subsequent calls. ``_FakeRedis`` exposes the same
        # method for tests so production and unit-test paths stay identical.
        self._cas_hash_field = redis.register_script(LUA_CAS_HASH_FIELD)
        self.redis_client = redis
        self._enqueue_dedup = redis.register_script(LUA_ENQUEUE_DEDUP)
        self._create_job = redis.register_script(LUA_CREATE_JOB)
        self._recovery_schedule = redis.register_script(LUA_RECOVERY_SCHEDULE)

    async def _revision_eval(self, script, keys, *args, timestamp=None):
        from sever.core.revisions import lease_context
        lease = lease_context.get()
        if lease:
            keys = (*keys, lease[0])
            args = (*args, lease[1])
        if timestamp is not None:
            args = (*args, *((timestamp,) if lease else ("", timestamp)))
        return await self._redis.eval(script, len(keys), *keys, *args)

    async def commit_audio_chunks(self, job_id, rows, updated_at, job_fields, *, enqueue_stt: bool = False) -> None:
        from sever.core.lua_scripts import LUA_AUDIO_CHUNKS_COMMIT
        from sever.core.revisions import ObsoleteRevision, lease_context, revision_context

        context = revision_context.get()
        revision = context[2] if context and context[:2] == (job_id, 'audio_chunk') else job_fields.get('revision:audio_chunk', '0')
        lease = lease_context.get()
        if lease and lease[0] != inflight_key('audio_chunk', job_id):
            raise ObsoleteRevision('audio metadata commit belongs to a different lease')
        keys = [job_key(job_id), *(chunk_key(job_id, i) for i in range(len(rows)))]
        stt_payload = ''
        if lease:
            keys.append(lease[0])
            if enqueue_stt:
                stt_items = [
                    {"job_id": job_id, "chunk_index": i, "item_id": f"{job_id}:chunk:{i}"}
                    for i in range(len(rows))
                ]
                stt_payload = json.dumps(stt_items, sort_keys=True)
                keys.append(queue_key('stt'))
        if not await self._redis.eval(LUA_AUDIO_CHUNKS_COMMIT, len(keys), *keys, str(revision),
                                      lease[1] if lease else '', json.dumps(rows), updated_at,
                                      job_fields.get('target_languages', ''), stt_payload):
            raise ObsoleteRevision('audio metadata commit lost ownership or found existing chunks')

    async def _revision_write(self, job_id, key, fields):
        from sever.core.revisions import revision_context, ObsoleteRevision, LUA_REVISION_WRITE
        context = revision_context.get()
        if context and context[0] == job_id:
            if not await self._revision_eval(LUA_REVISION_WRITE, (job_key(job_id), key),
                                          "revision:" + context[1], context[2], json.dumps(fields)):
                raise ObsoleteRevision("stage inputs changed during execution")
        else:
            await self._redis.hset(key, mapping=fields)

    async def edit_segment(self, job_id, chunk_index, segment_index, fields, *, expected_revision, language="vi"):
        """Atomically retain operator edits and invalidate affected descendants.

        Job-scoped revisions deliberately cancel all in-flight descendants so
        there is no window in which an old completion can overwrite the edit.
        """
        from sever.core.revisions import LUA_EDIT_SEGMENT
        allowed = {"text", "src_text", "translated", "start_ms", "end_ms"}
        if not fields or set(fields) - allowed:
            raise ValueError("unsupported segment edit fields")
        source = bool(set(fields) & {"text", "src_text"})
        translation = "translated" in fields
        stages = (["stt", "translate", "tts", "overlay_chunk", "final_concat"] if source else
                  ["tts", "overlay_chunk", "final_concat"] if translation else ["overlay_chunk", "final_concat"])
        job = await self.get_job_fields(job_id)
        if not job:
            raise ValueError("job not found")
        old = await self.get_segment_fields(job_id, chunk_index, segment_index)
        if not old:
            raise ValueError("segment not found")
        from sever.core.contracts import normalize_target_languages
        languages = normalize_target_languages(job)
        updates = {str(k): str(v) for k, v in fields.items()}
        if translation:
            updates["manual_translation:" + language] = str(fields["translated"])
            if language != "vi":
                updates["translated_" + language] = updates.pop("translated")
        if source:
            updates["manual_source_text"] = str(fields.get("text", fields.get("src_text", "")))
            updates["text"] = updates["manual_source_text"]
            updates["source_verified"] = "false"
            updates["source_quality_fingerprint"] = ""
        if set(fields) & {"start_ms", "end_ms"}:
            updates["source_verified"] = "false"
            updates["source_quality_fingerprint"] = ""
        for key in ("start_ms", "end_ms"):
            if key in fields:
                updates[key.removesuffix("_ms")] = str(float(fields[key]) / 1000)
        keys = [job_key(job_id), segment_key(job_id, chunk_index, segment_index), f"job:{job_id}:edit_history"]
        extras = []
        # All dependent stages of this job share one revision namespace. Reset
        # their completed states together, retaining text and all old artifacts.
        for ci in range(int(job.get("num_chunks") or 1)):
            chunk = await self.get_chunk_fields(job_id, ci)
            affected_languages = languages
            chunk_updates = {"overlay_chunk_state" + (":" + lang if lang != "vi" else ""): "pending"
                             for lang in affected_languages}
            if ci == chunk_index and (source or set(fields) & {"start_ms", "end_ms"}):
                segments = json.loads(chunk.get("segments") or "[]")
                for segment in segments:
                    if int(segment.get("index", -1)) == segment_index:
                        segment.update({k: v for k, v in updates.items() if k in {"text", "start", "end", "start_ms", "end_ms"}})
                chunk_updates["segments"] = json.dumps(segments, ensure_ascii=False)
                # An edited transcript supersedes in-flight recognition, while
                # keeping its real audio identity and the operator's text.
                if source:
                    chunk_updates["stt_state"] = "done"
            keys.append(chunk_key(job_id, ci)); extras.append(json.dumps(chunk_updates))
            if source or translation:
                for si in range(int(chunk.get("total_segments") or 0)):
                    keys.append(segment_key(job_id, ci, si))
                    extras.append(json.dumps({"tts_state" + (":" + lang if lang != "vi" else ""): "pending" for lang in affected_languages}))
        job_updates = {"final_concat_state" + (":" + lang if lang != "vi" else ""): "pending" for lang in affected_languages}
        job_updates["status"] = "pending"
        if source:
            job_updates.update({"translate_state" + (":" + lang if lang != "vi" else ""): "pending" for lang in languages})
        keys.append(job_key(job_id)); extras.append(json.dumps(job_updates))
        history = json.dumps({"chunk_index": chunk_index, "segment_index": segment_index,
                              "language": language, "before": old, "edit": fields,
                              "revision": expected_revision + 1}, ensure_ascii=False)
        result = await self._redis.eval(LUA_EDIT_SEGMENT, len(keys), *keys, str(expected_revision),
                                       json.dumps(updates), json.dumps(stages), history, *extras)
        if int(result) < 0:
            raise ValueError("edit revision conflict")
        return int(result)

    async def reset_series_doctor_retry_budget(self, job_id: str) -> None:
        """Reset the ephemeral doctor budget after an accepted manual retry."""
        await self._redis.delete(
            f"series:doctor:attempts:{job_id}",
            f"series:doctor:cooldown:{job_id}",
        )

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------

    async def hget(self, key: str, field: str) -> Optional[str]:
        """Read a single field from a Redis hash.

        Passthrough to the underlying Redis client so callers that receive a
        ``BlackboardClient`` reference (e.g. observer worker) can read arbitrary
        hash fields without needing a separate raw client.

        Args:
            key: Redis key.
            field: Hash field name.

        Returns:
            The field value as a string, or ``None`` if the key or field
            does not exist.
        """
        raw: Optional[bytes] = await self._redis.hget(key, field)
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else str(raw)

    async def get_job_status(self, job_id: str) -> Optional[JobStatus]:
        """Return the current ``job.status`` for *job_id*, or ``None`` if absent.

        Args:
            job_id: Unique job identifier.

        Returns:
            A :class:`~sever.core.enums.JobStatus` member, or ``None`` when
            the key or field does not exist, or the stored value is corrupt.
        """
        raw: Optional[bytes] = await self._redis.hget(job_key(job_id), "status")
        if raw is None:
            return None
        value = raw.decode() if isinstance(raw, bytes) else raw
        try:
            return JobStatus(value)
        except ValueError:
            logger.error(
                "get_job_status: corrupt status value %r for job %s — auto-healing",
                value,
                job_id,
            )
            # Auto-heal: fetch full job hash and heal corrupt status in place
            job_hash = await self._redis.hgetall(job_key(job_id))
            await self.heal_corrupt_job_status(job_id, {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v for k, v in job_hash.items()})
            healed_raw: Optional[bytes] = await self._redis.hget(job_key(job_id), "status")
            if healed_raw is not None:
                healed_value = healed_raw.decode() if isinstance(healed_raw, bytes) else healed_raw
                try:
                    return JobStatus(healed_value)
                except ValueError:
                    pass
            return None

    async def job_is_authoritative(self, job_id: str) -> bool:
        return await self._redis.sismember(all_jobs_key(), job_id)

    async def job_is_active(self, job_id: str) -> bool:
        """Return ``True`` when *job_id* is in ``jobs:active`` (still in pipeline lifecycle)."""
        return await self._redis.sismember(active_jobs_key(), job_id)

    async def get_active_job_ids(self) -> set[str]:
        """Return all job IDs from the ``jobs:active`` set (pipeline-active jobs only)."""
        raw = await self._redis.smembers(active_jobs_key())
        return {
            member.decode() if isinstance(member, bytes) else str(member)
            for member in raw
        }

    async def add_job_to_active(self, job_id: str) -> int:
        """Add *job_id* to ``jobs:active``. Returns 1 if newly added, 0 if already present."""
        return await self._redis.sadd(active_jobs_key(), job_id)

    async def remove_job_from_active(self, job_id: str) -> int:
        """Remove *job_id* from ``jobs:active``. Returns 1 if removed, 0 if absent."""
        return await self._redis.srem(active_jobs_key(), job_id)

    async def expire_job_keys(self, job_id: str, ttl_seconds: int | None = None) -> int:
        """Gắn TTL cho ``job:{job_id}`` và các key con khi job đã kết thúc hoàn toàn."""
        ttl = get_redis_job_ttl_seconds() if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            return 0
        keys_to_expire = [job_key(job_id)]
        cursor = 0
        while True:
            cursor, batch = await self._redis.scan(cursor=cursor, match=f"job:{job_id}:*", count=200)
            for k in batch:
                keys_to_expire.append(k.decode() if isinstance(k, bytes) else str(k))
            if cursor == 0:
                break
        applied = 0
        for key in keys_to_expire:
            if await self._redis.expire(key, ttl):
                applied += 1
        return applied

    async def persist_job_keys(self, job_id: str) -> None:
        """Gỡ bỏ TTL trên các key của job khi job được kích hoạt lại để retry."""
        persist_fn = getattr(self._redis, "persist", None)
        if persist_fn is None:
            return
        keys_to_persist = [job_key(job_id)]
        cursor = 0
        while True:
            cursor, batch = await self._redis.scan(cursor=cursor, match=f"job:{job_id}:*", count=200)
            for k in batch:
                keys_to_persist.append(k.decode() if isinstance(k, bytes) else str(k))
            if cursor == 0:
                break
        for key in keys_to_persist:
            await persist_fn(key)

    async def reactivate_job_for_retry(self, job_id: str) -> None:
        """Kích hoạt lại job đã thất bại hoặc bị hủy khi thực hiện retry thủ công."""
        await self._redis.hset(
            job_key(job_id),
            mapping={
                "status": JobStatus.RUNNING.value,
                "error": "",
                "error_message": "",
                "error_code": "",
            },
        )
        await self.persist_job_keys(job_id)
        await self.add_job_to_active(job_id)

    async def get_job_fields(self, job_id: str) -> dict[str, str]:
        raw: dict = await self._redis.hgetall(job_key(job_id))
        return {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in raw.items()
        }

    async def get_chunk_fields(self, job_id: str, chunk_index: int) -> dict[str, str]:
        raw: dict = await self._redis.hgetall(chunk_key(job_id, chunk_index))
        return {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in raw.items()
        }

    async def get_stage_state(
        self,
        job_id: str,
        stage: str,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
        language: str | None = None,
    ) -> Optional[StageState]:
        """Return the current state of *stage* for *job_id* at its owning scope."""
        key, field = self._stage_state_key_field(
            job_id, stage, chunk_index=chunk_index, segment_index=segment_index, language=language
        )

        raw: Optional[bytes] = await self._redis.hget(key, field)
        if raw is None:
            return None
        value = raw.decode() if isinstance(raw, bytes) else raw
        try:
            return StageState(value)
        except ValueError:
            logger.warning(
                "Unknown stage state value %r for job %s stage %s", value, job_id, stage
            )
            return None

    async def get_segment_fields(
        self, job_id: str, chunk_index: int, segment_index: int
    ) -> dict[str, str]:
        """Return all fields of a segment hash as a plain ``dict[str, str]``.

        Args:
            job_id: Unique job identifier.
            chunk_index: Zero-based chunk index.
            segment_index: Zero-based segment index.

        Returns:
            Dictionary of field → value strings.  Empty dict when the key
            does not exist.
        """
        key = segment_key(job_id, chunk_index, segment_index)
        raw: dict = await self._redis.hgetall(key)
        return {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }

    async def get_no_transcript_fields(
        self, job_id: str, chunk_index: int, no_transcript_index: int
    ) -> dict[str, str]:
        key = no_transcript_key(job_id, chunk_index, no_transcript_index)
        raw: dict = await self._redis.hgetall(key)
        if not raw:
            raw = await self._redis.hgetall(gap_key(job_id, chunk_index, no_transcript_index))
        return {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }

    async def set_no_transcript_fields(
        self,
        job_id: str,
        chunk_index: int,
        no_transcript_index: int,
        fields: dict[str, str],
    ) -> None:
        if not fields:
            return
        key = no_transcript_key(job_id, chunk_index, no_transcript_index)
        await self._revision_write(job_id, key, fields)

    async def get_gap_fields(
        self, job_id: str, chunk_index: int, gap_index: int
    ) -> dict[str, str]:
        return await self.get_no_transcript_fields(job_id, chunk_index, gap_index)

    async def set_gap_fields(
        self,
        job_id: str,
        chunk_index: int,
        gap_index: int,
        fields: dict[str, str],
    ) -> None:
        await self.set_no_transcript_fields(job_id, chunk_index, gap_index, fields)

    async def get_inflight(
        self, stage: str, item_id: str
    ) -> Optional[dict[str, str]]:
        """Return the inflight claim payload for *(stage, item_id)*, or ``None``.

        The value is stored as a JSON string in a plain Redis key (with TTL).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier used when the claim was created.

        Returns:
            Decoded payload dict, or ``None`` when the key is absent / expired.
        """
        key = inflight_key(stage, item_id)
        raw: Optional[bytes] = await self._redis.get(key)
        if raw is None:
            return None
        text = raw.decode() if isinstance(raw, bytes) else raw
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Corrupt inflight payload for %s/%s: %r", stage, item_id, text)
            return None

    async def is_inflight_valid(self, stage: str, item_id: str) -> bool:
        """Return ``True`` when a non-expired inflight key exists for *(stage, item_id)*.

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.

        Returns:
            ``True`` if the key exists (TTL > 0), ``False`` otherwise.
        """
        base_stage = stage.partition(":")[0]
        return any([await self._redis.exists(inflight_key(base_stage, alias))
                    for alias in stage_item_aliases(stage, item_id)])

    async def park_pipeline_slot(
        self, job_id: str, expected: dict[str, str], *, finished: bool = False, preserve_replay_queue: bool = False,
    ) -> bool:
        from sever.core.lua_scripts import LUA_PARK_PIPELINE_SLOT

        parent = job_key(job_id)
        raw_generation = await self._redis.hget(parent, "pipeline_lease_seq") or ""
        generation = raw_generation.decode() if isinstance(raw_generation, bytes) else raw_generation
        # ponytail: SCAN keeps Redis responsive; use an expiry-aware per-job lease index if scan traffic grows.
        for pattern in (inflight_key("*", f"{job_id}*"), inflight_key("*", f"job:{job_id}:*")):
            async for raw in self._redis.scan_iter(match=pattern, count=200):
                key = raw.decode() if isinstance(raw, bytes) else raw
                identity = key.split(":", 2)[-1].removeprefix("job:")
                if identity.partition(":")[0] == job_id:
                    return False
        args = (LUA_PARK_PIPELINE_SLOT, 2, parent, pipeline_active_jobs_key(), job_id, json.dumps(expected),
                generation, "1" if finished else "0", str(datetime.now(tz=timezone.utc).timestamp()))
        if not preserve_replay_queue:
            return bool(await self._redis.eval(*args))
        # ponytail: inspect this audio queue only before reclaiming a stale slot.
        # WATCH covers concurrent pop/push; the generation covers a late claim.
        queue = queue_key("audio_chunk")
        try:
            async with self._redis.pipeline() as tx:
                await tx.watch(parent, queue)
                for raw in await tx.lrange(queue, 0, -1):
                    row = _audio_replay_row(raw, job_id, expected.get("revision:audio_chunk", "0"))
                    if row is None or row.get("audio_replay_admission", "") != expected.get("audio_replay_admission", ""):
                        continue
                    try:
                        validate_queue_item("audio_chunk", row)
                    except ValueError:
                        continue
                    return False
                tx.multi()
                tx.eval(*args)
                return bool((await tx.execute())[0])
        except WatchError:
            return False

    async def get_pipeline_slot_limit(self) -> int:
        from sever.config.static import get_max_active_pipeline_jobs

        for key in ("sv2:pipeline:max_active_jobs", "pipeline:max_active_jobs"):
            value = await self._redis.get(key)
            if value:
                try:
                    return max(1, int(value))
                except (TypeError, ValueError):
                    continue
        return get_max_active_pipeline_jobs()

    async def schedule_missing_audio_replay(
        self, job_id: str, fields: dict[str, str], output_dir: str | None = None, *, resume: bool = False,
    ) -> bool:
        """Admit an isolated audio replay or restore its delivery without touching media."""
        if fields.get("status") not in ({"running", "interrupted"} if output_dir is None else {"running"}):
            return False
        updates = {"status": "running", "audio_chunk_state": "pending", "queue_state": "queued", "runtime_state": "idle",
                   "updated_at": datetime.now(tz=timezone.utc).isoformat()}
        clear = ["pipeline_slot_released", "stage_retry_at", "stage_retry_at:audio_chunk"]
        now = datetime.now(tz=timezone.utc).timestamp()
        updates["audio_replay_admitted_at"] = str(now)
        if output_dir is None:
            from sever.core.keys import read_stage_retry_at

            try:
                if float(fields.get("audio_replay_parked_at") or 0) + 60 > now:
                    return False
            except ValueError:
                return False
            if read_stage_retry_at(fields, "audio_chunk") > now:
                return False
            state = fields.get("audio_chunk_state")
            if (not fields.get("audio_replay_source_dir") or fields.get("recovery_terminal") == "true"
                    or state not in ({"pending", "running", "retry_scheduled"} if resume else {"pending", "retry_scheduled"})
                    or (not resume and fields.get("pipeline_slot_released") != "true")
                    or fields.get("num_chunks")):
                return False
            if state == "retry_scheduled":
                updates["audio_chunk_state"] = state
            revision = fields.get("revision:audio_chunk", "0")
            if not revision or not revision.isdecimal():
                return False
        else:
            if (fields.get("audio_chunk_state"), fields.get("recovery_terminal"),
                    fields.get("recovery_terminal_stage"), fields.get("recovery_terminal_reason")) != (
                "failed", "true", "audio_chunk", "operator_cached_downstream_review:audio_chunk_replay",
            ):
                return False
            try:
                revisions = {key: str(int(fields.get(key, "0")) + 1)
                             for key in (f"revision:{stage}" for stage in PIPELINE_STAGES[4:])}
            except ValueError:
                return False
            revision = revisions["revision:audio_chunk"]
            updates.update(revisions, output_dir=output_dir, audio_replay_source_dir=fields["output_dir"])
            clear.extend(("num_chunks", "total_chunks", "recovery_terminal", "recovery_terminal_reason",
                          "recovery_terminal_stage", "error_code", "error_message"))
        from uuid import uuid4

        clear.append("audio_replay_parked_at")
        admission = (fields.get("audio_replay_admission") if output_dir is None and resume
                     and fields.get("pipeline_slot_released") != "true" else None) or uuid4().hex
        updates["audio_replay_admission"] = admission
        payload = {"job_id": job_id, "item_id": job_id, "revision": revision, "audio_replay_admission": admission}
        validate_queue_item("audio_chunk", payload)
        parent = job_key(job_id)
        active, slots, queue = active_jobs_key(), pipeline_active_jobs_key(), queue_key("audio_chunk")
        # A stage lease claimant bumps the watched parent, even if it arrives after SCAN.
        try:
            async with self._redis.pipeline() as tx:
                await tx.watch(parent, active, slots, queue, "sv2:pipeline:max_active_jobs", "pipeline:max_active_jobs")
                limit = await self.get_pipeline_slot_limit()
                raw = await tx.hgetall(parent)
                current = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                           for k, v in raw.items()}
                if current != fields or not await tx.sismember(active, job_id):
                    return False
                if await tx.type(queue) not in (b"none", b"list", "none", "list"):
                    return False
                if not await tx.sismember(slots, job_id) and await tx.scard(slots) >= limit:
                    return False
                for pattern in (f"{parent}:chunk:*", f"inflight:*:{job_id}*", f"inflight:*:{parent}*"):
                    async for _ in self._redis.scan_iter(match=pattern, count=5000):
                        return False
                # Keep the first schema-valid delivery in place; discard same-revision duplicates only.
                duplicates = []
                keep = kept_raw = None
                kept_rank = -1
                current_token = fields.get("audio_replay_admission") or ""
                canonical = payload
                for index, raw_row in enumerate(await tx.lrange(queue, 0, -1)):
                    queued = _audio_replay_row(raw_row, job_id, revision)
                    if queued is None:
                        continue
                    try:
                        queued = normalize_audio_job_item(queued)
                    except ValueError:
                        duplicates.append(index)
                        continue
                    queued_token = queued.get("audio_replay_admission") or ""
                    rank = 1 if queued_token == current_token else 0 if not queued_token else -1
                    if rank > kept_rank:
                        if keep is not None:
                            duplicates.append(keep)
                        keep, kept_raw, kept_rank = index, raw_row, rank
                        payload = {**queued, **canonical}
                    else:
                        duplicates.append(index)
                serialized = json.dumps(payload, sort_keys=True)
                if isinstance(kept_raw, bytes):
                    kept_raw = kept_raw.decode()
                if (resume and kept_raw == serialized and not duplicates and await tx.sismember(slots, job_id)
                        and fields.get("pipeline_slot_released") != "true"
                        and all(fields.get(key) == updates[key] for key in
                                ("status", "audio_chunk_state", "queue_state", "runtime_state", "audio_replay_admission"))):
                    return False
                tx.multi()
                tx.hset(parent, mapping=updates)
                tx.hdel(parent, *clear)
                tx.sadd(slots, job_id)
                if keep is None:
                    tx.rpush(queue, serialized)
                else:
                    tx.lset(queue, keep, serialized)
                if duplicates:
                    marker = f"audio-replay-duplicate:{admission}"
                    for index in duplicates:
                        tx.lset(queue, index, marker)
                    tx.lrem(queue, len(duplicates), marker)
                await tx.execute()
        except WatchError:
            return False
        return True

    async def restore_parked_audio_backlog(self) -> bool:
        # Only called when a new job could take a free slot. Leave unavailable
        # replays (cooldown, live lease, partial cache) to normal recovery.
        jobs = sorted(await self.get_active_job_ids())
        if not jobs:
            return False
        async with self._redis.pipeline(transaction=False) as tx:
            for job_id in jobs:
                tx.hgetall(job_key(job_id))
            raw_jobs = await tx.execute()
        for job_id, raw in zip(jobs, raw_jobs):
            fields = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                      for k, v in raw.items()}
            if fields.get("audio_replay_source_dir") and fields.get("pipeline_slot_released") == "true":
                if await self.schedule_missing_audio_replay(job_id, fields):
                    return True
        return False

    async def claim_audio_queue_item(self, worker_id: str, token: str, ttl: int, claimed_at: str) -> dict | None:
        from sever.core.lua_scripts import LUA_AUDIO_QUEUE_CLAIM

        queue = queue_key("audio_chunk")
        slot_limit = await self.get_pipeline_slot_limit()
        index = 0
        # ponytail: peek a page at a time so a parked or leased head does not block peers.
        while rows := await self._redis.lrange(queue, index, index + 31):
            for raw in rows:
                row = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
                try:
                    decoded = json.loads(row)
                    if not isinstance(decoded, dict):
                        raise ValueError("queue payload must be a JSON object")
                    item = normalize_audio_job_item(decoded)
                    job_id = item["job_id"]
                except ValueError as exc:
                    item, job_id = {}, ""
                    dead_letter = json.dumps({"queue": queue, "raw_payload": row, "error": str(exc)})
                revision, admission = str(item.get("revision", "0")), str(item.get("audio_replay_admission") or "")
                claim = {"worker_id": worker_id, "stage": "audio_chunk", "job_id": job_id,
                         "lease_token": token, "claimed_at": claimed_at, "heartbeat_at": claimed_at,
                         "revision": revision, "audio_replay_admission": admission}
                result = await self._redis.eval(
                    LUA_AUDIO_QUEUE_CLAIM, 4, queue, job_key(job_id), inflight_key("audio_chunk", job_id),
                    pipeline_active_jobs_key(), index, raw, job_id, revision, admission, json.dumps(claim), ttl,
                    datetime.now(tz=timezone.utc).timestamp(), "" if job_id else dead_letter, slot_limit,
                )
                if result == 1:
                    return {**item, "_source_queue": queue, "_audio_queue_row": raw}
                if result == -1:
                    return None  # list changed under this consumer; retry from the head
                if result == 3:
                    fields = await self.get_job_fields(job_id)
                    if str(item.get("revision", "0")) == fields.get("revision:audio_chunk", "0"):
                        if await self.schedule_missing_audio_replay(job_id, fields, resume=True):
                            return None  # admission may have rewritten list positions
                if result in (2, 3):
                    index += 1
        return None

    async def start_claimed_audio_item(self, item: dict) -> bool:
        from sever.core.lua_scripts import LUA_AUDIO_QUEUE_START
        from sever.core.revisions import lease_context

        lease = lease_context.get()
        job_id = item["job_id"]
        if not lease or lease[0] != inflight_key("audio_chunk", job_id):
            return False
        now = datetime.now(tz=timezone.utc)
        return bool(await self._redis.eval(
            LUA_AUDIO_QUEUE_START, 4, job_key(job_id), queue_key("audio_chunk"), lease[0],
            pipeline_active_jobs_key(), lease[1], str(item.get("revision", "0")), item["_audio_queue_row"],
            now.isoformat(), str(item.get("audio_replay_admission") or ""), job_id, now.timestamp(),
        ))

    async def clear_missing_queue_state(
        self, job_id: str, stage: str, item_id: str, scope: str, observed: dict[str, str],
        contains: Callable[[Any, str, str], Awaitable[bool]], *, observed_revision: str | None = None,
    ) -> bool:
        from sever.core.keys import stage_queue_keys

        base, _, lane = stage.partition(":")
        parent = job_key(job_id)
        queues = stage_queue_keys(base)
        # Shared queue_state is safe to clear only if all lanes lack delivery/ownership.
        fields = await self.get_job_fields(job_id) if base in {"tts", "overlay_chunk", "final_concat", "publish"} else {}
        languages = normalize_target_languages(fields) if fields else []
        stages = {stage, *(f"{base}:{lang}" for lang in languages)}
        root = item_id.removesuffix(f":{lane or 'vi'}") if languages else item_id
        leases = {inflight_key(base, alias) for s in stages for alias in stage_item_aliases(s, root)}
        # Only cache misses that would mutate state recheck physical queues.
        try:
            async with self._redis.pipeline() as tx:
                await tx.watch(parent, scope, *queues, *leases)
                current = {k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                           for k, v in (await tx.hgetall(scope)).items()}
                if current != observed or current.get("queue_state") != "queued":
                    return False
                if await tx.exists(*leases):
                    return False
                revision = await tx.hget(parent, f"revision:{base}") or "0"
                revision = revision.decode() if isinstance(revision, bytes) else revision
                if observed_revision is not None and revision != observed_revision:
                    return False
                if languages:
                    actual = await tx.hget(parent, "target_languages") or ""
                    if (actual.decode() if isinstance(actual, bytes) else actual) != fields.get("target_languages", ""):
                        return False
                # ponytail: bounded repair; a large lane needs positive proof or a transactional membership index.
                if not hasattr(tx, "llen") or any([await tx.llen(queue) > 128 for queue in queues]):
                    return False
                for lane_stage in stages:
                    if await contains(tx, lane_stage, revision):
                        return False
                tx.multi()
                tx.hset(scope, "queue_state", "none")
                await tx.execute()
        except WatchError:
            return False
        return True

    async def schedule_stage_recovery(
        self, job_id: str, stage: str, expected: StageState | None, *,
        next_state: StageState = StageState.RETRY_SCHEDULED,
        chunk_index: int | None = None, segment_index: int | None = None,
        payload: dict[str, Any] | None = None,
        updates: dict[str, str] | None = None,
        expected_fields: dict[str, str] | None = None,
        guard_all_final_languages: bool = False,
        remove_queued: bool = False,
        clear_fields: Iterable[str] = (),
        automatic_parent: bool = False,
        fail_parent: bool = False,
        preserve_scope: bool = False,
        retry_item_id: str | None = None,
        retry_limit: int | None = None,
        allow_done_state: bool = False,
        observed_revision: str | None = None,
        require_missing_delivery: bool = False,
    ) -> bool:
        """Atomically admit recovery, including terminal/retry accounting and revisions.

        Explicit historical child ownership is opt-in via ``preserve_scope``.
        Retry identities use accounting aliases, independently of lease aliases.
        """
        from sever.core.contracts import recovery_item_aliases
        from sever.core.revisions import ObsoleteRevision, revision_context

        base, _, language = stage.partition(":")
        language = language or "vi"
        field = f"{base}_state"
        if base in {"tts", "overlay_chunk", "final_concat", "publish"} and language != "vi":
            field += f":{language}"
        base_field = f"{base}_state"
        if base_field not in (*JOB_STAGE_FIELDS, *CHUNK_STAGE_FIELDS, *SEGMENT_STAGE_FIELDS):
            raise ValueError(f"Unknown stage: {stage}")
        if preserve_scope and segment_index is not None:
            if chunk_index is None:
                raise ValueError(f"chunk_index is required with segment_index for {stage}")
            key = segment_key(job_id, chunk_index, segment_index)
            item_id = f"{job_id}:chunk:{chunk_index}:segment:{segment_index}"
        elif preserve_scope and chunk_index is not None:
            key = chunk_key(job_id, chunk_index)
            item_id = f"{job_id}:chunk:{chunk_index}"
        elif base_field in JOB_STAGE_FIELDS:
            key = job_key(job_id)
            item_id = f"{job_id}:translate" if base == "translate" else job_id
        elif base_field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index is required for {stage}")
            key = chunk_key(job_id, chunk_index)
            item_id = f"{job_id}:chunk:{chunk_index}"
        else:
            if chunk_index is None or segment_index is None:
                raise ValueError(f"chunk_index and segment_index are required for {stage}")
            key = segment_key(job_id, chunk_index, segment_index)
            item_id = f"{job_id}:chunk:{chunk_index}:segment:{segment_index}"
        if payload is not None:
            payload = normalize_audio_job_item(payload) if base == "audio_chunk" else validate_queue_item(base, payload)
        from sever.core.keys import stage_queue_keys

        multilingual = base in {"tts", "overlay_chunk", "final_concat", "publish"}
        job_fields = await self.get_job_fields(job_id) if (
            remove_queued or require_missing_delivery or base == "translate" or guard_all_final_languages or retry_item_id is not None
        ) else {}
        languages = normalize_target_languages(job_fields)
        aliases = stage_item_aliases(stage, item_id)
        if base == "translate":
            aliases.update(recovery_item_aliases(stage, item_id, languages=languages))
        # Broad final ownership guards must never widen queue removal to siblings.
        removal_aliases = sorted(aliases) if remove_queued or require_missing_delivery else []
        if guard_all_final_languages and base == "final_concat":
            for sibling in languages:
                aliases.update(stage_item_aliases(f"final_concat:{sibling}", job_id))
        keys = [key, queue_key(base), job_key(job_id), *[
            inflight_key(base, alias) for alias in sorted(aliases)
        ]]
        options: dict[str, Any] = {
            "automatic_parent": automatic_parent, "fail_parent": fail_parent,
            "stage": base, "terminal_stage": stage, "job_id": job_id,
            "allow_done_state": allow_done_state,
            "lease_count": len(aliases),
            "active_key_index": len(keys) + 1,
            "pipeline_active_key_index": len(keys) + 2,
        }
        keys.extend((active_jobs_key(), pipeline_active_jobs_key()))
        if observed_revision is not None:
            options["cleanup_revision"] = observed_revision
        if remove_queued or require_missing_delivery:
            options["require_missing_delivery"] = require_missing_delivery
            options["cleanup_revision"] = observed_revision if observed_revision is not None else job_fields.get(f"revision:{base}", "0")
            options["cleanup_queues"] = [2]
            for physical in stage_queue_keys(base):
                if physical != keys[1]:
                    keys.append(physical)
                    options["cleanup_queues"].append(len(keys))
            if multilingual:
                options["cleanup_language"] = language
                options["cleanup_languages"] = job_fields.get("target_languages", "")
                options["cleanup_root"] = item_id
                options["sibling_leases"] = []
                for sibling in languages:
                    if sibling != language:
                        for alias in stage_item_aliases(f"{base}:{sibling}", f"{item_id}:{sibling}"):
                            keys.append(inflight_key(base, alias))
                            options["sibling_leases"].append(len(keys))
        if base == "audio_chunk" and payload is not None:
            from uuid import uuid4

            options["new_audio_admission"] = uuid4().hex
        if automatic_parent and payload is not None and base not in {"job_init", "publish"}:
            options["pipeline_slot_limit"] = await self.get_pipeline_slot_limit()
        context = revision_context.get()
        if context and context[0] == job_id:
            options.update(owner_revision_field="revision:" + context[1],
                           owner_revision=str(context[2]))
        if retry_item_id is not None:
            from sever.config.static import (
                get_recovery_item_retry_attempts, get_retry_attempt_ttl_seconds,
            )
            retry_aliases = recovery_item_aliases(stage, retry_item_id, languages=languages)
            options["retry_limit"] = int(
                get_recovery_item_retry_attempts() if retry_limit is None else retry_limit
            )
            options["retry_ttl"] = get_retry_attempt_ttl_seconds()
            options["retry_attempt_indices"] = list(range(len(keys) + 1, len(keys) + 1 + len(retry_aliases)))
            keys.extend(f"retry:attempt:{alias}" for alias in retry_aliases)
            options["retry_hold_indices"] = list(range(len(keys) + 1, len(keys) + 1 + len(retry_aliases)))
            keys.extend(f"retry:hold:{alias}" for alias in retry_aliases)
        result = int(await self._recovery_schedule(
            keys=keys,
            args=[field, expected.value if expected is not None else "", next_state.value,
                  json.dumps(payload, sort_keys=True) if payload is not None else "",
                  json.dumps(updates or {}), json.dumps(expected_fields or {}),
                  json.dumps(removal_aliases), json.dumps(list(clear_fields)),
                  json.dumps(options)],
        ))
        if result == -2:
            raise ObsoleteRevision("obsolete task cannot schedule recovery")
        if result > 0 and (key == job_key(job_id) or fail_parent) and (
            fail_parent or (updates or {}).get("status") == JobStatus.FAILED.value
            or (updates or {}).get("recovery_terminal") == "true"
        ):
            await self.expire_job_keys(job_id)
        return result > 0


    # ------------------------------------------------------------------
    # Write helpers
    # ------------------------------------------------------------------

    async def fail_job_from_worker(self, job_id: str, error_fields: dict[str, str]) -> bool:
        """Close a job-scoped permanent failure and remove both indexes with its lease."""
        from sever.core.revisions import LUA_WORKER_FAIL_JOB, revision_context

        context = revision_context.get()
        if not context or context[0] != job_id:
            return False
        if not await self._revision_eval(LUA_WORKER_FAIL_JOB,
            (job_key(job_id), active_jobs_key(), pipeline_active_jobs_key()),
            "revision:" + context[1], str(context[2]), job_id, json.dumps(error_fields),
        ):
            return False
        await self.expire_job_keys(job_id)
        return True

    async def set_job_status(
        self, job_id: str, current: JobStatus, next_status: JobStatus
    ) -> bool:
        """Transition *job_id* from *current* to *next_status*.

        Uses an atomic Lua CAS to prevent race conditions where two workers
        both pass validation and overwrite each other's state.  When
        *next_status* is terminal, also removes *job_id* from ``jobs:active``.

        Raises:
            InvalidTransitionError: When the transition is not permitted.
        """
        from sever.core.enums import TERMINAL_JOB_STATUSES

        validate_job_transition(current, next_status)
        expected = current.value
        applied = await self._cas_hash_field_value(
            job_key(job_id), "status", expected, next_status.value
        )
        if not applied:
            logger.warning(
                "set_job_status CAS failed for job %s: expected %s, state diverged",
                job_id, current.value,
            )
            return False

        if next_status in TERMINAL_JOB_STATUSES:
            await self._redis.srem(active_jobs_key(), job_id)
            await self._redis.srem(pipeline_active_jobs_key(), job_id)
        if next_status in _FINAL_EXPIRE_JOB_STATUSES:
            await self.expire_job_keys(job_id)

        logger.debug(
            "job %s status %s → %s", job_id, current.value, next_status.value
        )
        return True

    async def set_stage_state(
        self,
        job_id: str,
        stage: str,
        current: StageState,
        next_state: StageState,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
        language: str | None = None,
    ) -> bool:
        """Transition *stage* for *job_id* from *current* to *next_state* at the owning scope.

        Uses an atomic Lua CAS to prevent race conditions where two workers
        both observe the same current state and both overwrite each other's write.

        The ``updated_at`` timestamp is written as an auxiliary field inside the
        same CAS Lua script so a crash between the CAS and the separate ``HSET``
        (the old two-step pattern) cannot leave ``updated_at`` stale.

        Returns:
            ``True`` if the transition was applied, ``False`` if the current
            state in Redis did not match *current*.
        """
        validate_stage_transition(current, next_state)
        key, field = self._stage_state_key_field(
            job_id, stage, chunk_index=chunk_index, segment_index=segment_index, language=language
        )
        expected = current.value
        now_iso = datetime.now(tz=timezone.utc).isoformat()
        from sever.core.revisions import LUA_REVISION_CAS, revision_context
        context = revision_context.get()
        if context and context[0] == job_id:
            return bool(await self._revision_eval(
                LUA_REVISION_CAS, (job_key(job_id), key), "revision:" + context[1],
                str(context[2]), field, expected, next_state.value, timestamp=now_iso,
            ))
        applied = await self._cas_hash_field_value(
            key, field, expected, next_state.value,
            aux_field="updated_at", aux_value=now_iso,
        )
        return applied

    async def set_job_fields(self, job_id: str, fields: dict[str, str]) -> None:
        if not fields:
            return
        from sever.core.enums import TERMINAL_JOB_STATUSES
        from sever.core.transitions import InvalidTransitionError, validate_job_transition

        # Extract status (if present) for transition-safe write via CAS.
        # Non-status fields are written as fast-path HSET below.
        status_raw = fields.get("status")
        if status_raw is not None:
            try:
                next_status = JobStatus(str(status_raw))
            except ValueError:
                # Reject before writing. A stage value (e.g. "done") leaking
                # into the job status field makes get_job_status() return None,
                # which strands the job as permanently non-terminal and feeds
                # the recovery requeue loop. Fail loudly instead of persisting.
                raise ValueError(
                    f"set_job_fields: refusing to write invalid job status "
                    f"{status_raw!r} for job {job_id}"
                )

            # Read raw status to decide if CAS applies.  Use HSET directly
            # (not get_job_status) to avoid auto-heal corrupting internal
            # watcher statuses like "queued".
            current: JobStatus | None = None
            raw_current: bytes | None = await self._redis.hget(job_key(job_id), "status")
            if raw_current is not None:
                current_val = raw_current.decode() if isinstance(raw_current, bytes) else str(raw_current)
                try:
                    current = JobStatus(current_val)
                except ValueError:
                    # Raw value is not a valid JobStatus (e.g. "queued" from
                    # watcher) — treat as None and overwrite directly.
                    current = None

            if current is not None:
                validate_job_transition(current, next_status)
                from sever.core.revisions import revision_context, LUA_REVISION_CAS, ObsoleteRevision
                context = revision_context.get()
                if context and context[0] == job_id:
                    applied = await self._revision_eval(LUA_REVISION_CAS, (job_key(job_id), job_key(job_id)),
                        "revision:" + context[1], context[2], "status", current.value, next_status.value)
                    if not applied:
                        raise ObsoleteRevision("job status write lost revision ownership")
                else:
                    applied = await self._cas_hash_field_value(
                        job_key(job_id), "status", current.value, next_status.value
                    )
                if not applied:
                    raise InvalidTransitionError(current.value, next_status.value)
            else:
                # No existing status or corrupt/unparseable — direct HSET.
                await self._revision_write(job_id, job_key(job_id), {"status": next_status.value})

            if next_status in TERMINAL_JOB_STATUSES:
                await self._redis.srem(active_jobs_key(), job_id)
            else:
                await self._redis.sadd(active_jobs_key(), job_id)
            if next_status in _FINAL_EXPIRE_JOB_STATUSES:
                await self.expire_job_keys(job_id)

        # Write remaining (non-status) fields as fast-path HSET.
        non_status = {k: v for k, v in fields.items() if k != "status"}
        if non_status:
            await self._revision_write(job_id, job_key(job_id), non_status)

    async def heal_corrupt_job_status(self, job_id: str, fields: dict[str, str]) -> JobStatus:
        """Repair an unparseable job ``status`` by inferring it from artifacts.

        A stage value (e.g. ``"done"``) leaking into the job status field makes
        :meth:`get_job_status` return ``None``, which strands the job as
        permanently non-terminal — recovery requeues it forever and startup
        resume keeps treating it as live. This collapses the corrupt value to a
        terminal :class:`JobStatus`:

        * finished pipeline that was queued for upload → ``ready_for_upload``
          (the upload_queue worker owns it from here)
        * anything we cannot safely resurrect → ``failed``

        Either result is terminal, so all readers stop resurrecting the job.
        *fields* is the already-decoded job hash. Returns the healed status.

        **Important**: this method bypasses ``set_job_fields`` to avoid infinite
        recursion — ``get_job_status`` → heal → ``set_job_fields`` → ``get_job_status``
        → corrupt → heal loop.
        """
        from sever.core.enums import TERMINAL_JOB_STATUSES

        # Determine target languages from job fields; fall back to ["vi"]
        languages = ["vi"]
        try:
            raw_langs = fields.get("target_languages", '["vi"]')
            parsed = json.loads(raw_langs) if isinstance(raw_langs, str) else raw_langs
            if isinstance(parsed, list) and parsed:
                languages = list(dict.fromkeys(parsed))
        except Exception:
            pass

        # Check every language's publish_state and final_video_path
        all_publish_done = True
        all_video_paths_exist = True
        for lang in languages:
            pub_field = f"publish_state:{lang}" if lang != "vi" else "publish_state"
            vid_field = f"final_video_path:{lang}" if lang != "vi" else "final_video_path"
            if fields.get(pub_field) != StageState.DONE.value:
                all_publish_done = False
            if not bool(fields.get(vid_field)):
                all_video_paths_exist = False

        pipeline_complete = (
            all_publish_done
            and fields.get("queued_for_upload") == "true"
            and all_video_paths_exist
        )
        healed = JobStatus.READY_FOR_UPLOAD if pipeline_complete else JobStatus.FAILED
        # Direct HSET to avoid recursion through set_job_fields → get_job_status
        await self._redis.hset(job_key(job_id), "status", healed.value)
        if healed in TERMINAL_JOB_STATUSES:
            await self._redis.srem(active_jobs_key(), job_id)
        else:
            await self._redis.sadd(active_jobs_key(), job_id)
        logger.warning(
            "heal_corrupt_job_status: %r → %s for job %s",
            fields.get("status"),
            healed.value,
            job_id,
        )
        return healed

    async def set_chunk_fields(self, job_id: str, chunk_index: int, fields: dict[str, str]) -> None:
        if not fields:
            return
        await self._revision_write(job_id, chunk_key(job_id, chunk_index), fields)

    async def set_job_stage_state(
        self, job_id: str, stage: str, current: StageState, next_state: StageState
    ) -> bool:
        """Transition job-scoped *stage* state.  Delegates to :meth:`set_stage_state`."""
        return await self.set_stage_state(job_id, stage, current, next_state)

    async def set_chunk_stage_state(
        self,
        job_id: str,
        chunk_index: int,
        stage: str,
        current: StageState,
        next_state: StageState,
    ) -> bool:
        """Transition chunk-scoped *stage* state.  Delegates to :meth:`set_stage_state`."""
        return await self.set_stage_state(
            job_id, stage, current, next_state, chunk_index=chunk_index
        )

    async def set_segment_stage_state(
        self,
        job_id: str,
        chunk_index: int,
        segment_index: int,
        stage: str,
        current: StageState,
        next_state: StageState,
    ) -> bool:
        """Transition segment-scoped *stage* state.  Delegates to :meth:`set_stage_state`."""
        return await self.set_stage_state(
            job_id, stage, current, next_state,
            chunk_index=chunk_index, segment_index=segment_index
        )

    async def set_segment_fields(
        self,
        job_id: str,
        chunk_index: int,
        segment_index: int,
        fields: dict[str, str],
    ) -> None:
        """Write *fields* into the segment hash for *(job_id, chunk_index, segment_index)*.

        Args:
            job_id: Unique job identifier.
            chunk_index: Zero-based chunk index.
            segment_index: Zero-based segment index.
            fields: Mapping of field names to string values to set.
        """
        if not fields:
            return
        key = segment_key(job_id, chunk_index, segment_index)
        await self._revision_write(job_id, key, fields)
        logger.debug(
            "segment %s/%s/%s fields updated: %s",
            job_id,
            chunk_index,
            segment_index,
            list(fields.keys()),
        )

    async def clear_job_fields(self, job_id: str, fields: Iterable[str]) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(job_key(job_id), *field_names)

    async def clear_chunk_fields(self, job_id: str, chunk_index: int, fields: Iterable[str]) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(chunk_key(job_id, chunk_index), *field_names)

    async def clear_segment_fields(
        self,
        job_id: str,
        chunk_index: int,
        segment_index: int,
        fields: Iterable[str],
    ) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(segment_key(job_id, chunk_index, segment_index), *field_names)

    async def clear_no_transcript_fields(
        self,
        job_id: str,
        chunk_index: int,
        no_transcript_index: int,
        fields: Iterable[str],
    ) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(no_transcript_key(job_id, chunk_index, no_transcript_index), *field_names)

    async def clear_gap_fields(
        self,
        job_id: str,
        chunk_index: int,
        gap_index: int,
        fields: Iterable[str],
    ) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(gap_key(job_id, chunk_index, gap_index), *field_names)

    async def reset_stage_state_for_recovery(
        self,
        job_id: str,
        stage: str,
        next_state: StageState = StageState.PENDING,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> None:
        """Reset a stage to *next_state* during recovery.

        Skips reset if a live inflight key exists for this stage+item — the
        worker is actively processing the item and recovery should not
        interfere.
        """
        stage_lang = None
        if ":" in stage:
            stage_parts = stage.split(":", 1)
            stage = stage_parts[0]
            stage_lang = stage_parts[1]

        if stage_lang:
            langs = [stage_lang]
        else:
            langs = ["vi"]
            if stage in {"translate", "tts", "overlay_chunk", "final_concat", "publish"}:
                try:
                    job_data = await self.get_job_fields(job_id)
                    raw_langs = job_data.get("target_languages")
                    if raw_langs:
                        parsed = json.loads(raw_langs)
                        if isinstance(parsed, list) and parsed:
                            langs = list(dict.fromkeys(parsed))
                except Exception:
                    pass

        for lang in langs:
            scoped_stage = f"{stage}:{lang}"
            current = await self.get_stage_state(job_id, scoped_stage,
                chunk_index=chunk_index, segment_index=segment_index)
            await self.schedule_stage_recovery(job_id, scoped_stage, current,
                next_state=next_state, chunk_index=chunk_index, segment_index=segment_index)

    async def append_audit_record(self, record: AuditTrailRecord) -> int:
        """Append *record* to the owning job audit list and return new length."""
        key = audit_key(record.job_id)
        pipe = self._redis.pipeline()
        pipe.rpush(key, record.to_json())
        pipe.ltrim(key, -1000, -1)
        res = await pipe.execute()
        length = res[0]
        logger.debug(
            "audit appended: job=%s stage=%s decision=%s actor=%s",
            record.job_id,
            record.stage,
            record.decision,
            record.actor,
        )
        return int(length)

    async def create_job_record(self, job_id: str, fields: dict[str, str], *, if_absent: bool = False) -> bool | None:
        """Create or replace the durable job hash for *job_id*.

        Atomically writes the job hash, adds to ``jobs:all`` and ``jobs:active``,
        and populates the series ZSET index when series_key + episode_number present.

        All operations are wrapped in a registered Lua script to prevent partial
        creation during crashes — a worker that reads a partial record between
        the HSET and the SADD would see a job that looks complete but is not
        tracked.
        When ``if_absent`` is true, the write only creates a missing record and
        returns whether it won the atomic creation. This is useful for
        idempotent callers recovering from concurrent creation attempts.
        """
        if not fields:
            raise ValueError("Job record fields must not be empty")
        series_key_val = (fields.get("series_key") or "").strip()
        ep_raw = fields.get("episode_number")
        has_series = bool(series_key_val) and ep_raw is not None
        ep = 0
        if has_series:
            try:
                ep = int(ep_raw)
            except (ValueError, TypeError):
                ep = 0
        keys = [job_key(job_id), all_jobs_key(), active_jobs_key()]
        if has_series:
            keys.append(series_episodes_key(series_key_val))
        else:
            keys.append("")  # unused placeholder for KEYS[4]
        args = [json.dumps(fields, sort_keys=True), job_id, str(ep), "true" if if_absent else "false"]
        try:
            created = bool(await self._create_job(keys=keys, args=args))
        except Exception:
            logger.exception("create_job_record Lua failed for job %s", job_id)
            raise
        if created:
            logger.debug("job record created (atomic): job=%s fields=%s", job_id, list(fields.keys()))
        return created if if_absent else None

    async def increment_retry_count(
        self,
        job_id: str,
        chunk_index: int | None = None,
        segment_index: int | None = None,
        gap_index: int | None = None,
    ) -> int:
        """Atomically increment ``retry_count`` on the owning hash and return new value."""
        if gap_index is not None and chunk_index is not None:
            key = gap_key(job_id, chunk_index, gap_index)
        elif segment_index is not None and chunk_index is not None:
            key = segment_key(job_id, chunk_index, segment_index)
        elif chunk_index is not None:
            key = chunk_key(job_id, chunk_index)
        else:
            key = job_key(job_id)
        return await self._redis.hincrby(key, "retry_count", 1)

    async def enqueue_stage_item(
        self, stage: str, payload: dict[str, Any], *, front: bool = False, destination: str | None = None
    ) -> int:
        """Enqueue atomically; return -1 for a held final without changing state.

        ``front`` preserves final retry/nack ordering through the same hold gate.
        """
        base_stage = stage.split(":", 1)[0]
        if base_stage not in QUEUE_ITEM_SCHEMAS and stage not in QUEUE_ITEM_SCHEMAS:
            raise ValueError(f"Unsupported queue stage: {stage}")
        payload = normalize_audio_job_item(payload) if base_stage == "audio_chunk" else validate_queue_item(stage, payload)
        if front and base_stage != "final_concat":
            raise ValueError("Front enqueue is supported only for final_concat")
        from sever.core.revisions import revision_context, LUA_REVISION_ENQUEUE, ObsoleteRevision
        context = revision_context.get()
        job_fields = await self.get_job_fields(payload["job_id"])
        # Jobs created before revisions keep their existing byte-identical queue
        # format until their first edit. Once edited, every admission is stamped
        # inside Redis, together with the originating task's ownership check.
        if context or "revision:" + base_stage in job_fields or destination is not None:
            owner_stage = context[1] if context and context[0] == payload["job_id"] else base_stage
            owner_revision = context[2] if context and context[0] == payload["job_id"] else ""
            result = await self._revision_eval(
                LUA_REVISION_ENQUEUE, (destination or queue_key(base_stage), job_key(payload["job_id"])),
                json.dumps(payload, sort_keys=True), "revision:" + owner_stage,
                owner_revision, "revision:" + base_stage, base_stage,
                "LPUSH" if front else "RPUSH",
            )
            if int(result) == -2:
                raise ObsoleteRevision("obsolete task cannot enqueue descendants")
            return int(result)
        serialized = json.dumps(payload, sort_keys=True)
        args = [serialized]
        # tts: dedup across item_id formats encoding the same (job,chunk,segment)
        # but differing in the "job:" prefix and language suffix — translate
        # emits "{job}:chunk:{c}:segment:{s}:vi" (no prefix, +lang), recovery
        # emits "job:{job}:chunk:{c}:segment:{s}" (+prefix, -lang). Without this
        # the two callers enqueue two copies of one segment and the queue inflates
        # (LUA only removes byte-identical JSON).
        if base_stage == "tts":
            variant = self._tts_item_variant(payload)
            if variant is not None:
                args.append(json.dumps(variant, sort_keys=True))
        key = queue_key(base_stage)
        keys = [key]
        if base_stage == "final_concat":
            keys.append(job_key(payload["job_id"]))
            args.insert(1, "LPUSH" if front else "RPUSH")
        queue_length = await self._enqueue_dedup(keys=keys, args=args)
        logger.debug(
            "queue enqueue result: stage=%s item_id=%s held=%s",
            stage,
            payload.get("item_id", "<unknown>"),
            int(queue_length) == -1,
        )
        return int(queue_length)

    @staticmethod
    def _tts_item_variant(payload: dict[str, Any]) -> dict[str, Any] | None:
        """Return a payload encoding the same tts segment with the alternate
        item_id form (``job:`` prefix toggled), or ``None`` when the item_id
        cannot be normalised.

        The same (job,chunk,segment) reaches the queue in two shapes:
          translate   -> "{job}:chunk:{c}:segment:{s}:{lang}"   (no prefix, +lang)
          recovery    -> "job:{job}:chunk:{c}:segment:{s}:{lang}" (+prefix, +lang)
        Dedup must collapse both to one item so the queue never holds two
        copies of one segment. We toggle the "job:" prefix; the language suffix
        is kept so distinct-language items for one segment stay separate.
        """
        item_id = payload.get("item_id", "")
        if not isinstance(item_id, str) or ":chunk:" not in item_id or ":segment:" not in item_id:
            return None
        if item_id.startswith("job:"):
            alternate = item_id[len("job:"):]
        else:
            alternate = "job:" + item_id
        return {**payload, "item_id": alternate}

    async def create_inflight(
        self,
        stage: str,
        item_id: str,
        worker_id: str,
        ttl: int,
        extra: dict[str, str],
    ) -> bool:
        """Atomically create an inflight claim for *(stage, item_id)* using SET NX.

        The payload is serialised as JSON and stored with the given *ttl* (seconds).
        Returns ``False`` immediately if a claim already exists (another worker
        holds the lock).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
            worker_id: ID of the worker creating the claim.
            ttl: Time-to-live in seconds for the inflight key.
            extra: Additional fields to include in the payload (e.g. ``job_id``,
                ``chunk_index``, ``segment_index``, ``claimed_at``, ``heartbeat_at``).

        Returns:
            ``True`` when the claim was created, ``False`` when it already existed.
        """
        key = inflight_key(stage, item_id)
        payload: dict[str, str] = {"worker_id": worker_id, "stage": stage, **extra}
        serialised = json.dumps(payload)
        job_id = extra.get("job_id")
        if job_id and extra.get("lease_token"):
            from sever.core.lua_scripts import LUA_CLAIM_UNPARKED_INFLIGHT

            result = await self._redis.eval(
                LUA_CLAIM_UNPARKED_INFLIGHT, 3, key, job_key(job_id), pipeline_active_jobs_key(), serialised, ttl,
                "0" if stage in {"job_init", "publish"} else "1", stage, extra.get("revision", "0"), job_id,
                extra.get("audio_replay_admission", ""),
            )
        else:
            result = await self._redis.set(key, serialised, nx=True, ex=ttl)
        if result:
            logger.debug("inflight created: %s/%s worker=%s ttl=%ds", stage, item_id, worker_id, ttl)
        else:
            logger.debug("inflight already exists: %s/%s — claim rejected", stage, item_id)
        return bool(result)

    async def renew_inflight(self, stage: str, item_id: str, ttl: int) -> bool:
        """Extend the TTL of an existing inflight key.

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
            ttl: New time-to-live in seconds.

        Returns:
            ``True`` when the key existed and its TTL was updated, ``False``
            when the key had already expired.
        """
        key = inflight_key(stage, item_id)
        from sever.core.revisions import lease_context, LUA_LEASE_UPDATE
        lease = lease_context.get()
        result = (
            await self._redis.eval(LUA_LEASE_UPDATE, 1, key, lease[1], str(ttl))
            if lease and lease[0] == key else await self._redis.expire(key, ttl)
        )
        if not result:
            # Caller (Inflight.renew) decides log level; keeping this DEBUG
            # avoids double-warning during defer flows where release-then-renew
            # is the intended sequence.
            logger.debug("renew_inflight: key not found for %s/%s", stage, item_id)
        return bool(result)

    async def delete_inflight(self, stage: str, item_id: str) -> None:
        """Delete the inflight claim for *(stage, item_id)*.

        A no-op when the key does not exist (already expired or never created).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
        """
        key = inflight_key(stage, item_id)
        from sever.core.revisions import lease_context, LUA_LEASE_UPDATE
        lease = lease_context.get()
        deleted = (
            await self._redis.eval(LUA_LEASE_UPDATE, 1, key, lease[1], "")
            if lease and lease[0] == key else await self._redis.delete(key)
        )
        if deleted:
            logger.debug("inflight deleted: %s/%s", stage, item_id)
        else:
            logger.debug("inflight delete: key not found for %s/%s (already gone)", stage, item_id)

    async def delete_job_cascade(self, job_id: str) -> int:
        """Delete job and all related keys (chunks, segments, audit).

        Also removes *job_id* from ``jobs:all`` and ``jobs:active`` sets and
        ZREMs the episode index for the job's series.

        Keys are DELeted *before* removing set/ZSET indices so a crash
        between the two steps cannot orphan keys while the indices still
        reference job_id.

        Args:
            job_id: Unique job identifier.

        Returns:
            Number of keys deleted.
        """
        keys_to_delete = [
            job_key(job_id),
            audit_key(job_id),
        ]

        # Read series_key and output_dir before any deletes (job key will be gone after DEL)
        series_key_val = ""
        output_dir = ""
        try:
            raw = await self._redis.hget(job_key(job_id), "series_key")
            series_key_val = (raw.decode() if isinstance(raw, bytes) else raw) if raw is not None else ""
            raw2 = await self._redis.hget(job_key(job_id), "output_dir")
            output_dir = (raw2.decode() if isinstance(raw2, bytes) else raw2) if raw2 is not None else ""
        except Exception:
            logger.warning("delete_job_cascade: failed to read series_key for %s", job_id, exc_info=True)

        # Scan for all related keys (chunks, segments, etc.)
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(
                cursor=cursor, match=f"job:{job_id}:*", count=100
            )
            for k in keys:
                key_str = k.decode() if isinstance(k, bytes) else str(k)
                keys_to_delete.append(key_str)
            if cursor == 0:
                break

        # DELETE keys first (atomic DEL of the collected key list)
        deleted = 0
        if keys_to_delete:
            deleted = await self._redis.delete(*keys_to_delete)
            logger.info("Deleted job %s cascade: %d keys removed", job_id, deleted)

        # Then remove from authority sets — if we crash after DEL but before
        # SREM, the only cost is a stale entry in the set (no orphan keys).
        await self._redis.srem(all_jobs_key(), job_id)
        await self._redis.srem(active_jobs_key(), job_id)

        # ZREM series episode index last
        if series_key_val.strip():
            from sever.core.keys import series_episodes_key

            try:
                await self._redis.zrem(series_episodes_key(series_key_val.strip()), job_id)
            except Exception:
                logger.warning(
                    "delete_job_cascade: failed to ZREM series episode for %s", job_id, exc_info=True
                )

        # Remove any stale queue items for this job from pipeline queues
        try:
            for s in ("job_init", "metadata", "download", "watermark", "audio_chunk",
                      "stt", "translate", "tts", "overlay_chunk", "final_concat", "publish"):
                items = await self._redis.lrange(f"queue:{s}", 0, -1)
                for item in items:
                    decoded = item.decode() if isinstance(item, bytes) else item
                    try:
                        payload = json.loads(decoded)
                        if isinstance(payload, dict) and payload.get("job_id") == job_id:
                            await self._redis.lrem(f"queue:{s}", 0, item)
                    except (json.JSONDecodeError, TypeError):
                        if job_id in decoded:
                            await self._redis.lrem(f"queue:{s}", 0, item)
        except Exception:
            logger.debug("delete_job_cascade: failed to clean queue items for %s", job_id, exc_info=True)

        # Remove upload queue artifacts on disk
        if output_dir:
            from pathlib import Path
            from sever.config.static import remove_job_output_dir
            try:
                out_path = Path(output_dir)
                if out_path.is_symlink() or out_path.exists():
                    remove_job_output_dir(out_path)
                    logger.info("delete_job_cascade: removed output dir %s for %s", out_path, job_id)
            except Exception:
                logger.warning("delete_job_cascade: failed to remove output dir %s for %s", output_dir, job_id, exc_info=True)
        # Also check upload queue dirs
        try:
            uq_root = Path(__file__).resolve().parent.parent.parent / "data" / "upload_queue"
            if uq_root.exists():
                for channel_dir in uq_root.iterdir():
                    for state_dir in ("pending", "done", "uploading", "failed"):
                        job_dir = channel_dir / state_dir / f"{job_id}_final"
                        if job_dir.exists():
                            shutil.rmtree(job_dir)
                            logger.info("delete_job_cascade: removed upload queue dir %s", job_dir)
        except Exception:
            logger.debug("delete_job_cascade: failed to clean upload queue for %s", job_id, exc_info=True)

        return deleted

    # ------------------------------------------------------------------
    # Batch helpers
    # ------------------------------------------------------------------

    async def get_all_job_ids(self) -> set[str]:
        """Return all known job IDs from the ``jobs:all`` set."""
        raw = await self._redis.smembers(all_jobs_key())
        return {
            member.decode() if isinstance(member, bytes) else str(member)
            for member in raw
        }

    async def get_many_segment_fields(
        self, job_id: str, chunk_index: int, segment_indices: list[int]
    ) -> list[dict[str, str]]:
        """Batch-fetch segment hashes for *segment_indices* using a Redis pipeline.

        Args:
            job_id: Unique job identifier.
            chunk_index: Zero-based chunk index.
            segment_indices: List of zero-based segment indices to fetch.

        Returns:
            List of decoded dicts in the same order as *segment_indices*.
        """
        if not segment_indices:
            return []
        pipe = self._redis.pipeline()
        for seg_idx in segment_indices:
            pipe.hgetall(segment_key(job_id, chunk_index, seg_idx))
        raw_results = await pipe.execute()
        return [
            {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw.items()
            }
            for raw in raw_results
        ]

    async def count_job_chunks(self, job_id: str) -> int:
        """Count chunk-level keys for *job_id* using SCAN (correct pattern).

        Returns the number of distinct chunk hashes, e.g.
        ``job:{id}:chunk:0``, ``job:{id}:chunk:1``, etc.
        """
        count = 0
        cursor = 0
        pattern = f"job:{job_id}:chunk:*"
        while True:
            cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
            count += len(keys)
            if cursor == 0:
                break
        return count

    async def count_job_segments(self, job_id: str) -> int:
        """Count segment-level keys for *job_id* using SCAN (correct pattern).

        Returns the number of distinct segment hashes, e.g.
        ``job:{id}:chunk:0:segment:0``, etc.
        """
        count = 0
        cursor = 0
        pattern = f"job:{job_id}:chunk:*:segment:*"
        while True:
            cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
            count += len(keys)
            if cursor == 0:
                break
        return count

    # ------------------------------------------------------------------
    # Distributed lock helpers (key namespace: ``lock:{name}:{id}``)
    # ------------------------------------------------------------------

    async def acquire_lock(self, name: str, lock_id: str, worker_id: str, ttl: int) -> bool:
        """Acquire a distributed lock with ``SET NX``.

        Args:
            name: Lock category name (e.g. ``"merge"``).
            lock_id: Unique identifier within the category (e.g. job id).
            worker_id: Identifier of the lock holder.
            ttl: TTL in seconds.

        Returns:
            ``True`` when the lock was acquired, ``False`` if already held.
        """
        lock_key = f"lock:{name}:{lock_id}"
        return bool(await self._redis.set(lock_key, worker_id, nx=True, ex=ttl))

    async def renew_lock(self, name: str, lock_id: str, worker_id: str, ttl: int) -> bool:
        """Extend TTL of a lock if we still own it.

        Args:
            name: Lock category name.
            lock_id: Unique identifier.
            worker_id: Current holder expected.
            ttl: New TTL in seconds.

        Returns:
            ``True`` if renewed, ``False`` if lock was lost or stolen.
        """
        lock_key = f"lock:{name}:{lock_id}"
        script = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("expire", KEYS[1], ARGV[2])
        else
            return 0
        end
        """
        result = await self._redis.eval(script, 1, lock_key, worker_id, ttl)
        return bool(result)

    async def release_lock(self, name: str, lock_id: str, worker_id: str | None = None) -> None:
        """Release a distributed lock atomically if worker_id matches or is omitted.

        Args:
            name: Lock category name.
            lock_id: Unique identifier.
            worker_id: Current holder expected (optional).
        """
        lock_key = f"lock:{name}:{lock_id}"
        if worker_id is not None:
            script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            else
                return 0
            end
            """
            await self._redis.eval(script, 1, lock_key, worker_id)
        else:
            await self._redis.delete(lock_key)

    # ------------------------------------------------------------------
    # Atomic stage-state transition (CAS — Compare And Swap)
    #
    # set_job_stage_state, set_chunk_stage_state, set_segment_stage_state,
    # and set_job_stage_state_cas all delegate to set_stage_state now.
    # Keep signatures for backward compat. cas_stage_state_for_item stays
    # because stage_worker_base uses item-dict routing.
    # ------------------------------------------------------------------

    async def set_job_stage_state_cas(
        self,
        job_id: str,
        stage: str,
        expected: StageState,
        next_state: StageState,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> bool:
        """Atomically transition *stage* state only if it currently equals *expected*.

        .. deprecated::
            Use :meth:`set_stage_state` directly — same signature, same semantics.
            This wrapper exists only for backward compatibility with callers
            in ``recovery_executor`` and ``publish_worker``.
        """
        return await self.set_stage_state(
            job_id, stage, expected, next_state,
            chunk_index=chunk_index, segment_index=segment_index,
        )

    async def cas_stage_state_for_item(
        self,
        item: dict[str, Any],
        stage: str,
        expected: StageState,
        next_state: StageState,
    ) -> bool:
        """Atomic CAS for a stage's state at the scope implied by *item*.

        Routes the write to the correct hash key for the item's scope:

        * ``no_transcript_index`` set → ``no_transcript`` hash
        * ``gap_index`` set → ``gap`` hash
        * ``segment_index`` set → ``segment`` hash
        * ``chunk_index`` set → ``chunk`` hash
        * otherwise → ``job`` hash

        This mirrors the scope routing used elsewhere in
        :class:`~sever.core.stage_worker_base.StageWorkerBase` so callers can
        request an atomic transition without re-deriving the key.
        """
        validate_stage_transition(expected, next_state)
        job_id = item["job_id"]
        field = _stage_field(stage)
        language = item.get("language")
        if language and language != "vi":
            field = f"{field}:{language}"
        key = self._item_state_key(item, stage, field)
        from sever.core.revisions import lease_context, revision_context, LUA_FINAL_COMPLETE, LUA_REVISION_CAS
        context = revision_context.get()
        revision = item.get("revision")
        if context and context[:2] == (job_id, stage):
            revision = context[2]
        lease = lease_context.get()
        if stage == "final_concat" and next_state == StageState.DONE and expected == StageState.RUNNING and lease and revision is not None:
            fields = await self.get_job_fields(job_id)
            final_fields = [lang_field("final_concat_state", lang) for lang in normalize_target_languages(fields)]
            return bool(await self._redis.eval(
                LUA_FINAL_COMPLETE, 3, job_key(job_id), pipeline_active_jobs_key(), lease[0],
                lease[1], str(revision), field, fields.get("target_languages", ""), json.dumps(final_fields), job_id,
            ))
        if revision is not None:
            return bool(await self._revision_eval(LUA_REVISION_CAS, (job_key(job_id), key),
                        "revision:" + stage, str(revision), field, expected.value, next_state.value))
        return await self._cas_hash_field_value(
            key, field, expected.value, next_state.value
        )

    def _item_state_key(self, item: dict[str, Any], stage: str, field: str) -> str:
        """Resolve the Redis hash key for a stage-state field given an item."""
        job_id = item["job_id"]
        chunk_index_raw = item.get("chunk_index")
        if item.get("no_transcript_index") is not None and chunk_index_raw is not None:
            return no_transcript_key(job_id, int(chunk_index_raw), int(item["no_transcript_index"]))
        if item.get("gap_index") is not None and chunk_index_raw is not None:
            return gap_key(job_id, int(chunk_index_raw), int(item["gap_index"]))
        if item.get("segment_index") is not None and chunk_index_raw is not None:
            return segment_key(job_id, int(chunk_index_raw), int(item["segment_index"]))
        if chunk_index_raw is not None:
            return chunk_key(job_id, int(chunk_index_raw))
        return job_key(job_id)

    async def set_job_status_cas(
        self,
        job_id: str,
        expected: JobStatus,
        next_status: JobStatus,
    ) -> bool:
        """Atomically transition ``job.status`` only if it currently equals *expected*.

        Mirrors :meth:`set_job_stage_state_cas` but operates on the top-level
        ``status`` field and additionally maintains the ``jobs:active`` set
        when the new status is terminal.

        Returns:
            ``True`` when the swap succeeded, ``False`` when the actual current
            value did not match *expected*.
        """
        from sever.core.enums import TERMINAL_JOB_STATUSES

        validate_job_transition(expected, next_status)
        applied = await self._cas_hash_field_value(
            job_key(job_id), "status", expected.value, next_status.value
        )
        if applied and next_status in TERMINAL_JOB_STATUSES:
            await self._redis.srem(active_jobs_key(), job_id)
            await self._redis.srem(pipeline_active_jobs_key(), job_id)
        return applied

    async def _cas_hash_field_value(
        self,
        key: str,
        field: str,
        expected_value: str,
        next_value: str,
        aux_field: str = "",
        aux_value: str = "",
    ) -> bool:
        """Run the CAS Lua script and coerce the redis-py return into a bool.

        When *aux_field* is non-empty, the Lua script atomically writes
        *aux_value* to ``HSET KEYS[1] aux_field aux_value`` as part of the
        same atomic step as the CAS swap — preventing a crash between the
        CAS and a follow-up ``HSET`` from leaving the auxiliary field stale.
        """
        result = await self._cas_hash_field(
            keys=[key],
            args=[field, expected_value, next_value, aux_field, aux_value],
        )
        # redis-py returns ``int`` for production Redis, our fake returns
        # ``int`` as well, but other call paths sometimes hand back ``bytes``.
        if isinstance(result, (bytes, bytearray)):
            try:
                return int(result.decode()) == 1
            except (UnicodeDecodeError, ValueError):
                return False
        return int(result) == 1

    def _stage_state_key_field(
        self,
        job_id: str,
        stage: str,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
        language: str | None = None,
    ) -> tuple[str, str]:
        """Resolve the (redis_key, hash_field) pair for a stage's state field."""
        if ":" in stage:
            stage_parts = stage.split(":", 1)
            stage = stage_parts[0]
            if not language:
                language = stage_parts[1]

        field = _stage_field(stage)
        if language and language != "vi":
            field = f"{field}:{language}"
        
        # We check the base stage field name (without suffix) to determine scope
        base_field = _stage_field(stage)
        if base_field in JOB_STAGE_FIELDS:
            return job_key(job_id), field
        if base_field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index required for chunk-scoped stage {stage}")
            return chunk_key(job_id, chunk_index), field
        if base_field in SEGMENT_STAGE_FIELDS:
            if chunk_index is None or segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index required for segment-scoped stage {stage}"
                )
            return segment_key(job_id, chunk_index, segment_index), field
        raise ValueError(f"Unknown stage: {stage}")

    async def _get_stage_state_raw(
        self,
        job_id: str,
        stage: str,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> str | None:
        """Read a stage-state field from Redis and return the raw string value."""
        key, field = self._stage_state_key_field(
            job_id, stage, chunk_index=chunk_index, segment_index=segment_index
        )
        raw: bytes | None = await self._redis.hget(key, field)
        return raw.decode() if isinstance(raw, bytes) else (str(raw) if raw is not None else None)


    # ------------------------------------------------------------------
    # Series-title cache (key namespace: ``series_title:{key}``)
    # ------------------------------------------------------------------

    async def get_series_title(self, series_key: str) -> str | None:
        """Read the cached translated title for a series.

        Args:
            series_key: The series/playlist identifier.

        Returns:
            The cached translated title, or ``None``.
        """
        raw: dict = await self._redis.hgetall(f"series_title:{series_key}")
        cached = {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }
        return cached.get("translated_title")

    async def set_series_title(self, series_key: str, title: str) -> None:
        """Cache a translated title for a series.

        Args:
            series_key: The series/playlist identifier.
            title: The translated title to cache.
        """
        await self._redis.hset(f"series_title:{series_key}", mapping={"translated_title": title})

    async def sync_playlist_source_title(self, series_key: str, title: str) -> bool:
        """Update ``title`` on the watched playlist-source hash for a series.

        No-op (returns ``False``) when the source hash does not exist.

        Args:
            series_key: The series/playlist identifier.
            title: The cleaned/translated title to write.
        """
        from sever.core.keys import playlist_source_key

        key = playlist_source_key(series_key)
        if not await self._redis.exists(key):
            return False
        await self._redis.hset(key, "title", title)
        return True
