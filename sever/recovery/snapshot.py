"""Unified recovery state snapshots.

The recovery worker must make decisions from one normalized view instead of
reading job hashes, queues, inflight keys, readiness, and artifact paths in
several places.  This module is read-only: it observes state and converts it
to classifier input, but it never mutates business state.
"""

from __future__ import annotations

import json
import re
import time

from sever.core.keys import read_stage_retry_at
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import redis.asyncio as aioredis

from sever.core.contracts import (
    normalize_target_languages,
    queue_item_identity,
    recovery_item_aliases,
    recovery_item_identity,
    stage_item_aliases,
)
from sever.core.blackboard import BlackboardClient
from sever.core.enums import TERMINAL_JOB_STATUSES
from sever.core.keys import stage_queue_keys
from sever.core.stage_readiness import StageReadiness, check_stage_readiness
from sever.recovery.classifier import ClassifierInput
from sever.recovery.models import RecoveryCandidate


QueueIndex = dict[str, set[tuple[str, str]]]


def _queue_identity(stage: str, item_id: str, language: str = "") -> str:
    identity = item_id.removeprefix("job:")
    if stage == "translate":
        return recovery_item_identity(stage, identity)
    if stage in {"tts", "overlay_chunk", "final_concat", "publish"}:
        root, _, suffix = identity.rpartition(":")
        if root and not suffix.isdecimal():
            identity = root
            language = language or suffix
        return f"{identity}:{language or 'vi'}"
    return identity


async def read_queue_index(redis, physical: str, stage: str) -> set[tuple[str, str]]:
    entries = set()
    for raw in await redis.lrange(physical, 0, -1):
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            # Legacy bare IDs were accepted by the snapshot reader.
            payload = {"item_id": raw.decode(errors="replace") if isinstance(raw, bytes) else raw}
        if isinstance(payload, dict) and (identity := queue_item_identity(stage, payload)):
            entries.add((_queue_identity(stage, identity, str(payload.get("language") or "")),
                         str(payload.get("revision", "0"))))
    return entries


RecoveryScope = Literal["job", "chunk", "segment"]
_JOB_MISSING_SEGMENT_RE = re.compile(r"^chunk:(?P<chunk>\d+):segment:(?P<segment>\d+):")


@dataclass(frozen=True)
class ArtifactSignal:
    """Observed artifact or logical output for a recovery scope."""

    name: str
    field: str
    value: str
    present: bool
    kind: Literal["path", "value"] = "path"


@dataclass(frozen=True)
class RecoverySnapshot:
    """Normalized state for one recovery candidate."""

    job_id: str
    item_id: str
    stage: str
    scope: RecoveryScope
    job_status: str
    job_is_authoritative: bool
    job_is_active: bool
    job_fields: dict[str, str]
    chunk_fields: dict[str, str]
    segment_fields: dict[str, str]
    scope_fields: dict[str, str]
    stage_state: str | None
    queue_state: str
    queue_contains_item: bool
    inflight_valid: bool
    readiness: StageReadiness
    retry_count: int
    recovery_terminal: bool
    recovery_deferred: bool
    recovery_deferred_stage: str | None
    chunk_index: int | None = None
    segment_index: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    has_translated_text: bool = False
    attempt: int = 0
    job_escalation_count: int = 0
    blocked_by_terminal_dependency: bool = False
    terminal_dependency: str | None = None
    waiting_for_dependency: bool = False
    waiting_for_reason: str | None = None
    waiting_for_job_id: str | None = None
    dependency_target_status: str | None = None
    artifacts: tuple[ArtifactSignal, ...] = ()
    warnings: tuple[str, ...] = field(default_factory=tuple)
    translation_retry_waiting: bool = False
    stage_retry_waiting: bool = False

    @property
    def is_terminal_job(self) -> bool:
        return self.job_status in TERMINAL_JOB_STATUSES

    def to_classifier_input(self) -> ClassifierInput:
        """Convert this read-only view into the pure classifier contract."""
        return ClassifierInput(
            job_id=self.job_id,
            item_id=self.item_id,
            stage=self.stage,
            scope=self.scope,
            job_status=self.job_status,
            stage_state=self.stage_state,
            queue_state='none' if self.error_code == 'QueueGap' and not self.queue_contains_item else self.queue_state,
            queue_contains_item=self.queue_contains_item,
            inflight_valid=self.inflight_valid,
            readiness_ready=self.readiness.ready,
            readiness_missing=self.readiness.missing,
            readiness_reason=self.readiness.reason,
            retry_count=self.retry_count,
            recovery_terminal=self.recovery_terminal,
            recovery_deferred=self.recovery_deferred,
            recovery_deferred_stage=self.recovery_deferred_stage,
            chunk_index=self.chunk_index,
            segment_index=self.segment_index,
            error_code=self.error_code,
            error_message=self.error_message,
            translation_retry_waiting=self.translation_retry_waiting,
            translation_revision=self.job_fields.get("revision:translate", "") if self.stage == "translate" else None,
            stage_retry_waiting=self.stage_retry_waiting,
            has_translated_text=self.has_translated_text,
            job_escalation_count=self.job_escalation_count,
            attempt=self.attempt,
            blocked_by_terminal_dependency=self.blocked_by_terminal_dependency,
            terminal_dependency=self.terminal_dependency,
            waiting_for_dependency=self.waiting_for_dependency,
            waiting_for_reason=self.waiting_for_reason,
            waiting_for_job_id=self.waiting_for_job_id,
            dependency_target_status=self.dependency_target_status,
        )


