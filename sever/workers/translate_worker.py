"""TranslateWorker — Dịch segments văn bản sang tiếng Việt (job-scoped, sequential).

Stage thứ 6 trong pipeline. Job-scoped: 1 queue item cho cả job,
worker loop qua tất cả chunks theo thứ tự, context chain xuyên suốt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, asdict, replace
from sever.core.content_identity import content_fingerprint, identity_matches
from typing import Any, Dict, List

from sever.adapters_translate import TranslateAdapter
from sever.core.enums import StageState
from sever.core.keys import job_key, queue_key
from sever.core.stage_worker_base import StageWorkerBase
from sever.services.translation_service import TranslatedSegment, TranslationResult, TranslationValidator, TranslationSegment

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


class TranslationProviderWait(RuntimeError):
    def __init__(self, reason: str, delay: int) -> None:
        super().__init__(reason)
        self.delay = delay


class TranslateWorker(StageWorkerBase):
    def __init__(self, *args, adapter: TranslateAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._adapter = adapter or TranslateAdapter()

    async def _mark_stage_running(self, item: dict) -> bool:
        fields = await self._blackboard.get_job_fields(item["job_id"])
        retry_at = float(fields.get("translation_retry_at") or 0)
        if fields.get("error_code") == "TranslationProviderReview" or retry_at > time.time():
            return False
        return await super()._mark_stage_running(item)

    async def _write_error_fields(self, item: dict, error: Exception) -> None:
        await self._blackboard.set_job_fields(item["job_id"], {
            "translation_retry_at": "", "error_code": type(error).__name__, "error_message": str(error),
        })

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        if not isinstance(error, TranslationProviderWait):
            await super().handle_controlled_error(item, error)
            return

        from sever.core.revisions import ObsoleteRevision

        job_id = item["job_id"]
        fields = await self._blackboard.get_job_fields(job_id)
        now = time.time()
        started = float(fields.get("translation_wait_started_at") or now)
        probes = int(fields.get("translation_provider_probes") or 0) + 1
        deadline = started + 86400
        exhausted = not error.delay or now >= deadline
        try:
            if fields.get("translate_state") != StageState.RUNNING.value:
                return
            await self._blackboard.set_job_fields(job_id, {
                "translate_state": (StageState.FAILED if exhausted else StageState.RETRY_SCHEDULED).value,
                "translation_retry_at": "" if exhausted else str(min(now + error.delay, deadline)),
                "translation_wait_started_at": str(started),
                "translation_provider_probes": str(probes),
                "error_code": "TranslationProviderReview" if exhausted else "TranslationProviderWait",
                "error_message": str(error),
                "queue_state": "none",
            })
            if exhausted:
                logger.warning("translate_worker: job %s requires provider review (%s)", job_id, error)
            else:
                logger.warning("translate_worker: job %s waiting %ds to retry provider", job_id, error.delay)
        except ObsoleteRevision:
            return
        finally:
            await self._inflight.release(self.stage, item["item_id"])

    async def _workflow_mode(self, job_id: str) -> str:
        from sever.config.runtime_settings import resolve_job_workflow_mode
        return await resolve_job_workflow_mode(self._blackboard, job_id)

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
    ) -> List[Dict[str, Any]]:
        """Persist effective operator/provider rows and return the committed content."""
        workflow_mode = await self._workflow_mode(job_id)
        translated_field = f"translated_{language}" if language != "vi" else "translated"
        tts_state_field = f"tts_state:{language}" if language != "vi" else "tts_state"
        persisted = []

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

            existing = await self._blackboard.get_segment_fields(
                job_id, chunk_index, idx,
            )
            manual = existing.get(f"manual_translation:{language}")
            has_manual = isinstance(manual, str) and bool(manual.strip())
            if has_manual:
                trans_str = manual
            # execute_stage validates provider output before applying operator
            # edits. Deliberate manual names may use CJK in any target language.
            if not trans_str or (not has_manual and language not in {"zh", "ja"}
                                 and TranslationValidator.CHINESE_PATTERN.search(trans_str)):
                raise ValueError(f"invalid_content for segment {chunk_index}:{idx} (lang={language})")
            if isinstance(existing.get("manual_source_text"), str):
                text = existing["manual_source_text"]
            already_emitted = existing.get(tts_state_field) in (
                StageState.RUNNING.value, StageState.DONE.value,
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
            persisted.append({
                "index": idx, "text": fields["text"], "translated": trans_str,
                "start": start, "end": end, "tier": fields["tier"], "language": language,
            })

            if workflow_mode in {"subtitle_only", "original_vocals"}:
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
        return persisted

    @staticmethod
    def _valid_result_segments(segments: Any, originals: List[TranslationSegment], language: str) -> bool:
        """Validate complete provider success before any final persistence or TTS."""
        expected = {segment.index: segment for segment in originals}
        if not isinstance(segments, list) or len(segments) != len(expected):
            return False
        seen = set()
        validator = TranslationValidator()
        for row in segments:
            index = getattr(row, "index", None)
            if type(index) is not int or index not in expected or index in seen:
                return False
            if getattr(row, "tier_used", None) == "passthrough" or not validator.is_valid(
                expected[index].text, getattr(row, "translated", None), language,
            ):
                return False
            seen.add(index)
        return seen == set(expected)

    async def execute_stage(self, stage_input: TranslateInput) -> TranslateOutput:
        all_chunk_results = []
        workflow_mode = await self._workflow_mode(stage_input.job_id)
        target_languages = stage_input.target_languages or ["vi"]
        source_language = stage_input.source_language or "zh"
        # Keep local provider cooldowns across chunks/languages even without Redis.
        service = None

        for lang in target_languages:
            logger.info("translate_worker: translating to lang=%s for job %s", lang, stage_input.job_id)
            # Per-language title context cho chất lượng dịch tốt hơn
            lang_title_field = f"translated_title:{lang}" if lang != "vi" else "translated_title"
            job_fields = await self._blackboard.get_job_fields(stage_input.job_id)
            lang_title = job_fields.get(lang_title_field) or job_fields.get("title", "")
            lang_context = f"Title ({lang}): {lang_title}"

            # Backend producer contract: JSON object source-name -> confirmed
            # target-name stored on job as translation_glossary:<language>.
            raw_glossary = job_fields.get(f"translation_glossary:{lang}", "{}")
            glossary = json.loads(raw_glossary) if isinstance(raw_glossary, str) else raw_glossary
            if not isinstance(glossary, dict) or any(
                not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
                for k, v in glossary.items()
            ):
                raise ValueError(f"invalid translation_glossary:{lang}: expected nonempty string pairs")
            context_key = f"ctx:{stage_input.job_id}:last_segments:{lang}"
            # Rebuild context in source order so recovery does not seed chunk zero
            # with the previous run's final translated chunk.
            prev_translated = []

            for chunk_position, chunk in enumerate(stage_input.chunks):
                ci = chunk["chunk_index"]
                segments = chunk["segments"]

                if not segments:
                    logger.info("translate_worker: skip empty chunk %d for job %s", ci, stage_input.job_id)
                    state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {state_field: StageState.DONE.value})
                    all_chunk_results.append({"chunk_index": ci, "segments": [], "language": lang})
                    continue

                history = prev_translated[-20:] if prev_translated else []
                if service is None:
                    service = await self._adapter.get_translator()
                batch = self._adapter.to_translation_batch(
                    segments=segments, history=history, context=lang_context,
                )
                # Adjacent chunks are read-only context with nonrequested IDs.
                neighbors = []
                if chunk_position:
                    previous = stage_input.chunks[chunk_position - 1]["segments"][-2:]
                    neighbors.extend(TranslationSegment(index=i - len(previous), text=row.get("text", "")) for i, row in enumerate(previous))
                if chunk_position + 1 < len(stage_input.chunks):
                    following = stage_input.chunks[chunk_position + 1]["segments"][:2]
                    neighbors.extend(TranslationSegment(index=len(segments) + i, text=row.get("text", "")) for i, row in enumerate(following))
                batch.glossary = dict(glossary)
                batch.neighbor_context = list(batch.segments) + neighbors
                batch.source_language = source_language
                batch.target_language = lang
                fingerprint = content_fingerprint(
                    "translation", inputs={"segments": segments, "batch": asdict(batch)},
                    config={"tiers": getattr(service, "tiers", []), "max_retries": getattr(service, "max_retries", 3),
                            "validation_version": 2},
                )
                chunk_fields = await self._blackboard.get_chunk_fields(stage_input.job_id, ci)
                chunk_trans_field = f"translated_segments:{lang}" if lang != "vi" else "translated_segments"
                identity_field = f"translation_identity:{lang}"
                existing_segs_raw = chunk_fields.get(chunk_trans_field)
                if existing_segs_raw and identity_matches(chunk_fields.get(identity_field), fingerprint):
                    # Replay persistence so manual edits and missing/pending TTS
                    # work are honored even when no provider call is needed.
                    cached_translated = await self._persist_segments(
                        stage_input.job_id, ci, json.loads(existing_segs_raw), language=lang, emit_tts=True,
                    )
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {
                        chunk_trans_field: json.dumps(cached_translated, ensure_ascii=False),
                        f"translation_failure_kind:{lang}": "",
                        f"translation_quality_flags:{lang}": "[]",
                        f"translation_needs_review:{lang}": "false",
                    })
                    prev_translated.extend(cached_translated)
                    prev_translated = prev_translated[-20:]
                    await self._blackboard.redis_client.set(context_key, json.dumps(prev_translated), ex=86400)
                    all_chunk_results.append({"chunk_index": ci, "segments": cached_translated, "language": lang})
                    continue
                if existing_segs_raw:
                    # Preserve previous/manual content before regeneration.
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {
                        f"translation_previous:{lang}": existing_segs_raw,
                        identity_field: "",
                    })

                current_lang = lang
                partial_field = f"translation_partial:{lang}"
                partial_identity = f"translation_partial_identity:{lang}"
                original = {row.index: row for row in batch.segments}
                partial: dict[int, TranslatedSegment] = {}
                if chunk_fields.get(partial_identity) == fingerprint and chunk_fields.get(partial_field):
                    try:
                        for raw in json.loads(chunk_fields[partial_field]):
                            row = TranslatedSegment(**raw)
                            if row.index in original and self._valid_result_segments([row], [original[row.index]], lang):
                                partial[row.index] = row
                    except (ValueError, TypeError):
                        partial.clear()

                async def on_partial(translated_segments: List[Any]):
                    accepted = [row for row in translated_segments if row.index in original
                                and row.index not in partial
                                and self._valid_result_segments([row], [original[row.index]], lang)]
                    if not accepted:
                        return
                    await self._persist_segments(
                        stage_input.job_id, ci, accepted, language=current_lang, emit_tts=False,
                    )
                    for row in accepted:
                        src = original[row.index]
                        partial[row.index] = TranslatedSegment(
                            row.index, src.text, row.translated, src.start, src.end, getattr(row, "tier_used", None),
                        )
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {
                        partial_identity: fingerprint,
                        partial_field: json.dumps([asdict(row) for row in partial.values()], ensure_ascii=False),
                    })
                    await self._blackboard.set_job_fields(stage_input.job_id, {
                        "translation_wait_started_at": "", "translation_provider_probes": "",
                    })

                pending = [row for row in batch.segments if row.index not in partial]
                cached_rows = list(partial.values())
                result = await service.translate_batch(
                    replace(batch, segments=pending), on_partial_success=on_partial,
                ) if pending else TranslationResult([])
                if not result.success:
                    flags = getattr(result, "quality_flags", [])
                    failure_kind = getattr(result, "failure_kind", None) or "invalid_content"
                    needs_review = bool(flags) and failure_kind == "invalid_content"
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {
                        f"translation_failure_kind:{lang}": failure_kind,
                        f"translation_quality_flags:{lang}": json.dumps(flags),
                        f"translation_needs_review:{lang}": "true" if needs_review else "false",
                    })
                    if needs_review:
                        from sever.core.quality import QualityReviewError
                        raise QualityReviewError(", ".join(flags))
                    message = f"translation_failed for lang={lang} ({failure_kind}): {result.error}"
                    delay = getattr(result, "retry_after_seconds", 0)
                    if delay or failure_kind in {"provider_authentication", "provider_configuration"}:
                        raise TranslationProviderWait(failure_kind, delay)
                    raise RuntimeError(message)

                if getattr(result, "is_degraded", False) or not self._valid_result_segments(
                    result.segments, pending, lang,
                ):
                    await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {
                        f"translation_failure_kind:{lang}": "invalid_content",
                        f"translation_quality_flags:{lang}": "[]",
                        f"translation_needs_review:{lang}": "false",
                    })
                    raise RuntimeError(f"translation_failed for lang={lang}: invalid_content in successful result")

                # Validate provider text first, then persist authoritative manual
                # edits and build every snapshot/history row from committed content.
                translated = await self._persist_segments(
                    stage_input.job_id, ci, sorted(cached_rows + result.segments, key=lambda row: row.index),
                    language=current_lang, emit_tts=True,
                )

                await self._blackboard.set_chunk_fields(stage_input.job_id, ci, {
                    chunk_trans_field: json.dumps(translated, ensure_ascii=False),
                    identity_field: fingerprint, partial_field: "", partial_identity: "",
                    f"translation_failure_kind:{lang}": "",
                    f"translation_quality_flags:{lang}": "[]",
                    f"translation_needs_review:{lang}": "false",
                })

                await self._blackboard.set_job_fields(stage_input.job_id, {
                    "translation_wait_started_at": "", "translation_provider_probes": "",
                })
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
        job_fields.update(translation_retry_at="", translation_wait_started_at="", translation_provider_probes="")
        await self._blackboard.set_job_fields(output.job_id, job_fields)
        logger.info("translate_worker: persist_done for job %s languages=%s", output.job_id, sorted(languages_done))

    async def emit_next(self, output: TranslateOutput) -> None:
        languages_emitted = set()
        workflow_mode = await self._workflow_mode(output.job_id)
        for chunk in output.chunks:
            ci = chunk["chunk_index"]
            segs = chunk["segments"]
            lang = chunk.get("language", "vi")
            if not segs and workflow_mode != "original_vocals":
                continue
            if (ci, lang) in languages_emitted:
                continue
            languages_emitted.add((ci, lang))

            if workflow_mode in {"subtitle_only", "original_vocals"}:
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
