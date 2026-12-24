from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WorkerConfig:
    worker_id: str
    stages: list[str]
    node_id: str = "local-node"
    max_tasks: int = 1
    lease_ttl_secs: int = 60
    heartbeat_interval_secs: float = 15.0
    safety_margin_secs: float = 5.0
    poll_interval_secs: float = 1.0
    stt_profile: str = "funasr_local"


@dataclass(frozen=True)
class ClaimedTask:
    task_id: int
    job_id: str
    stage: str
    language: str
    chunk_index: int | None
    segment_index: int | None
    item_key: str
    task_revision: int
    lease_id: str
    fencing_token: int
    lease_ttl_secs: int
    lease_expires_at_ms: int
    priority_score: float
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClaimedTask:
        return cls(
            task_id=int(data["task_id"]),
            job_id=str(data["job_id"]),
            stage=str(data["stage"]),
            language=str(data.get("language") or ""),
            chunk_index=data.get("chunk_index"),
            segment_index=data.get("segment_index"),
            item_key=str(data["item_key"]),
            task_revision=int(data["task_revision"]),
            lease_id=str(data["lease_id"]),
            fencing_token=int(data["fencing_token"]),
            lease_ttl_secs=int(data.get("lease_ttl_secs", 60)),
            lease_expires_at_ms=int(data.get("lease_expires_at_ms", 0)),
            priority_score=float(data.get("priority_score", 0.0)),
            payload=dict(data.get("payload") or {}),
        )


@dataclass(frozen=True)
class NextStageItem:
    stage: str
    language: str = ""
    chunk_index: int | None = None
    segment_index: int | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "language": self.language,
            "chunk_index": self.chunk_index,
            "segment_index": self.segment_index,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class CommitResult:
    artifacts: dict[str, Any] = field(default_factory=dict)
    next_items: list[NextStageItem] = field(default_factory=list)
    set_remaining_chunks: int | None = None
    set_job_status: str | None = None


@dataclass(frozen=True)
class GpuSlotAllocation:
    gpu_index: int
    slot_kind: str
    slot_no: int
    expires_at_ms: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GpuSlotAllocation:
        return cls(
            gpu_index=int(data["gpu_index"]),
            slot_kind=str(data["slot_kind"]),
            slot_no=int(data["slot_no"]),
            expires_at_ms=int(data["expires_at_ms"]),
        )


class GpuOomError(RuntimeError):
    """Raised by a media handler when CUDA/NVENC OOM occurs on a specific GPU."""

    def __init__(self, message: str, gpu_index: int | None = None) -> None:
        super().__init__(message)
        self.gpu_index = gpu_index


class NvencCapacityError(RuntimeError):
    """Raised when NVENC sessions are temporarily exhausted (does not burn retry)."""


class PermanentTaskError(RuntimeError):
    """Raised for non-retryable configuration/input errors."""
