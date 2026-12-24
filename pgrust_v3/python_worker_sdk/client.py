from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .models import ClaimedTask, GpuSlotAllocation, NextStageItem


class ControlPlaneError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class LeaseConflictError(ControlPlaneError):
    """HTTP 409 Conflict: stale lease_id, fencing_token, or rolled-back revision."""


class GpuBusyError(ControlPlaneError):
    """HTTP 503 Service Unavailable: no free GPU slot for requested slot_kind."""


class ControlPlaneClient:
    """Thin stdlib HTTP/JSON client for Rust Control Plane internal worker API."""

    def __init__(
        self,
        base_url: str,
        *,
        auth_token: str | None = None,
        timeout_secs: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token
        self.timeout_secs = timeout_secs

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"

        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_secs) as resp:
                raw = resp.read()
                if resp.status == 204 or not raw:
                    return resp.status, {}
                return resp.status, json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw_err).get("error", raw_err)
            except ValueError:
                msg = raw_err
            if exc.code == 409:
                raise LeaseConflictError(exc.code, msg) from exc
            if exc.code == 503:
                raise GpuBusyError(exc.code, msg) from exc
            raise ControlPlaneError(exc.code, msg) from exc

    def claim(
        self,
        *,
        worker_id: str,
        node_id: str,
        stages: list[str],
        max_tasks: int = 1,
        lease_ttl_secs: int = 60,
        stt_profile: str = "funasr_local",
    ) -> list[ClaimedTask]:
        status, data = self._post_json(
            "/internal/workers/claim",
            {
                "worker_id": worker_id,
                "node_id": node_id,
                "stages": stages,
                "stt_profile": stt_profile,
                "max_tasks": max_tasks,
                "lease_ttl_secs": lease_ttl_secs,
            },
        )
        if status == 204 or not data:
            return []
        return [ClaimedTask.from_dict(item) for item in data.get("tasks", [])]

    def heartbeat(
        self,
        *,
        task_id: int,
        lease_id: str,
        fencing_token: int,
        progress_pct: float = 0.0,
        lease_ttl_secs: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "progress_pct": progress_pct,
        }
        if lease_ttl_secs is not None:
            payload["lease_ttl_secs"] = lease_ttl_secs
        _, data = self._post_json("/internal/workers/heartbeat", payload)
        return data

    def gpu_acquire(
        self,
        *,
        task_id: int,
        lease_id: str,
        fencing_token: int,
        worker_id: str,
        slot_kind: str = "nvenc",
        preferred_gpu: int | None = None,
        lease_ttl_secs: int | None = None,
    ) -> GpuSlotAllocation:
        payload: dict[str, Any] = {
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "worker_id": worker_id,
            "slot_kind": slot_kind,
        }
        if preferred_gpu is not None:
            payload["preferred_gpu"] = preferred_gpu
        if lease_ttl_secs is not None:
            payload["lease_ttl_secs"] = lease_ttl_secs
        _, data = self._post_json("/internal/workers/gpu/acquire", payload)
        return GpuSlotAllocation.from_dict(data)

    def gpu_release(
        self,
        *,
        task_id: int,
        lease_id: str,
        fencing_token: int,
    ) -> int:
        _, data = self._post_json(
            "/internal/workers/gpu/release",
            {
                "task_id": task_id,
                "lease_id": lease_id,
                "fencing_token": fencing_token,
            },
        )
        return int(data.get("released", 0))

    def commit(
        self,
        *,
        task_id: int,
        lease_id: str,
        fencing_token: int,
        worker_id: str = "",
        artifacts: dict[str, Any] | None = None,
        next_items: list[NextStageItem] | None = None,
        set_remaining_chunks: int | None = None,
        set_job_status: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "worker_id": worker_id,
            "artifacts": artifacts or {},
            "next_items": [item.to_dict() for item in (next_items or [])],
        }
        if set_remaining_chunks is not None:
            payload["set_remaining_chunks"] = set_remaining_chunks
        if set_job_status is not None:
            payload["set_job_status"] = set_job_status
        _, data = self._post_json("/internal/workers/commit", payload)
        return data

    def fail(
        self,
        *,
        task_id: int,
        lease_id: str,
        fencing_token: int,
        error_kind: str,
        error_code: str = "",
        error_message: str = "",
        gpu_index: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "error_kind": error_kind,
            "error_code": error_code,
            "error_message": error_message,
        }
        if gpu_index is not None:
            payload["gpu_index"] = gpu_index
        _, data = self._post_json("/internal/workers/fail", payload)
        return data
