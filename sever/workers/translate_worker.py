"""TranslateWorker — Dịch segments văn bản sang tiếng Việt (job-scoped, sequential).

Stage thứ 6 trong pipeline. Job-scoped: 1 queue item cho cả job,
worker loop qua tất cả chunks theo thứ tự, context chain xuyên suốt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List

from sever.adapters_translate import TranslateAdapter
from sever.config.runtime_settings import get_render_config
from sever.core.enums import StageState
from sever.core.keys import job_key, queue_key
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.translation_service import TranslationValidator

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
        render_config = await get_render_config(render_profile_id)
        workflow = render_config.get("workflow", {}) if isinstance(render_config.get("workflow"), dict) else {}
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
        emit_tts: bool = True,
    ) -> None:
        workflow_mode = await self._workflow_mode(job_id)
        translated_field = f"translated_{language}" if language != "vi" else "translated"
        tts_state_field = f"tts_state:{language}" if language != "vi" else "tts_state"

        for segment in segments:
            idx = getattr(segment, "index", None)
            if idx is None and isinstance(segment, dict):
                idx = segment.get("index", 0)
            idx = int(idx if idx is not None else 0)

            text = getattr(segment, "text", None)
            if text is None and isinstance(segment, dict):
                text = segment.get("text", "")

            trans = getattr(segment, "translated", None)
            if trans is None and isinstance(segment, dict):
                trans = segment.get("translated", "")
            trans_str = str(trans or "").strip()

            start = getattr(segment, "start", None)
            if start is None and isinstance(segment, dict):
                start = segment.get("start", 0.0)

            end = getattr(segment, "end", None)
            if end is None and isinstance(segment, dict):
                end = segment.get("end", 0.0)

            tier = getattr(segment, "tier_used", None) or getattr(segment, "tier", None)
            if tier is None and isinstance(segment, dict):
                tier = segment.get("tier_used") or segment.get("tier", "")

            if not trans_str:
                logger.warning(
                    "translate_worker: skipping empty translation for seg %d:%d",
                    chunk_index, idx,
                )
                continue

            if language != "zh" and TranslationValidator.CHINESE_PATTERN.search(trans_str):
                logger.error(
                    "translate_worker: refusing to persist Chinese text to lang=%s for seg %d:%d (%r)",
                    language, chunk_index, idx, trans_str,
                )
                continue

            existing = await self._blackboard.get_segment_fields(
                job_id, chunk_index, idx,
            )
            already_emitted = existing.get(tts_state_field) in (
                StageState.PENDING.value, StageState.RUNNING.value, StageState.DONE.value,
            )

            fields = {
                "text": str(text),
                translated_field: trans_str,
                "start": str(start),
                "end": str(end),
                "tier": str(tier or ""),
            }
            if language == "vi":
                fields["translated"] = trans_str

            if workflow_mode == "subtitle_only":
                await self._blackboard.set_segment_fields(
                    job_id, chunk_index, idx, fields,
                )
                logger.info("translate_worker: committed segment %d:%d to Redis (subtitle_only, lang=%s)", chunk_index, idx, language)
                continue

            if emit_tts and not already_emitted:
                fields[tts_state_field] = StageState.PENDING.value
                await self._blackboard.set_segment_fields(
                    job_id, chunk_index, idx, fields,
                )
                logger.info("translate_worker: committed segment %d:%d to Redis (tts_state=%s for lang=%s)", chunk_index, idx, StageState.PENDING.value, language)
                
                item = {
                    "job_id": job_id,
                    "chunk_index": chunk_index,
                    "segment_index": idx,
                    "item_id": f"{job_id}:chunk:{chunk_index}:segment:{idx}:{language}",
                    "language": language,
                }
                await self._blackboard.enqueue_stage_item("tts", item)
                logger.info("translate_worker: domino emit segment %d:%d lang=%s", chunk_index, idx, language)
            else:
                await self._blackboard.set_segment_fields(
                    job_id, chunk_index, idx, fields,
                )
                logger.info("translate_worker: updated segment %d:%d in Redis (lang=%s)", chunk_index, idx, language)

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
                    state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {state_field: StageState.DONE.value})
                    all_chunk_results.append({"chunk_index": ci, "segments": [], "language": lang})
                    continue

                # Check if chunk was already translated in a previous partial run
                chunk_fields = await self._blackboard.get_chunk_fields(stage_input.job_id, ci)
                chunk_trans_field = f"translated_segments:{lang}" if lang != "vi" else "translated_segments"
                existing_segs_raw = chunk_fields.get(chunk_trans_field)
                if existing_segs_raw:
                    try:
                        cached_translated = json.loads(existing_segs_raw)
                        if len(cached_translated) == len(segments):
                            logger.info(
                                "translate_worker: chunk %d already translated (%d segs) — reusing cached translation",
                                ci, len(cached_translated),
                            )
                            prev_translated.extend(cached_translated)
                            prev_translated = prev_translated[-20:]
                            all_chunk_results.append({"chunk_index": ci, "segments": cached_translated, "language": lang})
                            continue
                    except Exception:
                        pass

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
                    # Persist partial translation progress without emitting to queue:tts yet
                    await self._persist_segments(
                        stage_input.job_id, ci, translated_segments, language=current_lang, emit_tts=False,
                    )

                result = await service.translate_batch(batch, on_partial_success=on_partial)
                if not result.success:
                    raise RuntimeError(f"translation_failed for lang={lang}: {result.error}")

                # Check if result is degraded (contains passthrough or untranslated Chinese text)
                has_degraded = getattr(result, "is_degraded", False) or any(
                    (s.tier_used == "passthrough") or (lang != "zh" and re.search(r"[一-鿿]", s.translated or ""))
                    for s in result.segments
                )
                if has_degraded:
                    logger.warning(
                        "translate_worker: chunk %d contains passthrough or untranslated Chinese text! Marking job %s as translation_degraded.",
                        ci, stage_input.job_id,
                    )
                    await self._blackboard.set_job_fields(
                        stage_input.job_id,
                        {
                            "translation_degraded": "true",
                            "degraded_reason": f"chunk {ci} has untranslated passthrough or Chinese text for language {lang}",
                        },
                    )

                # Batch completed and verified: safely emit completed segments to queue:tts
                await self._persist_segments(
                    stage_input.job_id, ci, result.segments, language=current_lang, emit_tts=True,
                )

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
                await self._blackboard.redis_client.set(context_key, json.dumps(prev_translated), ex=86400)

                all_chunk_results.append({"chunk_index": ci, "segments": translated, "language": lang})

                logger.info(
                    "translate_worker: chunk %d done for job %s lang=%s (%d segments)",
                    ci, stage_input.job_id, lang, len(translated),
                )

            # Segments translated successfully for this language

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
        job_fields = {
            (f"translate_state:{lang}" if lang != "vi" else "translate_state"): StageState.DONE.value
            for lang in languages_done
        }
        if job_fields:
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

