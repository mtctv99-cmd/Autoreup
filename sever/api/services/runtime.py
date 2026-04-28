from __future__ import annotations

from typing import Any

from sever.api.services.system import (
    SYSTEM_CAPABILITIES,
    build_invalid_scale_error,
    build_missing_worker_error,
    build_system_capabilities_payload,
    build_system_control_response,
    build_system_control_response_payload,
    build_system_control_response_payload_or_error,
    build_system_status_payload,
    build_unsupported_system_action_error,
    build_worker_scale_detail_payload,
    build_worker_scale_detail_payload_or_error,
    build_worker_start_detail_payload,
    build_worker_start_detail_payload_or_error,
    build_worker_stop_detail_payload,
    build_worker_stop_detail_payload_or_error,
    desired_scale_for_start,
    desired_state_for_scale,
    ensure_known_worker,
    ensure_supported_system_action,
    get_worker_detail_payload,
    get_worker_detail_payload_or_error,
    reconcile_worker_and_fetch_detail_payload,
    worker_scale_target,
    worker_start_target,
    worker_stop_target,
)
from sever.api.services.jobs import (
    audit_record_from_payload,
    build_audit_record_payload,
    build_audit_response_payload,
    build_create_job_fields,
    build_job_detail_payload,
    build_job_detail_response_payload,
    build_job_list_payload,
    build_job_list_response_payload,
    build_job_summary_payload,
    build_legacy_audit_record_payload,
    build_legacy_job_detail_payload,
    build_missing_job_detail,
    build_missing_job_error,
    build_status_filter,
    cancel_job_or_error,
    create_job_payload,
    is_job_root_key,
    job_audit_records_from_payload,
    job_detail_from_payload,
    job_list_from_payload,
    job_summary_from_payload,
    list_job_summary_payloads,
    normalize_pagination_limit,
    normalize_pagination_offset,
    normalize_status_filters,
    paginate_job_summary_payloads,
    read_job_audit_payloads,
    read_job_audit_response_payloads,
    read_job_detail_payload,
    read_job_detail_payload_or_error,
    read_legacy_job_audit_payloads,
    read_legacy_job_detail_payload,
)
from sever.api.services.workers import (
    build_worker_detail_payload,
    build_worker_runtime_payload,
    build_worker_summary_payload,
    build_workers_list_payload,
    collect_worker_health,
    collect_worker_runtime,
    list_worker_summaries,
    read_worker_control,
    read_worker_runtime_payloads,
    worker_detail_from_payload,
    worker_instances_from_payload,
    workers_list_response_from_payloads,
)
from sever.api.services.metrics import (
    build_legacy_metrics_payload,
    build_metrics_response_payload,
    build_metrics_snapshot,
    build_queue_metrics_response_payload,
    build_queue_metrics_snapshot,
    build_worker_metrics_response_payload,
    build_worker_metrics_snapshot,
    collect_stage_metrics,
)


HEARTBEAT_STALE_SECONDS = 60
STAGES: list[str] = [
    "job_init",
    "metadata",
    "download",
    "audio_chunk",
    "stt",
    "translate",
    "tts",
    "qc",
    "video_clip",
    "segment_render",
    "merge",
    "publish",
]


def decode_hash(raw: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in raw.items()
    }
