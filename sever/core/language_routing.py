"""Language-scoped routing helpers shared by smart routing and recovery sweeps."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable

from sever.core.enums import StageState
from sever.core.keys import lang_field
from sever.core.stage_readiness import build_queue_payload_for_stage, check_stage_readiness


def final_stage_name(language: str) -> str:
    return "final_concat" if language == "vi" else f"final_concat:{language}"


def overlay_stage_name(language: str) -> str:
    return "overlay_chunk" if language == "vi" else f"overlay_chunk:{language}"


async def route_missing_language_finals(
    blackboard,
    enqueue: Callable[[str, dict[str, Any]], Awaitable[Any]],
    job_id: str,
    num_chunks: int,
    missing_languages: list[str],
) -> dict[str, Any]:
    """Queue only the missing per-language overlay/final work.

    The caller must have verified that job-scoped prerequisites are done.  Every
    state and queue item stays language-scoped, and final_concat is not queued
    until that language's overlay chunks are actually ready. Recovery queues
    through Blackboard's atomic lease/state commit; ``enqueue`` remains an
    argument for compatibility with existing callers.
    """
    queued_final: list[str] = []
    queued_translate: list[str] = []
    queued_overlay = 0

    # This is a global recovery/operator hold, including other language finals.
    # The atomic final scheduling/claim guards also cover a hold arriving after
    # this read. Do not initiate upstream repair on behalf of a held final.
    if (await blackboard.get_job_fields(job_id)).get("recovery_terminal") == "true":
        return {"final": [], "overlay_chunks": 0, "translate": []}

    for language in missing_languages:
        readiness = await check_stage_readiness(
            blackboard, job_id, final_stage_name(language)
        )
        current = await blackboard.get_stage_state(job_id, final_stage_name(language))
        # A normal sweeper never owns a running final, even if its lease expired;
        # the recovery classifier is responsible for that decision.
        if current == StageState.RUNNING:
            continue
        if readiness.ready:
            if await blackboard.schedule_stage_recovery(
                job_id, final_stage_name(language), current,
                payload=build_queue_payload_for_stage("final_concat", job_id=job_id, language=language),
            ):
                queued_final.append(language)
            continue

        state_field = lang_field("overlay_chunk_state", language)
        path_field = lang_field("overlay_chunk_path", language)
        missing_overlay_chunks: list[int] = []
        for chunk_index in range(num_chunks):
            chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
            chunk_path = chunk.get(path_field, "")
            if (
                chunk.get(state_field) != StageState.DONE.value
                or not chunk_path
                or not Path(chunk_path).exists()
            ):
                missing_overlay_chunks.append(chunk_index)

        if not missing_overlay_chunks:
            # Final artifact is missing but every overlay input exists, e.g.
            # final_concat_state was reset after a failed run.
            if await blackboard.schedule_stage_recovery(
                job_id, final_stage_name(language), current,
                payload=build_queue_payload_for_stage("final_concat", job_id=job_id, language=language),
            ):
                queued_final.append(language)
            continue

        needs_translate = False
        for chunk_index in missing_overlay_chunks:
            overlay_ready = await check_stage_readiness(
                blackboard,
                job_id,
                overlay_stage_name(language),
                chunk_index=chunk_index,
            )
            if overlay_ready.ready:
                overlay_stage = overlay_stage_name(language)
                overlay_current = await blackboard.get_stage_state(job_id, overlay_stage, chunk_index=chunk_index)
                if overlay_current != StageState.RUNNING and await blackboard.schedule_stage_recovery(
                    job_id, overlay_stage, overlay_current, chunk_index=chunk_index,
                    payload=build_queue_payload_for_stage("overlay_chunk", job_id=job_id, chunk_index=chunk_index, language=language),
                ):
                    queued_overlay += 1
            else:
                needs_translate = True

        if needs_translate:
            translate_stage = "translate" if language == "vi" else f"translate:{language}"
            translate_current = await blackboard.get_stage_state(job_id, translate_stage)
            if translate_current != StageState.RUNNING and await blackboard.schedule_stage_recovery(
                job_id, translate_stage, translate_current,
                payload={"job_id": job_id, "item_id": job_id, "language": language},
            ):
                queued_translate.append(language)

    return {
        "final": queued_final,
        "overlay_chunks": queued_overlay,
        "translate": queued_translate,
    }
