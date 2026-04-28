"""PipelineEvent and AuditTrailRecord dataclasses for the sever pipeline.

PipelineEvent is serialized to/from Redis Stream entries (all values as strings).
AuditTrailRecord is serialized to/from JSON strings stored in a Redis List.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass
class PipelineEvent:
    """Represents a single pipeline stage transition event.

    Stored in the Redis Stream ``events:pipeline`` via ``XADD``.
    All fields are serialized to strings for Redis Stream compatibility.
    """

    job_id: str
    stage: str
    status: str  # started | done | failed | retry_scheduled | interrupted | alert
    actor: str
    ts: str  # ISO 8601 UTC
    chunk_index: Optional[int] = None
    segment_index: Optional[int] = None
    retry_count: int = 0
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    @classmethod
    def now_ts(cls) -> str:
        """Return the current UTC time as an ISO 8601 string."""
        return datetime.now(tz=timezone.utc).isoformat()

    def to_dict(self) -> dict[str, str]:
        """Serialize all fields to a flat string dict for Redis Stream storage.

        ``None`` values are serialized as empty strings ``""``.
        """
        return {
            "job_id": self.job_id,
            "stage": self.stage,
            "status": self.status,
            "actor": self.actor,
            "ts": self.ts,
            "chunk_index": "" if self.chunk_index is None else str(self.chunk_index),
            "segment_index": "" if self.segment_index is None else str(self.segment_index),
            "retry_count": str(self.retry_count),
            "error_code": self.error_code if self.error_code is not None else "",
            "error_message": self.error_message if self.error_message is not None else "",
        }

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> "PipelineEvent":
        """Deserialize a PipelineEvent from a Redis Stream entry dict."""
        chunk_raw = data.get("chunk_index", "")
        segment_raw = data.get("segment_index", "")
        retry_raw = data.get("retry_count", "0")
        error_code_raw = data.get("error_code", "")
        error_message_raw = data.get("error_message", "")

        return cls(
            job_id=data["job_id"],
            stage=data["stage"],
            status=data["status"],
            actor=data["actor"],
            ts=data["ts"],
            chunk_index=int(chunk_raw) if chunk_raw else None,
            segment_index=int(segment_raw) if segment_raw else None,
            retry_count=int(retry_raw) if retry_raw else 0,
            error_code=error_code_raw if error_code_raw else None,
            error_message=error_message_raw if error_message_raw else None,
        )


@dataclass
class AuditTrailRecord:
    """Represents a single audit trail entry for a retry or rollback decision.

    Stored as a JSON string in the Redis List ``job:{job_id}:audit`` via ``RPUSH``.
    """

    job_id: str
    stage: str
    attempt: int
    decision: str  # retry_same_stage | rollback | terminal_failure | requeue_failed
    reason: str
    actor: str  # workflow_recovery_worker | api_manual_retry | startup_resume | worker names
    ts: str  # ISO 8601 UTC
    chunk_index: Optional[int] = None
    segment_index: Optional[int] = None

    def to_json(self) -> str:
        """Serialize this record to a JSON string for Redis List storage."""
        return json.dumps(
            {
                "job_id": self.job_id,
                "stage": self.stage,
                "attempt": self.attempt,
                "decision": self.decision,
                "reason": self.reason,
                "actor": self.actor,
                "ts": self.ts,
                "chunk_index": self.chunk_index,
                "segment_index": self.segment_index,
            }
        )

    @classmethod
    def from_json(cls, data: str) -> "AuditTrailRecord":
        """Deserialize an AuditTrailRecord from a JSON string."""
        obj = json.loads(data)
        return cls(
            job_id=obj["job_id"],
            stage=obj["stage"],
            attempt=obj["attempt"],
            decision=obj["decision"],
            reason=obj["reason"],
            actor=obj["actor"],
            ts=obj["ts"],
            chunk_index=obj.get("chunk_index"),
            segment_index=obj.get("segment_index"),
        )
