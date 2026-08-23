"""TranslateWorker — Dịch segments văn bản sang tiếng Việt (job-scoped, sequential).

Stage thứ 6 trong pipeline. Job-scoped: 1 queue item cho cả job,
worker loop qua tất cả chunks theo thứ tự, context chain xuyên suốt.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List

from sever.adapters_translate import TranslateAdapter
from sever.config.runtime_settings import get_render_profile
from sever.core.enums import StageState
from sever.core.keys import job_key, queue_key
from sever.core.stage_worker_base import StageWorkerBase

logger = logging.getLogger(__name__)

_MAX_CONTROLLED_RETRY: int = 5


@dataclass
class TranslateInput:
    job_id: str
    chunks: List[Dict[str, Any]]
    context: str | None
    target_languages: List[str] | None = None
    source_language: str = "zh"


@dataclass
class TranslateOutput:
    job_id: str
    chunks: List[Dict[str, Any]]
    languages: List[str] | None = None


class TranslateWorker(StageWorkerBase):
    def __init__(self, *args, adapter: TranslateAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._adapter = adapter or TranslateAdapter()

    async def _workflow_mode(self, job_id: str) -> str:
        job_data = await self._blackboard.get_job_fields(job_id)
        render_profile_id = str(job_data.get("render_profile_id") or "0")
        render_profile = await get_render_profile(render_profile_id)
        workflow = render_profile.get("workflow", {}) if isinstance(render_profile.get("workflow"), dict) else {}
        return str(workflow.get("mode") or "tts_dubbed")

    async def load_input(self, item: dict) -> TranslateInput:
        job_id = item["job_id"]
        job_data = await self._blackboard.get_job_fields(job_id)
        num_chunks = int(job_data.get("num_chunks") or job_data.get("total_chunks") or 0)

        chunks = []
        for i in range(num_chunks):
            chunk = await self._blackboard.get_chunk_fields(job_id, i)
            segs = json.loads(chunk.get("segments", "[]"))
            chunks.append({"chunk_index": i, "segments": segs})

        context = f"Title: {job_data.get('title', '')}"
        raw_languages = job_data.get("target_languages", '["vi"]')
        try:
            target_languages = json.loads(raw_languages) if isinstance(raw_languages, str) else list(raw_languages)
        except (json.JSONDecodeError, TypeError):
            target_languages = ["vi"]
        source_language = job_data.get("source_language", "zh")
        return TranslateInput(job_id=job_id, chunks=chunks, context=context, target_languages=target_languages, source_language=source_language)

    async def validate_preconditions(self, stage_input: TranslateInput) -> None:
        for chunk in stage_input.chunks:
            if chunk["segments"]:
                return
        logger.info(
            "translate_worker: all chunks have empty segments for job %s",
            stage_input.job_id,
        )

    async def _persist_segments(
        self, job_id: str, chunk_index: int, segments: List[Any],
        language: str = "vi",
    ) -> None:
        workflow_mode = await self._workflow_mode(job_id)
        translated_field = f"translated_{language}" if language != "vi" else "translated"
        tts_state_field = f"tts_state:{language}" if language != "vi" else "tts_state"

        for segment in segments:
            existing = await self._blackboard.get_segment_fields(
                job_id, chunk_index, segment.index,
            )
            already_emitted = existing.get(tts_state_field) == StageState.PENDING.value

            fields = {
                "text": str(segment.text),
                translated_field: str(segment.translated),
                "start": str(segment.start),
                "end": str(segment.end),
                "tier": str(segment.tier_used or ""),
            }
            if language == "vi":
                fields["translated"] = str(segment.translated)

            if workflow_mode == "subtitle_only":
                await self._blackboard.set_segment_fields(
                    job_id, chunk_index, segment.index, fields,
                )
                logger.info("translate_worker: committed segment %d:%d to Redis (subtitle_only, lang=%s)", chunk_index, segment.index, language)
                continue

            if not already_emitted:
                fields[tts_state_field] = StageState.PENDING.value
                await self._blackboard.set_segment_fields(
                    job_id, chunk_index, segment.index, fields,
                )
                logger.info("translate_worker: committed segment %d:%d to Redis (tts_state=%s for lang=%s)", chunk_index, segment.index, StageState.PENDING.value, language)
                
                item = {
                    "job_id": job_id,
                    "chunk_index": chunk_index,
                    "segment_index": segment.index,
                    "item_id": f"{job_id}:chunk:{chunk_index}:segment:{segment.index}:{language}",
                    "language": language,
                }
                await self._blackboard.enqueue_stage_item("tts", item)
                logger.info("translate_worker: domino emit segment %d:%d lang=%s", chunk_index, segment.index, language)
            else:
                await self._blackboard.set_segment_fields(
                    job_id, chunk_index, segment.index, fields,
                )
                logger.info("translate_worker: updated segment %d:%d in Redis (lang=%s)", chunk_index, segment.index, language)

    async def execute_stage(self, stage_input: TranslateInput) -> TranslateOutput:
        all_chunk_results = []
        workflow_mode = await self._workflow_mode(stage_input.job_id)
        target_languages = stage_input.target_languages or ["vi"]
        source_language = stage_input.source_language or "zh"

        for lang in target_languages:
            # Skip language if all chunks already translated (recovery re-run)
            all_chunks_done = True
            for ck in stage_input.chunks:
                state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
                chunk_fields = await self._blackboard.get_chunk_fields(stage_input.job_id, ck["chunk_index"])
                chunk_state = chunk_fields.get(state_field)
                if chunk_state != "done":
                    all_chunks_done = False
                    break
            if all_chunks_done:
                logger.info("translate_worker: lang=%s already done for all chunks — skipping", lang)
                # Ensure job-level translate_state reflects done so pipeline progresses
                job_fields = {"translate_state": StageState.DONE.value}
                if lang != "vi":
                    job_fields[f"translate_state:{lang}"] = StageState.DONE.value
                await self._blackboard.set_job_fields(stage_input.job_id, job_fields)
                continue
            logger.info("translate_worker: translating to lang=%s for job %s", lang, stage_input.job_id)
            # Per-language title context cho chất lượng dịch tốt hơn
            lang_title_field = f"translated_title:{lang}" if lang != "vi" else "translated_title"
            job_fields = await self._blackboard.get_job_fields(stage_input.job_id)
            lang_title = job_fields.get(lang_title_field) or job_fields.get("title", "")
            lang_context = f"Title ({lang}): {lang_title}"

            context_key = f"ctx:{stage_input.job_id}:last_segments:{lang}"
            raw_context = await self._blackboard.redis_client.get(context_key)
            if raw_context:
                try:
                    prev_translated = json.loads(raw_context.decode() if isinstance(raw_context, bytes) else raw_context)
                except Exception:
                    prev_translated = []
            else:
                prev_translated = []

            for chunk in stage_input.chunks:
                ci = chunk["chunk_index"]
                segments = chunk["segments"]

                if not segments:
                    logger.info("translate_worker: skip empty chunk %d for job %s", ci, stage_input.job_id)
                    translate_state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
                    await self._blackboard.set_chunk_fields(
                        stage_input.job_id, ci,
                        {translate_state_field: StageState.DONE.value},
                    )
                    all_chunk_results.append({"chunk_index": ci, "segments": [], "language": lang})
                    continue

                history = prev_translated[-20:] if prev_translated else []
                service = await self._adapter.get_translator()
                batch = self._adapter.to_translation_batch(
                    segments=segments,
                    history=history,
                    context=lang_context,
                )
                batch.source_language = source_language
                batch.target_language = lang

                current_lang = lang
                async def on_partial(translated_segments: List[Any]):
                    await self._persist_segments(
                        stage_input.job_id, ci, translated_segments, language=current_lang,
                    )

                result = await service.translate_batch(batch, on_partial_success=on_partial)
                if not result.success:
                    raise RuntimeError(f"translation_failed for lang={lang}: {result.error}")

                translated = [
                    {
                        "index": s.index,
                        "text": s.text,
                        "translated": s.translated,
                        "start": s.start,
                        "end": s.end,
                        "tier": s.tier_used,
                        "language": lang,
                    }
                    for s in result.segments
                ]

                prev_translated.extend(translated)
                prev_translated = prev_translated[-20:]
                await self._blackboard.redis_client.set(context_key, json.dumps(prev_translated))

                all_chunk_results.append({"chunk_index": ci, "segments": translated, "language": lang})

                logger.info(
                    "translate_worker: chunk %d done for job %s lang=%s (%d segments)",
                    ci, stage_input.job_id, lang, len(translated),
                )

            # Mark translate_state done for this language on each chunk
            for chunk in stage_input.chunks:
                ci = chunk["chunk_index"]
                if chunk["segments"]:
                    translate_state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
                    await self._blackboard.set_chunk_fields(
                        stage_input.job_id, ci,
                        {translate_state_field: StageState.DONE.value},
                    )

        return TranslateOutput(
            job_id=stage_input.job_id,
            chunks=all_chunk_results,
            languages=target_languages,
        )

    async def persist_done(self, output: TranslateOutput) -> None:
        languages_done = set()
        for chunk in output.chunks:
            ci = chunk["chunk_index"]
            segs = chunk["segments"]
            lang = chunk.get("language", "vi")
            languages_done.add(lang)
            segs_json = json.dumps(segs, ensure_ascii=False)
            translated_field = f"translated_segments:{lang}" if lang != "vi" else "translated_segments"
            count_field = f"translated_segments_count:{lang}" if lang != "vi" else "translated_segments_count"
            state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
            await self._blackboard.set_chunk_fields(
                output.job_id,
                ci,
                {
                    translated_field: segs_json,
                    count_field: str(len(segs)),
                    state_field: StageState.DONE.value,
                },
            )
        # Set job-level translate_state DONE so stage_readiness checks (which read
        # job hash) can verify translate is complete before allowing tts/overlay_chunk.
        target_langs = output.languages or ["vi"]
        job_fields = {"translate_state": StageState.DONE.value}
        for lang in set(target_langs) | languages_done:
            if lang != "vi":
                job_fields[f"translate_state:{lang}"] = StageState.DONE.value
        await self._blackboard.set_job_fields(output.job_id, job_fields)
        logger.info("translate_worker: persist_done for job %s languages=%s", output.job_id, sorted(languages_done))

    async def emit_next(self, output: TranslateOutput) -> None:
        languages_emitted = set()
        for chunk in output.chunks:
            ci = chunk["chunk_index"]
            segs = chunk["segments"]
            lang = chunk.get("language", "vi")
            if not segs:
                continue
            if (ci, lang) in languages_emitted:
                continue
            languages_emitted.add((ci, lang))

            workflow_mode = await self._workflow_mode(output.job_id)
            if workflow_mode == "subtitle_only":
                overlay_item = {
                    "job_id": output.job_id,
                    "chunk_index": ci,
                    "item_id": f"{output.job_id}:chunk:{ci}:{lang}",
                    "language": lang,
                }
                await self._queue_consumer.enqueue("queue:overlay_chunk", overlay_item)
                logger.info("translate_worker: emit overlay_chunk (subtitle_only) for job=%s chunk=%d lang=%s", output.job_id, ci, lang)
            else:
                logger.info("translate_worker: skip overlay_chunk emit (waiting for tts) for job=%s chunk=%d lang=%s", output.job_id, ci, lang)

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        item_id: str = item.get("item_id", "unknown")
        job_id: str = item.get("job_id", "unknown")

        try:
            await self._inflight.release(self.stage, item_id)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to release inflight for %s/%s",
                self.stage, item_id,
            )

        try:
            await self._mark_stage_retry_scheduled(item)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to set RETRY_SCHEDULED for job %s stage %s",
                job_id, self.stage,
            )

        try:
            await self._write_error_fields(item, error)
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to write error fields for job %s stage %s",
                job_id, self.stage,
            )

        retry_exceeded = False
        try:
            new_retry = await self._increment_retry_count(
                job_id, chunk_index=None, segment_index=None,
            )
            item["retry_count"] = str(new_retry)
            if new_retry > _MAX_CONTROLLED_RETRY:
                retry_exceeded = True
        except Exception:
            logger.exception(
                "handle_controlled_error: failed to increment retry_count for job %s",
                job_id,
            )

        if retry_exceeded:
            try:
                await self._mark_stage_failed(item)
            except Exception:
                logger.exception(
                    "handle_controlled_error: failed to mark FAILED for job %s",
                    job_id,
                )
            logger.warning(
                "retry budget exhausted for stage=%s item_id=%s retry_count=%s — "
                "marking FAILED",
                self.stage, item_id, item.get("retry_count", "?"),
            )
        else:
            delay = min(60 * (2 ** (new_retry - 1)), 900)
            logger.info(
                "backoff retry: stage=%s item_id=%s retry=%s delay=%ds",
                self.stage, item_id, new_retry, delay,
            )
            fallback = (
                self.dequeue_queues[-1]
                if getattr(self, "dequeue_queues", None)
                else self.queue_name
            )
            await self._queue_consumer.enqueue(
                item.get("_source_queue") or fallback, item
            )

        await self._emit_event(
            event_type="stage_failed",
            item=item,
            error_code=type(error).__name__,
            error_message=str(error),
        )

        logger.error(
            "stage %s failed for item %s (job %s): %s: %s",
            self.stage, item_id, job_id, type(error).__name__, error,
        )

        try:
            await self._metrics.record_stage_error(self.stage, type(error).__name__)
        except Exception:
            logger.debug("handle_controlled_error: metrics record failed (non-critical)")

    async def _clear_queue_state(self, item: dict) -> None:
        job_id = item["job_id"]
        await self._blackboard.set_job_fields(job_id, {"queue_state": "none"})

    async def _clear_error_fields(self, item: dict) -> None:
        await self._blackboard.clear_job_fields(item["job_id"], ("error_code", "error_message"))

    async def _increment_retry_count(
        self, job_id: str, *, chunk_index: int | None = None, segment_index: int | None = None,
        gap_index: int | None = None,
    ) -> int:
        return await self._blackboard.increment_retry_count(job_id)
