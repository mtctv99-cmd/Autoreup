"""TTSWorker — Tạo âm thanh (Text-to-Speech) cho từng segment.

Stage thứ 7 trong pipeline. Phạm vi SEGMENT.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sever.adapters_tts import TTSAdapter
from sever.config.runtime_settings import get_engine_for_voice, get_runtime_settings
from sever.config.static import get_backpressure_chunk_threshold, resolve_ffmpeg_path, resolve_ffprobe_path
from sever.core.audio_native import write_silent_mp3
from sever.core.contracts import validate_queue_item
from sever.core.enums import StageState
from sever.core.queue_consumer import _canonical_queue_item, _queue_stage_name
from sever.core.stage_readiness import check_stage_readiness
from sever.core.stage_worker_base import StageWorkerBase
from sever.data.db import TTSVoicesDB
from sever.services.qc_service import QCService

logger = logging.getLogger(__name__)


@dataclass
class TTSInput:
    job_id: str
    chunk_index: int
    segment_index: int
    text: str
    voice_id: str
    engine: str
    output_path: str
    language: str = "vi"

@dataclass
class TTSOutput:
    job_id: str
    chunk_index: int
    segment_index: int
    audio_path: str
    audio_check_mode: str = "validated"
    trimmed: bool = False
    tts_duration_ms: float = 0.0
    language: str = "vi"

class TTSWorker(StageWorkerBase):
    def __init__(self, *args, adapter: TTSAdapter | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._redis: Any = kwargs.get("redis")
        self._adapter = adapter or TTSAdapter(redis=kwargs.get("redis"))
        self._audio_qc_service = QCService()

    async def _measure_audio_duration_ms(self, audio_path: str, *, text: str = "") -> float:
        """Measure exact audio duration in milliseconds using ffprobe.

        Falls back to text-length estimation (~150 ms per character) so
        a transient ffprobe failure never sets tts_duration_ms=0, which
        would permanently block overlay_chunk readiness.
        """
        ffprobe_bin = resolve_ffprobe_path()
        cmd = [
            ffprobe_bin, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            audio_path,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                raise
            duration_s = float(stdout.decode().strip())
            return duration_s * 1000.0
        except Exception as exc:
            logger.warning(
                "tts_worker: ffprobe duration measurement failed for %s: %s",
                audio_path, exc,
            )
            if text and text.strip():
                estimated = max(len(text.strip()) * 150.0, 500.0)
                logger.info("tts_worker: estimated duration %.0f ms from %d chars", estimated, len(text.strip()))
                return estimated
            return 500.0

    async def _apply_audio_speed(self, audio_path: str, speed: float = 1.0) -> None:
        if abs(speed - 1.0) < 0.001 or not Path(audio_path).exists():
            return
        ffmpeg_bin = resolve_ffmpeg_path()
        tmp_path = audio_path + f".speed{speed}.mp3"
        cmd = [
            ffmpeg_bin, "-y", "-v", "error",
            "-i", audio_path,
            "-filter:a", f"atempo={speed}",
            "-codec:a", "libmp3lame", "-qscale:a", "4",
            tmp_path,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode == 0 and Path(tmp_path).exists():
                shutil.move(tmp_path, audio_path)
            else:
                logger.warning("tts_worker: atempo speed adjustment failed: %s", stderr.decode(errors="replace"))
        except Exception as exc:
            logger.warning("tts_worker: failed to apply audio speed %s: %s", speed, exc)
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    async def _resolve_tts_config(self, job_data: dict[str, Any], language: str = "vi") -> dict[str, str]:
        # Job creators write render_profile_id; profile_id is a legacy field that
        # older jobs stored. Reading only "profile_id" made every job fall through
        # to the default voice — the channel's render profile was never consulted.
        profile_id = job_data.get("render_profile_id") or job_data.get("profile_id") or "0"
        tts_cfg = await self._adapter._get_profile_tts_config(profile_id)

        # 1. Per-channel voice matching this language:
        channel_voice = await self._target_channel_voice_for_language(job_data, language)
        if channel_voice:
            engine = await get_engine_for_voice(channel_voice)
            if engine is not None:
                return {**tts_cfg, "voice_id": channel_voice, "engine": engine}

        # 2. Job-level voice override (only if voice supports requested language)
        job_voice_id = (job_data.get("voice_id") or "").strip()
        if job_voice_id and job_voice_id != "auto":
            voice_lang = await self._get_voice_language(job_voice_id)
            if not voice_lang or voice_lang.startswith(language.lower()) or voice_lang == "multi" or (language == "vi" and voice_lang.startswith("vi")):
                engine = await get_engine_for_voice(job_voice_id)
                if engine is None:
                    logger.error("Voice %s not registered in tts_voices DB — cannot determine engine", job_voice_id)
                    raise ValueError(
                        f"Voice {job_voice_id} not registered in tts_voices DB — "
                        "cannot determine engine. Must be resolved before creating job."
                    )
                return {**tts_cfg, "voice_id": job_voice_id, "engine": engine}

        # 3. Remote voice matching language (for non-vi)
        if language != "vi":
            remote_voice = await self._find_remote_tts_voice(language)
            if remote_voice:
                return {**tts_cfg, "voice_id": remote_voice["voice_id"], "engine": "remote_tts"}
            return {**tts_cfg, "voice_id": "", "engine": ""}

        # 4. Settings defaults for vi before falling back to hardcoded default
        settings = await get_runtime_settings()
        defaults = settings.get("defaults") if isinstance(settings.get("defaults"), dict) else {}
        default_voice_id = (defaults.get("voice_id") or "").strip()
        if default_voice_id:
            engine = await get_engine_for_voice(default_voice_id) or tts_cfg["engine"]
            return {**tts_cfg, "voice_id": default_voice_id, "engine": engine}

        return tts_cfg

    async def _get_voice_language(self, voice_id: str) -> str:
        if not voice_id:
            return ""
        if voice_id.startswith("piper:"):
            return "vi"
        try:
            all_voices = await asyncio.to_thread(TTSVoicesDB.list)
            for v in all_voices:
                if v.get("voice_id") == voice_id:
                    return (v.get("language") or "").lower()
        except Exception:
            pass
        return ""

    async def _target_channel_voice_for_language(self, job_data: dict[str, Any], language: str) -> str:
        raw_targets = job_data.get("target_channels", "")
        if not raw_targets:
            return ""
        try:
            targets = json.loads(raw_targets) if isinstance(raw_targets, str) else raw_targets
            if not isinstance(targets, list):
                return ""
            from sever.workers.publish_bridge import get_upload_target
            for cid in targets:
                target = await get_upload_target(cid)
                if not target:
                    continue
                tgt_lang = (target.get("language") or "").strip().lower()
                if tgt_lang == language.lower() or (language == "vi" and tgt_lang in ("", "vi", "vi-vn")):
                    voice_id = (target.get("voice_id") or "").strip()
                    if voice_id and voice_id != "auto":
                        # Validate voice language matches requested language to prevent cross-language corruption
                        voice_lang = await self._get_voice_language(voice_id)
                        if voice_lang and not voice_lang.startswith(language.lower()) and voice_lang != "multi" and not (language == "vi" and voice_lang.startswith("vi")):
                            logger.error(
                                "tts_worker: channel %s configured for lang=%s but voice %s is lang=%s — rejecting mismatched voice!",
                                cid, language, voice_id, voice_lang,
                            )
                            continue
                        return voice_id
        except Exception:
            return ""
        return ""

    async def _first_target_channel_voice(self, job_data: dict[str, Any]) -> str:
        return await self._target_channel_voice_for_language(job_data, "vi")

    async def _find_remote_tts_voice(self, language: str) -> dict | None:
        # Remote voices are stored with provider "remote:{id}", not "remote_tts"
        all_voices = await asyncio.to_thread(TTSVoicesDB.list)
        voices = [v for v in all_voices if v.get("provider", "").startswith("remote:")]
        if not voices:
            return None
        lang_lower = language.lower()
        for v in voices:
            vl = (v.get("language") or "").lower()
            if vl.startswith(lang_lower) or vl == "multi":
                return v
        logger.warning("tts_worker: no remote voice matches requested lang=%s — triggering silent fallback", language)
        return None

    async def load_input(self, item: dict) -> TTSInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        segment_index = int(item["segment_index"])
        language = item.get("language", "vi")

        translated_field = f"translated_{language}" if language != "vi" else "translated"
        tts_state_field = f"tts_state:{language}" if language != "vi" else "tts_state"
        audio_path_field = f"audio_path:{language}" if language != "vi" else "audio_path"
        duration_field = f"tts_duration_ms:{language}" if language != "vi" else "tts_duration_ms"

        segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not segment_data:
            raise ValueError(
                f"No translated segment found for job {job_id} chunk {chunk_index} segment {segment_index}"
            )

        if translated_field in segment_data:
            text = segment_data[translated_field] or ""
        elif language == "zh":
            text = segment_data.get("text", "")
        else:
            logger.warning(
                "tts_worker: missing translated field %s for job %s chunk %d seg %d — falling back to silent audio",
                translated_field, job_id, chunk_index, segment_index
            )
            text = ""

        if language != "zh" and text and re.search(r"[\u4e00-\u9fff]", text):
            logger.warning(
                "tts_worker: segment %d:%d has Chinese characters in lang=%s (%r) — falling back to silent audio to prevent TTS failure",
                chunk_index, segment_index, language, text
            )
            text = ""

        job_data = await self._blackboard.get_job_fields(job_id)

        # Multi-language voice resolution: per-channel voice matching language takes precedence
        tts_cfg = await self._resolve_tts_config(job_data, language=language)
        if not tts_cfg.get("voice_id") and language != "vi":
            text = ""
            logger.info(
                "tts_worker: silent fallback for lang=%s (no voice)",
                language,
            )

        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            logger.warning("tts_worker: missing output_dir for job %s, using /tmp fallback", job_id)
        tts_dir = Path(output_dir) / "tts" / f"chunk_{chunk_index}" if output_dir else Path("/tmp/sever_tts") / job_id / "tts" / f"chunk_{chunk_index}"
        try:
            tts_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning(
                "tts_worker: output_dir %s not usable — falling back to /tmp",
                output_dir,
            )
            tts_dir = Path("/tmp/sever_tts") / job_id / "tts" / f"chunk_{chunk_index}"
            tts_dir.mkdir(parents=True, exist_ok=True)
        output_path = str(tts_dir / f"seg_{segment_index}_{language}.mp3")
        
        return TTSInput(
            job_id=job_id,
            chunk_index=chunk_index,
            segment_index=segment_index,
            text=text,
            voice_id=tts_cfg["voice_id"],
            engine=tts_cfg["engine"],
            output_path=output_path,
            language=language,
        )

    async def validate_preconditions(self, stage_input: TTSInput) -> None:
        if not stage_input.text.strip():
            logger.info("tts_worker: empty text for segment %d:%d lang=%s — bypassing voice check, silent fallback in execute_stage",
                        stage_input.chunk_index, stage_input.segment_index, stage_input.language)
            return
        if not stage_input.voice_id and not stage_input.engine:
            raise ValueError(f"No TTS voice available for language={stage_input.language}")

    async def _generate_silent_audio(self, output_path: str) -> None:
        try:
            await asyncio.to_thread(write_silent_mp3, output_path)
        except Exception as exc:
            raise RuntimeError(f"failed to create silent audio: {exc}") from exc
        if not Path(output_path).exists():
            raise RuntimeError("failed to create silent audio")

    @staticmethod
    def _is_effect_text(text: str) -> bool:
        """True for non-empty text that contains no real speech (beeps, music cues,
        pure punctuation/emoji). Such segments get silent audio instead of driving
        TTS into a <1KB file that fails QC (file_too_small) and exhausts retries."""
        stripped = text.strip()
        if not stripped:
            return False
        # CJK "beep" transcriptions: 滴滴 / 滴， / 哼哼 / 嗯
        if re.fullmatch(r"[滴嘀哔哼嗯啊呃哦，,。.\s…!！?？·、]*", stripped):
            return True
        # Vietnamese transliteration of effects (translated from CJK originals):
        # "Tít tít" (beep), "Hừ" (grunt), "Xì xì" (hiss), "Ầm" (boom).
        # Match only when EVERY word is an effect word — a real sentence always
        # contains a non-effect word, so it can never be misclassified.
        effect_words = {
            "tít", "tit", "hừ", "hu", "hô", "ho", "ầm", "am",
            "xì", "xi", "bíp", "bip", "beep", "boom",
        }
        words = re.findall(r"[a-zàáảãạèéẻẽẹìíỉĩịòóỏõọùúủũụýỳỷỹỵăắằẳẵặâấầẩẫậêếềểễệôốồổỗộơớờởỡợưứừửữựđ]+", stripped.lower())
        if words and all(w in effect_words for w in words):
            return True
        # No speech characters at all (punctuation/emoji only)
        if not re.search(r"[\w一-鿿]", stripped):
            return True
        return False

    async def _wait_for_overlay_capacity(self) -> None:
        """Gate both synthesis routes while their inflight renewal stays active."""
        max_q = get_backpressure_chunk_threshold()
        while getattr(self, "_running", True):
            q_len = await self._blackboard.redis_client.llen("queue:overlay_chunk")
            if q_len < max_q:
                return
            await asyncio.sleep(1.0)
        raise asyncio.CancelledError()

    async def execute_stage(self, stage_input: TTSInput) -> TTSOutput:
        await self._wait_for_overlay_capacity()

        if not stage_input.text.strip() or self._is_effect_text(stage_input.text):
            logger.info("tts_worker: empty/effect text for segment %d:%d, generating silence",
                        stage_input.chunk_index, stage_input.segment_index)
            await self._generate_silent_audio(stage_input.output_path)

            return TTSOutput(
                job_id=stage_input.job_id,
                chunk_index=stage_input.chunk_index,
                segment_index=stage_input.segment_index,
                audio_path=stage_input.output_path,
                audio_check_mode="silent_empty_text",
                tts_duration_ms=500.0,
                language=stage_input.language,
            )

        success = await self._adapter.generate_audio(
            text=stage_input.text,
            voice_id=stage_input.voice_id,
            engine=stage_input.engine,
            output_path=stage_input.output_path,
            language=stage_input.language,
        )

        if not success:
            from sever.config.static import get_allow_tts_silent_fallback
            if get_allow_tts_silent_fallback():
                logger.warning("tts_worker: TTS failed for lang=%s seg=%d — generating silent fallback audio per ALLOW_TTS_SILENT_FALLBACK", stage_input.language, stage_input.segment_index)
                await self._generate_silent_audio(stage_input.output_path)
                return TTSOutput(
                    job_id=stage_input.job_id,
                    chunk_index=stage_input.chunk_index,
                    segment_index=stage_input.segment_index,
                    audio_path=stage_input.output_path,
                    audio_check_mode="silent_fallback",
                    trimmed=False,
                    tts_duration_ms=500.0,
                    language=stage_input.language,
                )
            raise RuntimeError(f"TTS generation failed for segment {stage_input.segment_index}")

        audio_check_mode = "validated"
        trimmed = False
        valid, reason = await self._audio_qc_service.validate_audio(stage_input.output_path)
        if not valid:
            raise RuntimeError(f"TTS audio validation failed: {reason}")

        start_silence, end_silence = await self._audio_qc_service.detect_silence(stage_input.output_path)
        if start_silence + end_silence > 0.15:
            trimmed_path = stage_input.output_path.replace(".mp3", "_trimmed.mp3")
            trim_success = await self._audio_qc_service.trim_silence(
                stage_input.output_path,
                trimmed_path,
                start_silence,
                end_silence,
            )
            if trim_success and Path(trimmed_path).exists():
                shutil.move(trimmed_path, stage_input.output_path)
                valid, reason = await self._audio_qc_service.validate_audio(stage_input.output_path)
                if not valid:
                    raise RuntimeError(f"TTS audio validation failed after trim: {reason}")
                audio_check_mode = "trim_silence"
                trimmed = True

        # Gộp hệ số tốc độ về một nguồn duy nhất (final_concat), không chồng tốc độ tại TTS
        await self._apply_audio_speed(stage_input.output_path, speed=1.0)

        return TTSOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            segment_index=stage_input.segment_index,
            audio_path=stage_input.output_path,
            audio_check_mode=audio_check_mode,
            trimmed=trimmed,
            tts_duration_ms=await self._measure_audio_duration_ms(stage_input.output_path, text=stage_input.text),
            language=stage_input.language,
        )

    async def persist_done(self, output: TTSOutput) -> None:
        lang = output.language
        audio_path_field = f"audio_path:{lang}" if lang != "vi" else "audio_path"
        duration_field = f"tts_duration_ms:{lang}" if lang != "vi" else "tts_duration_ms"
        tts_state_field = f"tts_state:{lang}" if lang != "vi" else "tts_state"
        check_mode_field = f"tts_audio_check_mode:{lang}" if lang != "vi" else "tts_audio_check_mode"
        trimmed_field = f"tts_trimmed:{lang}" if lang != "vi" else "tts_trimmed"

        await self._blackboard.set_segment_fields(
            output.job_id,
            output.chunk_index,
            output.segment_index,
            {
                tts_state_field: StageState.DONE.value,
                audio_path_field: output.audio_path,
                check_mode_field: output.audio_check_mode,
                trimmed_field: str(output.trimmed).lower(),
                duration_field: str(output.tts_duration_ms),
            },
        )
        logger.info("tts_worker: segment %d:%d audio generated (%.1fms) lang=%s",
                    output.chunk_index, output.segment_index, output.tts_duration_ms, lang)

        # Defer barrier gating to emit_next() which checks readiness
        # before enqueuing overlay_chunk. persist_done must NOT set
        # RETRY_SCHEDULED here — when multiple workers process segments
        # concurrently, all can end RETRY_SCHEDULED (each sees other
        # segments still RUNNING) causing a deadlock where overlay_chunk
        # never fires and recovery keeps rolling back to translate.
        # The inflight key will expire and recovery will requeue RUNNING
        # items naturally if needed.

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        job_id = item.get("job_id", "unknown")
        chunk_index = int(item["chunk_index"])
        segment_index = int(item["segment_index"])
        
        # 1. Get current retry count
        segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        retry_count = int(segment_data.get("retry_count", 0))

        # 2. Exponential backoff: wait 2^retry_count seconds (cap 60s)
        backoff = min(2 ** retry_count, 60)
        if backoff > 1:
            logger.info("tts_worker: backing off %ds for %s segment %d:%d (retry=%d)", backoff, job_id, chunk_index, segment_index, retry_count)
            await asyncio.sleep(backoff)

        # 3. If retries exceeded and silent fallback explicitly enabled, fallback to silent audio
        from sever.config.static import get_allow_tts_silent_fallback
        if retry_count >= 5 and get_allow_tts_silent_fallback():
            logger.warning(
                "tts_worker: retry limit (5) exceeded for %s segment %d:%d. Falling back to silent audio.",
                job_id, chunk_index, segment_index,
            )

            # Wrap whole fallback so a bad output_dir (stale path in Redis) or
            # missing parent does NOT crash the worker — just fall through to
            # the base retry logic below.
            try:
                job_data = await self._blackboard.get_job_fields(job_id)
                output_dir = job_data.get("output_dir", "")
                tts_dir = Path(output_dir) / "tts" / f"chunk_{chunk_index}"
                # Safety: if output_dir points to a path whose root parent does
                # not exist (e.g. stale path from a renamed data volume), use
                # /tmp so the silent fallback still succeeds instead of
                # PermissionError-crashing the worker.
                try:
                    tts_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    logger.warning(
                        "tts_worker: output_dir %s not usable — falling back to /tmp for silent audio",
                        output_dir,
                    )
                    tts_dir = Path("/tmp/sever_fallback") / job_id / "tts" / f"chunk_{chunk_index}"
                    tts_dir.mkdir(parents=True, exist_ok=True)
                fallback_path = str(tts_dir / f"seg_{segment_index}_silent.mp3")

                await self._generate_silent_audio(fallback_path)

                output = TTSOutput(
                    job_id=job_id,
                    chunk_index=chunk_index,
                    segment_index=segment_index,
                    audio_path=fallback_path,
                    audio_check_mode="fallback_silent",
                    tts_duration_ms=500.0,
                    language=item.get("language", "vi"),
                )
                await self.persist_done(output)
                await self._mark_stage_done(item)
                await self.emit_next(output)

                item_id = item.get("item_id", "unknown")
                await self._inflight.release(self.stage, item_id)
                await self._heartbeat.mark_idle(processed=True)
                return
            except Exception as silent_error:
                logger.exception(
                    "tts_worker: silent audio fallback failed for %s segment %d:%d — "
                    "falling through to base retry logic: %s",
                    job_id, chunk_index, segment_index, silent_error,
                )
                # Fall through to base handle_controlled_error retry

        # 3. Otherwise use base retry logic
        await super().handle_controlled_error(item, error)

    async def emit_next(self, output: TTSOutput) -> None:
        lang = output.language
        readiness = await check_stage_readiness(
            self._blackboard,
            output.job_id,
            f"overlay_chunk:{lang}" if lang != "vi" else "overlay_chunk",
            chunk_index=output.chunk_index,
        )
        if not readiness.ready:
            logger.info("tts_worker: overlay_chunk barrier waiting for lang=%s: %s", lang, readiness.reason)
            return

        await self._queue_consumer.enqueue(
            "queue:overlay_chunk",
            {
                "job_id": output.job_id,
                "chunk_index": output.chunk_index,
                "item_id": f"{output.job_id}:chunk:{output.chunk_index}:{lang}",
                "language": lang,
            },
        )

    # ------------------------------------------------------------------
    # Batch Processing Support
    # ------------------------------------------------------------------

    async def _drain_batch_items(self, first_item: dict, max_batch: int = 25) -> list[dict]:
        """Drain up to (max_batch - 1) additional items from the queue."""
        items = [first_item]
        if max_batch <= 1:
            return items
        source_queue = first_item.get("_source_queue") or self.queue_name
        if not source_queue:
            return items
        redis = (
            getattr(self._queue_consumer, "_redis", None)
            or getattr(self._blackboard, "redis_client", None)
            or self._redis
        )
        if redis is None:
            return items
        try:
            needed = max_batch - 1
            raw_list = await redis.lpop(source_queue, needed)
            if raw_list:
                if isinstance(raw_list, (str, bytes)):
                    raw_list = [raw_list]
                stage = _queue_stage_name(source_queue) or self.stage
                for raw in raw_list:
                    text = raw.decode() if isinstance(raw, bytes) else raw
                    try:
                        payload = json.loads(text)
                        if isinstance(payload, dict):
                            payload["_source_queue"] = source_queue
                            items.append(_canonical_queue_item(stage, payload))
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug("tts_worker: error batch-draining from %s: %s", source_queue, exc)
        return items

    async def _renew_batch_inflight_until_done(self, item_ids: list[str]) -> None:
        interval = max(self._inflight_ttl // 3, 5)
        while True:
            await asyncio.sleep(interval)
            for it_id in item_ids:
                try:
                    await self._inflight.renew(self.stage, it_id, self._inflight_ttl)
                except Exception:
                    pass

    async def _complete_single_item(
        self,
        item: dict,
        output: TTSOutput,
        start_ts: float,
    ) -> None:
        item_id = item.get("item_id", "unknown")
        job_id = item.get("job_id", "unknown")

        await self.persist_done(output)
        await self._mark_stage_done(item)
        try:
            await self.emit_next(output)
        except Exception:
            logger.exception("downstream emit failed after completion: stage=%s item_id=%s", self.stage, item_id)
        await self._clear_error_fields(item)

        duration_ms = (time.monotonic() - start_ts) * 1000
        await self._metrics.record_stage_duration(self.stage, duration_ms)
        await self._metrics.record_stage_success(self.stage)
        await self._metrics.record_stage_latency(self.stage, duration_ms)

        await self._inflight.release(self.stage, item_id)
        await self._emit_event(event_type="stage_done", item=item)
        logger.info(
            "item done: stage=%s item_id=%s job_id=%s duration_ms=%.1f",
            self.stage, item_id, job_id, duration_ms,
        )

    async def _process_item(self, item: dict) -> None:
        """Process item with batch draining support.

        If additional items are present in the queue, drains up to 25 items
        and executes batch synthesis via TTSAdapter.generate_batch.
        If only 1 item is available, delegates to standard single-item pipeline.
        """
        from sever.config.runtime_settings import resolve_job_workflow_mode
        if await resolve_job_workflow_mode(self._blackboard, item["job_id"]) == "original_vocals":
            logger.info("tts: ignoring stale item for original_vocals job %s", item["job_id"])
            return
        batch = await self._drain_batch_items(item, max_batch=25)
        if len(batch) <= 1:
            await super()._process_item(item)
            return

        await self._process_batch(batch)

    async def _process_batch(self, items: list[dict]) -> None:
        from sever.config.runtime_settings import resolve_job_workflow_mode
        claimed_items: list[dict] = []
        for it in items:
            if await resolve_job_workflow_mode(self._blackboard, it["job_id"]) == "original_vocals":
                continue
            it_id = it.get("item_id", "unknown")
            job_id = it.get("job_id", "unknown")
            claimed_at = datetime.now(tz=timezone.utc).isoformat()
            claimed = await self._inflight.claim(
                stage=self.stage,
                item_id=it_id,
                worker_id=self.worker_id,
                ttl=self._inflight_ttl,
                payload={
                    "job_id": job_id,
                    "chunk_index": str(it.get("chunk_index", "")),
                    "segment_index": str(it.get("segment_index", "")),
                    "claimed_at": claimed_at,
                    "heartbeat_at": claimed_at,
                },
            )
            if claimed:
                claimed_items.append(it)
            else:
                logger.warning(
                    "inflight claim rejected — dropping duplicate queue item: stage=%s item_id=%s worker=%s",
                    self.stage, it_id, self.worker_id,
                )

        if not claimed_items:
            return

        start_ts = time.monotonic()
        await self._heartbeat.mark_busy(
            stage=self.stage,
            queue=self.queue_name,
            item=claimed_items[0],
            claimed_at=datetime.now(tz=timezone.utc).isoformat(),
        )

        claimed_ids = [it.get("item_id", "unknown") for it in claimed_items]
        renewal_task = asyncio.create_task(self._renew_batch_inflight_until_done(claimed_ids))
        finished_item_ids: set[str] = set()

        try:
            valid_items: list[tuple[dict, TTSInput]] = []
            for it in claimed_items:
                it_id = it.get("item_id", "unknown")
                job_id = it.get("job_id", "unknown")
                try:
                    validate_queue_item(self.stage, it)
                except Exception:
                    await self._inflight.release(self.stage, it_id)
                    finished_item_ids.add(it_id)
                    continue

                if await self._job_is_terminal(job_id):
                    await self._inflight.release(self.stage, it_id)
                    finished_item_ids.add(it_id)
                    continue

                if not await self._mark_stage_running(it):
                    await self._inflight.release(self.stage, it_id)
                    finished_item_ids.add(it_id)
                    continue

                await self._clear_queue_state(it)

                try:
                    stage_input = await self.load_input(it)
                    await self.validate_preconditions(stage_input)
                    valid_items.append((it, stage_input))
                except Exception as exc:
                    finished_item_ids.add(it_id)
                    await self.handle_controlled_error(it, exc)

            if not valid_items:
                return

            synthesis_items: list[tuple[dict, TTSInput]] = []
            for it, inp in valid_items:
                if not inp.text.strip() or self._is_effect_text(inp.text):
                    logger.info(
                        "tts_worker: empty/effect text for segment %d:%d, generating silence",
                        inp.chunk_index, inp.segment_index,
                    )
                    await self._generate_silent_audio(inp.output_path)
                    out = TTSOutput(
                        job_id=inp.job_id,
                        chunk_index=inp.chunk_index,
                        segment_index=inp.segment_index,
                        audio_path=inp.output_path,
                        audio_check_mode="silent_empty_text",
                        tts_duration_ms=500.0,
                        language=inp.language,
                    )
                    it_id = it.get("item_id", "unknown")
                    finished_item_ids.add(it_id)
                    await self._complete_single_item(it, out, start_ts)
                else:
                    synthesis_items.append((it, inp))

            if not synthesis_items:
                return

            await self._wait_for_overlay_capacity()

            # Batch synthesis via TTSAdapter
            batch_tuples = [
                (inp.text, inp.voice_id, inp.engine, inp.output_path, inp.language)
                for _, inp in synthesis_items
            ]

            results: list[bool] = []
            if hasattr(self._adapter, "generate_batch"):
                try:
                    results = await self._adapter.generate_batch(items=batch_tuples)
                except Exception as exc:
                    logger.warning("tts_worker: adapter.generate_batch error (%s), falling back", exc)
                    results = []

            if len(results) != len(synthesis_items):
                results = []
                for _, inp in synthesis_items:
                    try:
                        ok = await self._adapter.generate_audio(
                            text=inp.text,
                            voice_id=inp.voice_id,
                            engine=inp.engine,
                            output_path=inp.output_path,
                            language=inp.language,
                        )
                        results.append(bool(ok))
                    except Exception:
                        results.append(False)

            from sever.config.static import get_allow_tts_silent_fallback
            allow_silent = get_allow_tts_silent_fallback()

            for (it, inp), success in zip(synthesis_items, results):
                it_id = it.get("item_id", "unknown")
                finished_item_ids.add(it_id)
                if not success:
                    if allow_silent:
                        logger.warning(
                            "tts_worker: TTS failed for lang=%s seg=%d — generating silent fallback",
                            inp.language, inp.segment_index,
                        )
                        await self._generate_silent_audio(inp.output_path)
                        out = TTSOutput(
                            job_id=inp.job_id,
                            chunk_index=inp.chunk_index,
                            segment_index=inp.segment_index,
                            audio_path=inp.output_path,
                            audio_check_mode="silent_fallback",
                            trimmed=False,
                            tts_duration_ms=500.0,
                            language=inp.language,
                        )
                        await self._complete_single_item(it, out, start_ts)
                    else:
                        await self.handle_controlled_error(
                            it, RuntimeError(f"TTS generation failed for segment {inp.segment_index}")
                        )
                    continue

                try:
                    audio_check_mode = "validated"
                    trimmed = False
                    valid, reason = await self._audio_qc_service.validate_audio(inp.output_path)
                    if not valid:
                        raise RuntimeError(f"TTS audio validation failed: {reason}")

                    start_silence, end_silence = await self._audio_qc_service.detect_silence(inp.output_path)
                    if start_silence + end_silence > 0.15:
                        trimmed_path = inp.output_path.replace(".mp3", "_trimmed.mp3")
                        trim_success = await self._audio_qc_service.trim_silence(
                            inp.output_path,
                            trimmed_path,
                            start_silence,
                            end_silence,
                        )
                        if trim_success and Path(trimmed_path).exists():
                            shutil.move(trimmed_path, inp.output_path)
                            valid, reason = await self._audio_qc_service.validate_audio(inp.output_path)
                            if not valid:
                                raise RuntimeError(f"TTS audio validation failed after trim: {reason}")
                            audio_check_mode = "trim_silence"
                            trimmed = True

                    # Gộp hệ số tốc độ về một nguồn duy nhất (final_concat), không chồng tốc độ tại TTS
                    await self._apply_audio_speed(inp.output_path, speed=1.0)
                    duration_ms = await self._measure_audio_duration_ms(inp.output_path, text=inp.text)

                    out = TTSOutput(
                        job_id=inp.job_id,
                        chunk_index=inp.chunk_index,
                        segment_index=inp.segment_index,
                        audio_path=inp.output_path,
                        audio_check_mode=audio_check_mode,
                        trimmed=trimmed,
                        tts_duration_ms=duration_ms,
                        language=inp.language,
                    )
                    await self._complete_single_item(it, out, start_ts)
                except Exception as qc_exc:
                    await self.handle_controlled_error(it, qc_exc)

        except Exception as batch_exc:
            logger.exception("tts_worker: unhandled exception in _process_batch: %s", batch_exc)
            for it in claimed_items:
                it_id = it.get("item_id", "unknown")
                if it_id not in finished_item_ids:
                    try:
                        await self.handle_controlled_error(it, batch_exc)
                    except Exception:
                        await self._inflight.release(self.stage, it_id)
        finally:
            renewal_task.cancel()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass
            await self._heartbeat.mark_idle(processed=True)
