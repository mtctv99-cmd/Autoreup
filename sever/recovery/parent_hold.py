"""Fresh parent hold checks for automatic recovery entry points.

This is deliberately not a scan cache: a decision built before an operator hold
must be checked again before recovery can mutate or enqueue work. It is not an
atomic cancellation mechanism for work already accepted by a worker.
"""

from __future__ import annotations

import logging

from sever.core.blackboard import BlackboardClient

logger = logging.getLogger(__name__)


def is_legacy_publish_dependency_cascade(fields: dict[str, str], stage: str) -> bool:
    """Recognize only the exact historical automatic series cascade reason.

    No blank/unknown/operator marker is inferred to be stale. Callers must also
    constrain this exception to a job-scoped publish dependency operation.
    """
    target = fields.get("waiting_for_job_id")
    return bool(
        stage.partition(":")[0] == "publish"
        and fields.get("recovery_terminal_stage", "").partition(":")[0] == "publish"
        and fields.get("waiting_for_dependency") == "true"
        and target
        and fields.get("recovery_terminal_reason") in {
            f"dependency target {target} reached terminal-failure ({status}) - cascading terminal dependency"
            for status in ("failed", "cancelled", "upload_failed")
        }
    )


async def automatic_recovery_allowed(
    blackboard: BlackboardClient, job_id: str, *, require_parent: bool = True,
    publish_dependency_stage: str | None = None,
) -> bool:
    """Fail closed on a held/unreadable parent (and missing descendants' parent)."""
    try:
        fields = await blackboard.get_job_fields(job_id)
    except Exception as exc:
        logger.warning(
            "Automatic recovery parent read failed job=%s error_type=%s",
            job_id, type(exc).__name__,
        )
        return False
    if not fields:
        return not require_parent
    return fields.get("recovery_terminal") != "true" or bool(
        publish_dependency_stage
        and is_legacy_publish_dependency_cascade(fields, publish_dependency_stage)
    )
