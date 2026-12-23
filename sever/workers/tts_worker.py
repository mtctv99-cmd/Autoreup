"""TTSWorker — Tạo âm thanh (Text-to-Speech) cho từng segment.

Stage thứ 7 trong pipeline. Phạm vi SEGMENT.
"""

from __future__ import annotations

import asyncio
import json
import hashlib
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from sever.adapters_tts import TTSAdapter
from sever.config.runtime_settings import get_engine_for_voice, get_runtime_settings
from sever.config.static import get_backpressure_chunk_threshold, resolve_ffmpeg_path, resolve_ffprobe_path
from sever.core.audio_native import write_silent_mp3
from sever.core.contracts import validate_queue_item
from sever.core.enums import StageState
from sever.core.keys import inflight_key
from sever.core.revisions import lease_context
from sever.core.queue_consumer import _canonical_queue_item, _queue_stage_name
from sever.core.stage_readiness import check_stage_readiness
from sever.core.stage_worker_base import StageWorkerBase
from sever.data.db import TTSVoicesDB
from sever.services.qc_service import QCService, AudioQualityError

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
    quality_kind: str = "speech"
    quality_reason: str = ""
    source_verified: bool = False
    source_identity: str = ""
    source_file_hash: str = ""
    synthesis_settings: dict = field(default_factory=dict)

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
    fingerprint: str = ""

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

        quality_kind = segment_data.get("source_quality_kind", "speech")
        quality_reason = segment_data.get("source_quality_reason", "")
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
        current_stt = chunk_data.get("stt_fingerprint", "")
        verified_flag = segment_data.get("source_verified", segment_data.get("source_quality_verified"))
        source_verified = (verified_flag is True or verified_flag == "true") and bool(current_stt) and segment_data.get("source_quality_fingerprint") == current_stt
        intentional = quality_kind == "intentional_not_speech" and source_verified and quality_reason in {"music_only", "environment_only", "verified_no_speech"}
        text = segment_data.get(translated_field)
        if language == "zh" and translated_field not in segment_data:
            text = segment_data.get("text")
        if intentional:
            text = ""
        elif not isinstance(text, str) or not text.strip():
            raise AudioQualityError(f"tts_quality: missing or invalid translation {translated_field}")
        if language not in {"zh", "ja"} and re.search(r"[\u4e00-\u9fff]", text):
            raise AudioQualityError(f"tts_quality: unexpected Han script for language={language}")
        if language == "vi" and not intentional:
            # Backstop for digits/symbols a translator left behind: the remote
            # Vietnamese voice reads raw digit streams and glyphs badly.
            from sever.core.tts_text import normalize_vietnamese_tts_text

            text = normalize_vietnamese_tts_text(text)
            if not text.strip():
                raise AudioQualityError("tts_quality: translation became empty after TTS normalization")

        job_data = await self._blackboard.get_job_fields(job_id)

        # Multi-language voice resolution: per-channel voice matching language takes precedence
        tts_cfg = await self._resolve_tts_config(job_data, language=language)
        if not intentional and not tts_cfg.get("voice_id") and language != "vi":
            raise AudioQualityError(f"tts_quality: no voice for language={language}")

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
        from sever.core.revisions import revision_context
        revision = revision_context.get()
        suffix = f"_r{revision[2]}" if revision else ""
        if lease := lease_context.get():
            suffix += f"_{lease[1][:12]}"
        output_path = str(tts_dir / f"seg_{segment_index}_{language}{suffix}.mp3")
        
        return TTSInput(
            job_id=job_id,
            chunk_index=chunk_index,
            segment_index=segment_index,
            text=text,
            voice_id=tts_cfg.get("voice_id", ""),
            engine=tts_cfg["engine"],
            output_path=output_path,
            language=language,
            quality_kind=quality_kind,
            quality_reason=quality_reason,
            source_verified=source_verified,
            source_identity=str(segment_data.get("source_identity") or current_stt),
            source_file_hash=str(segment_data.get("source_file_hash", "")),
            synthesis_settings=await self._effective_synthesis_settings(tts_cfg),
        )

    async def _effective_synthesis_settings(self, config: dict) -> dict:
        settings = dict(config)
        settings["processing_policy"] = "provider-bytes-no-trim-speed-1-v2"
        voice = str(config.get("voice_id", ""))
        if config.get("engine") == "remote_tts":
            from sever.adapters_tts import _resolve_tts_model
            settings["request_model"] = _resolve_tts_model(voice.split(":", 2)[-1])
            settings["request_protocol"] = "openai-speech-or-gateway-v1"
            # Provider routing is read locally; credentials never enter cache metadata.
            if hasattr(self._adapter, "_resolve_generator"):
                generator, resolved = self._adapter._resolve_generator(config["engine"], voice)
                provider_id, _ = generator._parse_voice_id(resolved)
                base_url, _ = await generator._get_provider(provider_id)
                settings["provider_url"] = base_url
        elif config.get("engine") == "piper" and hasattr(self._adapter, "_resolve_generator"):
            generator, resolved = self._adapter._resolve_generator(config["engine"], voice)
            model = generator._resolve_model_path(generator._voice_name(resolved)) if hasattr(generator, "_voice_name") else generator._resolve_model_path(resolved.removeprefix("piper:"))
            settings["model_sha256"] = hashlib.sha256(Path(model).read_bytes()).hexdigest()
            model_config = Path(str(model) + ".json")
            if model_config.exists():
                settings["model_config_sha256"] = hashlib.sha256(model_config.read_bytes()).hexdigest()
        return settings

    async def _cached_output(self, inp: TTSInput) -> TTSOutput | None:
        data = await self._blackboard.get_segment_fields(inp.job_id, inp.chunk_index, inp.segment_index)
        suffix = ":" + inp.language if inp.language != "vi" else ""
        if data.get("tts_fingerprint" + suffix) != self.content_fingerprint(inp):
            return None
        path = Path(data.get("audio_path" + suffix) or "")
        if not path.is_file() or not data.get("tts_file_hash" + suffix):
            return None
        if hashlib.sha256(path.read_bytes()).hexdigest() != data["tts_file_hash" + suffix]:
            return None
        intentional = self._intentional_not_speech(inp)
        if not intentional:
            valid, _ = await self._audio_qc_service.validate_audio(str(path))
            if not valid:
                return None
        return TTSOutput(inp.job_id, inp.chunk_index, inp.segment_index, str(path),
                         audio_check_mode="intentional_not_speech" if intentional else "validated",
                         language=inp.language, fingerprint=self.content_fingerprint(inp),
                         tts_duration_ms=float(data.get("tts_duration_ms" + suffix) or 0))

    async def cache_matches(self, item: dict) -> bool:
        try:
            return await self._cached_output(await self.load_input(item)) is not None
        except (ValueError, OSError):
            return False

    @staticmethod
    def content_fingerprint(stage_input: TTSInput) -> str:
        payload = {key: getattr(stage_input, key) for key in ("text", "voice_id", "engine", "language", "quality_kind", "quality_reason", "source_verified", "source_identity", "source_file_hash", "synthesis_settings")}
        payload["schema"] = "tts-preserve-onset-v2"
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    @staticmethod
    def _intentional_not_speech(inp: TTSInput) -> bool:
        return inp.quality_kind == "intentional_not_speech" and inp.source_verified is True and inp.quality_reason in {"music_only", "environment_only", "verified_no_speech"}

    async def _intentional_output(self, inp: TTSInput) -> TTSOutput:
        await self._generate_silent_audio(inp.output_path)
        return TTSOutput(inp.job_id, inp.chunk_index, inp.segment_index, inp.output_path, audio_check_mode="intentional_not_speech", language=inp.language, fingerprint=self.content_fingerprint(inp))

    async def validate_preconditions(self, stage_input: TTSInput) -> None:
        if self._intentional_not_speech(stage_input):
            return
        if not isinstance(stage_input.text, str) or not stage_input.text.strip():
            raise AudioQualityError("tts_quality: empty or non-string speech text")
        if not stage_input.voice_id and not stage_input.engine:
            raise ValueError(f"No TTS voice available for language={stage_input.language}")

    @staticmethod
    def _preserve_raw_audio(audio_path: str) -> str:
        from sever.services.raw_audio_store import preserve_raw_audio
        return preserve_raw_audio(audio_path)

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

        await self.validate_preconditions(stage_input)
        if self._intentional_not_speech(stage_input):
            return await self._intentional_output(stage_input)

        cached = await self._cached_output(stage_input)
        if cached is not None:
            return cached

        success = await self._adapter.generate_audio(
            text=stage_input.text,
            voice_id=stage_input.voice_id,
            engine=stage_input.engine,
            output_path=stage_input.output_path,
            language=stage_input.language,
        )

        if not success:
            raise RuntimeError(f"TTS generation failed for segment {stage_input.segment_index}")

        audio_check_mode = "validated"
        trimmed = False
        self._preserve_raw_audio(stage_input.output_path)
        valid, reason = await self._audio_qc_service.validate_audio(stage_input.output_path)
        if not valid:
            raise AudioQualityError(f"TTS audio validation failed: {reason}", error_code=reason, audio_path=stage_input.output_path)

        # Preserve provider bytes before any processing; RMS cannot prove silence.
        # Gộp hệ số tốc độ về một nguồn duy nhất (final_concat), không chồng tốc độ tại TTS
        await self._apply_audio_speed(stage_input.output_path, speed=1.0)

        return TTSOutput(
            fingerprint=self.content_fingerprint(stage_input),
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
                (f"tts_fingerprint:{lang}" if lang != "vi" else "tts_fingerprint"): output.fingerprint,
                (f"tts_file_hash:{lang}" if lang != "vi" else "tts_file_hash"): hashlib.sha256(Path(output.audio_path).read_bytes()).hexdigest(),
                tts_state_field: StageState.DONE.value,
                audio_path_field: output.audio_path,
                check_mode_field: output.audio_check_mode,
                trimmed_field: str(output.trimmed).lower(),
                duration_field: str(output.tts_duration_ms),
                (f"tts_quality:{lang}" if lang != "vi" else "tts_quality"): (
                    Path(output.audio_path).with_suffix(".provenance.json").read_text(encoding="utf-8")
                    if Path(output.audio_path).with_suffix(".provenance.json").exists() else "{}"
                ),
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

        if getattr(error, "quality_state", None) in {"needs_review", "failed_quality"}:
            await super().handle_controlled_error(item, error)
            return

        # 2. Exponential backoff: wait 2^retry_count seconds (cap 60s)
        backoff = min(2 ** retry_count, 60)
        if backoff > 1:
            logger.info("tts_worker: backing off %ds for %s segment %d:%d (retry=%d)", backoff, job_id, chunk_index, segment_index, retry_count)
            await asyncio.sleep(backoff)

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

    async def _renew_batch_inflight_until_done(self, leases: dict[str, str]) -> None:
        interval = max(self._inflight_ttl // 3, 5)
        while True:
            await asyncio.sleep(interval)
            for it_id, token in leases.items():
                lease = lease_context.set((inflight_key(self.stage, it_id), token))
                try:
                    await self._inflight.renew(self.stage, it_id, self._inflight_ttl)
                except Exception:
                    pass
                finally:
                    lease_context.reset(lease)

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
        leases: dict[str, str] = {}
        for it in items:
            if await resolve_job_workflow_mode(self._blackboard, it["job_id"]) == "original_vocals":
                continue
            it_id = it.get("item_id", "unknown")
            job_id = it.get("job_id", "unknown")
            claimed_at = datetime.now(tz=timezone.utc).isoformat()
            lease_token = uuid4().hex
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
                    "lease_token": lease_token,
                },
            )
            if claimed:
                claimed_items.append(it)
                leases[it_id] = lease_token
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

        renewal_task = asyncio.create_task(self._renew_batch_inflight_until_done(leases))
        finished_item_ids: set[str] = set()

        from sever.core.revisions import revision_context, ObsoleteRevision
        original_revision_token = revision_context.set(None)
        original_lease = lease_context.set(None)

        def bind_lease(it_id):
            lease_context.set((inflight_key(self.stage, it_id), leases[it_id]))

        async def bind_revision(it):
            it_id = it.get("item_id", "unknown")
            bind_lease(it_id)
            if not await self._inflight.renew(self.stage, it_id, self._inflight_ttl):
                raise ObsoleteRevision("TTS batch item lost lease ownership")
            job_id = it["job_id"]
            expected = str(it.get("revision", "0"))
            revision_context.set((job_id, self.stage, expected))
            job = await self._blackboard.get_job_fields(job_id)
            if str(job.get("revision:" + self.stage, "0")) != expected:
                raise ObsoleteRevision("queued TTS revision obsolete")

        try:
            valid_items: list[tuple[dict, TTSInput]] = []
            for it in claimed_items:
                it_id = it.get("item_id", "unknown")
                job_id = it.get("job_id", "unknown")
                try:
                    validate_queue_item(self.stage, it)
                except Exception:
                    bind_lease(it_id)
                    await self._inflight.release(self.stage, it_id)
                    finished_item_ids.add(it_id)
                    continue

                try:
                    await bind_revision(it)
                except ObsoleteRevision:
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

            synthesis_items = []
            for it, inp in valid_items:
                try:
                    await bind_revision(it)
                except ObsoleteRevision:
                    await self._inflight.release(self.stage, it.get("item_id", "unknown"))
                    finished_item_ids.add(it.get("item_id", "unknown"))
                    continue
                cached = await self._cached_output(inp)
                if cached is not None:
                    await self._complete_single_item(it, cached, start_ts)
                    finished_item_ids.add(it.get("item_id", "unknown"))
                elif self._intentional_not_speech(inp):
                    await self._complete_single_item(it, await self._intentional_output(inp), start_ts)
                    finished_item_ids.add(it.get("item_id", "unknown"))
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

            for (it, inp), success in zip(synthesis_items, results):
                try:
                    await bind_revision(it)
                except ObsoleteRevision:
                    await self._inflight.release(self.stage, it.get("item_id", "unknown"))
                    finished_item_ids.add(it.get("item_id", "unknown"))
                    continue
                it_id = it.get("item_id", "unknown")
                finished_item_ids.add(it_id)
                if not success:
                    await self.handle_controlled_error(
                        it, RuntimeError(f"TTS generation failed for segment {inp.segment_index}")
                    )
                    continue

                try:
                    audio_check_mode = "validated"
                    trimmed = False
                    self._preserve_raw_audio(inp.output_path)
                    valid, reason = await self._audio_qc_service.validate_audio(inp.output_path)
                    if not valid:
                        raise AudioQualityError(f"TTS audio validation failed: {reason}", error_code=reason, audio_path=inp.output_path)

                    # Preserve provider bytes before any processing; RMS cannot prove silence.
                    # Gộp hệ số tốc độ về một nguồn duy nhất (final_concat), không chồng tốc độ tại TTS
                    await self._apply_audio_speed(inp.output_path, speed=1.0)
                    duration_ms = await self._measure_audio_duration_ms(inp.output_path, text=inp.text)

                    out = TTSOutput(
                        fingerprint=self.content_fingerprint(inp),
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
                        await bind_revision(it)
                        if isinstance(batch_exc, ObsoleteRevision):
                            await self._inflight.release(self.stage, it_id)
                            continue
                        await self.handle_controlled_error(it, batch_exc)
                    except Exception:
                        await self._inflight.release(self.stage, it_id)
        finally:
            revision_context.reset(original_revision_token)
            lease_context.reset(original_lease)
            renewal_task.cancel()
            try:
                await renewal_task
            except asyncio.CancelledError:
                pass
            await self._heartbeat.mark_idle(processed=True)