class RecoverySnapshotBuilder:
    """Build read-only recovery snapshots from Redis-backed runtime state."""

    def __init__(
        self,
        redis: aioredis.Redis,
        blackboard: BlackboardClient,
        queue_cache: QueueIndex | dict[str, set[str]] | None = None,
    ) -> None:
        self._redis = redis
        self._blackboard = blackboard
        self._queue_cache = queue_cache

    async def build_for_candidate(self, candidate: RecoveryCandidate) -> RecoverySnapshot:
        """Build a normalized snapshot for a recovery candidate."""
        stage = candidate.stage
        if stage in {"tts", "overlay_chunk", "final_concat", "publish"} and candidate.language != "vi":
            stage = f"{stage}:{candidate.language}"
        scope = _scope_for_candidate(candidate)
        job_fields = await self._blackboard.get_job_fields(candidate.job_id)
        chunk_fields: dict[str, str] = {}
        segment_fields: dict[str, str] = {}
        if candidate.chunk_index is not None:
            chunk_fields = await self._blackboard.get_chunk_fields(candidate.job_id, candidate.chunk_index)
        if candidate.chunk_index is not None and candidate.segment_index is not None:
            segment_fields = await self._blackboard.get_segment_fields(
                candidate.job_id,
                candidate.chunk_index,
                candidate.segment_index,
            )
        scope_fields = _scope_fields(scope, job_fields, chunk_fields, segment_fields)
        job_status = job_fields.get("status", "")

        stage_state_raw = await self._blackboard.get_stage_state(
            candidate.job_id,
            stage,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )
        stage_state = stage_state_raw.value if stage_state_raw else None

        revision = job_fields.get("revision:" + stage.partition(":")[0], "0")
        queue_contains = await self.queue_contains_item(stage, candidate.item_id, revision)
        inflight_valid = await self._blackboard.is_inflight_valid(stage, candidate.item_id)
        if stage.partition(":")[0] == "translate" and not inflight_valid:
            for language in normalize_target_languages(job_fields):
                if await self._blackboard.is_inflight_valid(f"translate:{language}", candidate.item_id):
                    inflight_valid = True
                    break
        readiness = await check_stage_readiness(
            self._blackboard,
            candidate.job_id,
            stage,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )

        retry_count = _parse_int(
            scope_fields.get("retry_count")
            or scope_fields.get("retry_count_current_stage")
            or str(candidate.retry_count)
        )
        recovery_deferred = scope_fields.get("recovery_deferred") == "true"
        attempt_aliases = recovery_item_aliases(
            stage, candidate.item_id, languages=normalize_target_languages(job_fields)
        )
        # Canonical and legacy counters can overlap during migration. Preserve
        # the largest observed count without charging duplicate alias histories.
        attempts = [
            _parse_int(await self._redis.get(f"retry:attempt:{alias}"))
            for alias in attempt_aliases
        ]
        escalation_attempt = max(attempts, default=0)
        job_is_active = await self._blackboard.job_is_active(candidate.job_id)
        job_is_authoritative = await self._blackboard.job_is_authoritative(candidate.job_id)
        terminal_dependency = await self._terminal_dependency(candidate.job_id, stage, readiness)

        # Series-order / dependency wait observation. Publish writes these
        # fields when an earlier episode is not yet ready for upload; recovery
        # promotes the job back into the queue once the dependency resolves.
        waiting_for_dependency = job_fields.get("waiting_for_dependency") == "true"
        waiting_for_reason = job_fields.get("waiting_for_reason") if waiting_for_dependency else None
        waiting_for_job_id = job_fields.get("waiting_for_job_id") if waiting_for_dependency else None
        dependency_target_status: str | None = None
        if waiting_for_dependency and waiting_for_job_id:
            target_fields = await self._blackboard.get_job_fields(waiting_for_job_id)
            if target_fields:
                dependency_target_status = target_fields.get("status") or None

        return RecoverySnapshot(
            job_id=candidate.job_id,
            item_id=candidate.item_id,
            stage=stage,
            scope=scope,
            job_status=job_status,
            job_is_authoritative=job_is_authoritative,
            job_is_active=job_is_active,
            job_fields=job_fields,
            chunk_fields=chunk_fields,
            segment_fields=segment_fields,
            scope_fields=scope_fields,
            stage_state=stage_state,
            queue_state=scope_fields.get("queue_state", candidate.queue_state.value),
            queue_contains_item=queue_contains,
            inflight_valid=inflight_valid,
            readiness=readiness,
            retry_count=retry_count,
            recovery_terminal=scope_fields.get("recovery_terminal") == "true",
            recovery_deferred=recovery_deferred,
            recovery_deferred_stage=scope_fields.get("recovery_deferred_stage") if recovery_deferred else None,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
            error_code=candidate.error_code or scope_fields.get("error_code"),
            error_message=candidate.error_message or scope_fields.get("error_message"),
            translation_retry_waiting=(
                scope == "job" and stage.partition(":")[0] == "translate"
                and float(job_fields.get("translation_retry_at") or 0) > time.time()
            ),
            stage_retry_waiting=read_stage_retry_at(scope_fields, stage, candidate.language) > time.time(),
            has_translated_text=_segment_has_translated_text(
                stage, segment_fields
            ),
            attempt=escalation_attempt,
            job_escalation_count=_parse_int(job_fields.get("recovery_escalation_count")),
            blocked_by_terminal_dependency=terminal_dependency is not None,
            terminal_dependency=terminal_dependency,
            waiting_for_dependency=waiting_for_dependency,
            waiting_for_reason=waiting_for_reason,
            waiting_for_job_id=waiting_for_job_id,
            dependency_target_status=dependency_target_status,
            artifacts=self._inspect_artifacts(scope, job_fields, chunk_fields, segment_fields),
            warnings=self._warnings(
                job_status=job_status,
                job_is_active=job_is_active,
                job_is_authoritative=job_is_authoritative,
                queue_state=scope_fields.get("queue_state", candidate.queue_state.value),
                queue_contains=queue_contains,
            ),
        )

    async def queue_contains_item(self, stage: str, item_id: str, revision: str = "0") -> bool:
        """Match one logical language lane and revision in its physical queues."""
        base, _, language = stage.partition(":")
        cache = self._queue_cache if self._queue_cache is not None else {}
        if base in cache:  # Startup resume's legacy cache; not used by periodic recovery.
            return bool(stage_item_aliases(stage, item_id) & cache[base])
        if base in {"final_concat", "publish"}:
            if not language:
                language = item_id.removeprefix("job:").partition(":")[2] or "vi"
            item_id = f"{item_id.removesuffix(':' + language)}:{language}"
        identity = _queue_identity(base, item_id, language)
        for physical in stage_queue_keys(base):
            entries = cache.get(physical)
            if entries is None:
                entries = await read_queue_index(self._redis, physical, base)
                cache[physical] = entries
            if (identity, revision) in entries:
                return True
        return False

    def _inspect_artifacts(
        self,
        scope: RecoveryScope,
        job_fields: dict[str, str],
        chunk_fields: dict[str, str],
        segment_fields: dict[str, str],
    ) -> tuple[ArtifactSignal, ...]:
        signals: list[ArtifactSignal] = []
        for name, field_name, value in (
            ("output_dir", "output_dir", job_fields.get("output_dir", "")),
            ("source_video", "video_path", job_fields.get("video_path", "")),
            ("source_vocals", "vocals_path", job_fields.get("vocals_path", "")),
            ("final_video", "final_video_path", job_fields.get("final_video_path", "")),
        ):
            signals.append(_path_signal(name, field_name, value))

        if scope in {"chunk", "segment"}:
            for name, field_name, value in (
                ("chunk_audio", "audio_segment_path", chunk_fields.get("audio_segment_path", "")),
                ("chunk_audio_legacy", "audio_path", chunk_fields.get("audio_path", "")),
            ):
                signals.append(_path_signal(name, field_name, value))
            for name, field_name in (("segments", "segments"), ("translated_segments", "translated_segments")):
                value = chunk_fields.get(field_name, "")
                signals.append(ArtifactSignal(name, field_name, value, bool(value.strip()), kind="value"))

        if scope == "segment":
            for name, field_name, value in (
                ("tts_audio", "audio_path", segment_fields.get("audio_path", "")),
            ):
                signals.append(_path_signal(name, field_name, value))
            text = (segment_fields.get("translated") or segment_fields.get("text") or "").strip()
            signals.append(ArtifactSignal("translated_text", "translated/text", text, bool(text), kind="value"))

        return tuple(signals)

    async def _terminal_dependency(
        self,
        job_id: str,
        stage: str,
        readiness: StageReadiness,
    ) -> str | None:
        if readiness.ready or stage != "overlay_chunk":
            return None
        for missing in readiness.missing:
            match = _JOB_MISSING_SEGMENT_RE.match(missing)
            if match is None:
                continue
            chunk_index = int(match.group("chunk"))
            segment_index = int(match.group("segment"))
            segment = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
            if segment.get("recovery_terminal") == "true":
                return f"chunk:{chunk_index}:segment:{segment_index}"
        return None

    def _warnings(
        self,
        *,
        job_status: str,
        job_is_active: bool,
        job_is_authoritative: bool,
        queue_state: str,
        queue_contains: bool,
    ) -> tuple[str, ...]:
        warnings: list[str] = []
        if job_is_authoritative and not job_is_active and job_status not in TERMINAL_JOB_STATUSES:
            warnings.append("job is in jobs:all and non-terminal but missing from jobs:active")
        if queue_state == "queued" and not queue_contains:
            warnings.append("queue_state=queued but item is missing from real queue")
        return tuple(warnings)


def _scope_for_candidate(candidate: RecoveryCandidate) -> RecoveryScope:
    if candidate.segment_index is not None:
        return "segment"
    if candidate.chunk_index is not None:
        return "chunk"
    return "job"


def _scope_fields(
    scope: RecoveryScope,
    job_fields: dict[str, str],
    chunk_fields: dict[str, str],
    segment_fields: dict[str, str],
) -> dict[str, str]:
    if scope == "segment":
        return segment_fields
    if scope == "chunk":
        return chunk_fields
    return job_fields


def _path_signal(name: str, field: str, value: str) -> ArtifactSignal:
    return ArtifactSignal(name, field, value or "", bool(value) and Path(str(value)).exists())


def _parse_int(value: str | None) -> int:
    try:
        return int(value or "0")
    except ValueError:
        return 0


def _segment_has_translated_text(stage: str, segment_fields: dict[str, str]) -> bool:
    """Return whether a segment already carries translated text for *stage*."""
    if not segment_fields:
        return False
    lang = stage.split(":", 1)[1] if ":" in stage else None
    field = f"translated_{lang}" if lang and lang != "vi" else "translated"
    return bool((segment_fields.get(field) or segment_fields.get("text") or "").strip())
