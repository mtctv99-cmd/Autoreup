from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from sever.config.static import get_models_dir, get_stt_device, get_tools_dir

logger = logging.getLogger(__name__)

_FUNASR_IMPORT_PATHS: tuple[Path, ...] = ()
_TOOLS_PATHS: tuple[Path, ...] = ()
_MODEL_IDS = {
    "model": "iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
    "vad_model": "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch",
    "punc_model": "iic/punc_ct-transformer_cn-en-common-vocab471067-large",
}


class STTQualityError(RuntimeError):
    quality_state = "needs_review"
    reason = "digital_silence_text_conflict"

    def __init__(self, segment_indices, attempts=2):
        self.segment_indices = list(segment_indices)
        self.attempts = attempts
        super().__init__(f"STT needs review: text on digital silence at segments {self.segment_indices} after {attempts} attempts")


@dataclass(frozen=True)
class STTResult:
    segments: List[Dict[str, Any]]
    num_segments: int


def _ensure_funasr_import_path() -> None:
    for path in _FUNASR_IMPORT_PATHS:
        if path.exists() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


def _ensure_media_tool_path() -> None:
    configured_paths = _TOOLS_PATHS or (get_tools_dir(),)
    paths = [path for path in configured_paths if path.exists()]
    current = os.environ.get("PATH", "")
    current_parts = current.split(os.pathsep) if current else []
    additions = [str(path) for path in paths if str(path) not in current_parts]
    if additions:
        os.environ["PATH"] = os.pathsep.join([*additions, *current_parts])


def _read_env_stt_device() -> str | None:
    for candidate in (
        Path("/media/reup/Data_sv4/SVRV/sever_v2/.env"),
        Path(__file__).resolve().parent.parent / ".env",
    ):
        if candidate.exists():
            try:
                for line in candidate.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("STT_DEVICE="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
            except Exception:
                pass
    return None


def _read_env_idle_timeout() -> float:
    if "STT_MODEL_IDLE_TIMEOUT" in os.environ:
        try:
            return float(os.environ["STT_MODEL_IDLE_TIMEOUT"])
        except ValueError:
            pass
    for candidate in (
        Path("/media/reup/Data_sv4/SVRV/sever_v2/.env"),
        Path(__file__).resolve().parent.parent / ".env",
    ):
        if candidate.exists():
            try:
                for line in candidate.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("STT_MODEL_IDLE_TIMEOUT="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return float(val)
            except Exception:
                pass
    return 45.0


class STTTranscriber:
    _MAX_SEGMENT_CHARS = 42
    _TARGET_SEGMENT_SECONDS = 6.0

    def __init__(self, model_root: str | None = None, device: str | None = None) -> None:
        _ensure_funasr_import_path()
        _ensure_media_tool_path()

        model_root_path = Path(model_root) if model_root else get_models_dir() / "modelscope/hub/models/iic"
        self._model_path = self._model_path_or_id(
            model_root_path,
            "speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
            _MODEL_IDS["model"],
        )
        self._vad_model_path = self._model_path_or_id(
            model_root_path,
            "speech_fsmn_vad_zh-cn-16k-common-pytorch",
            _MODEL_IDS["vad_model"],
        )
        self._punc_model_path = self._model_path_or_id(
            model_root_path,
            "punc_ct-transformer_cn-en-common-vocab471067-large",
            _MODEL_IDS["punc_model"],
        )
        if device:
            self._device = device
        else:
            env_dev = _read_env_stt_device()
            self._device = env_dev if env_dev else get_stt_device()
        self._configured_device = self._device
        self._gpu_retry_after = 0.0
        self._infer_lock = threading.Lock()
        self._torch = self._import_torch()
        self._model: Any = None
        self._last_used_at: float = 0.0
        self._stopped: bool = False
        self._idle_timeout: float = _read_env_idle_timeout()

        # Pre-load model on init so worker is immediately ready
        self._load_model()

        if self._idle_timeout > 0:
            self._cleaner_thread = threading.Thread(
                target=self._idle_cleanup_loop, daemon=True, name="stt_model_idle_cleaner"
            )
            self._cleaner_thread.start()

    def _gpu_has_headroom(self, requested: str) -> bool:
        cuda = self._torch.cuda
        if not cuda.is_available():
            return False
        device = int(requested.split(":", 1)[1]) if ":" in requested else cuda.current_device()
        free_bytes, _ = cuda.mem_get_info(device)
        # Observed STT footprint is ~2.3GiB, excluding competing encoders and
        # provider growth. Admission is conservative, not a VRAM reservation.
        return free_bytes >= 4 * 1024 ** 3

    def _load_model(self, *, allow_cpu_fallback: bool = True) -> None:
        requested = self._device
        if requested.startswith("cuda") and allow_cpu_fallback:
            try:
                admitted = self._gpu_has_headroom(requested)
            except Exception:
                admitted = False
            if not admitted:
                logger.warning("stt_adapter: insufficient GPU headroom on %s; starting on CPU", requested)
                self._gpu_retry_after = time.monotonic() + 300.0
                self._device = "cpu"
        from funasr import AutoModel  # type: ignore

        try:
            self._model = AutoModel(
                model=str(self._model_path),
                vad_model=str(self._vad_model_path),
                punc_model=str(self._punc_model_path),
                device=self._device,
                trust_remote_code=True,
                disable_update=True,
            )
        except Exception as exc:
            if self._device != "cpu" and allow_cpu_fallback:
                logger.warning(
                    "stt_adapter: failed to load STT model on device %s (%s) — falling back to CPU",
                    self._device,
                    exc,
                )
                self._gpu_retry_after = time.monotonic() + 300.0
                self._device = "cpu"
                self._model = AutoModel(
                    model=str(self._model_path),
                    vad_model=str(self._vad_model_path),
                    punc_model=str(self._punc_model_path),
                    device="cpu",
                    trust_remote_code=True,
                    disable_update=True,
                )
            else:
                raise
        self._last_used_at = time.time()

    def _unload_model(self) -> None:
        if self._model is not None:
            logger.info(
                "stt_adapter: model idle for >=%.1fs — unloading from %s to free memory",
                self._idle_timeout,
                self._device,
            )
            del self._model
            self._model = None
            import gc

            gc.collect()
            if self._torch is not None and getattr(self._torch, "cuda", None) is not None:
                if self._torch.cuda.is_available():
                    self._torch.cuda.empty_cache()

    def _idle_cleanup_loop(self) -> None:
        check_interval = max(0.02, min(2.0, self._idle_timeout / 2.0)) if self._idle_timeout > 0 else 2.0
        while not self._stopped:
            time.sleep(check_interval)
            if self._stopped:
                break
            with self._infer_lock:
                if self._model is not None and self._idle_timeout > 0:
                    if time.time() - self._last_used_at >= self._idle_timeout:
                        self._unload_model()

    def _get_model(self) -> Any:
        if getattr(self, "_model", None) is None:
            logger.info("stt_adapter: reloading STT model on %s...", getattr(self, "_device", "cpu"))
            self._load_model()
        self._last_used_at = time.time()
        return self._model

    @property
    def model(self) -> Any:
        return self._get_model()

    @model.setter
    def model(self, value: Any) -> None:
        self._model = value
        self._last_used_at = time.time()

    def unload_now(self) -> None:
        """Explicitly unload the model immediately to release VRAM/RAM."""
        with self._infer_lock:
            self._unload_model()

    def close(self) -> None:
        self._stopped = True
        self.unload_now()

    def __del__(self) -> None:
        self._stopped = True

    def transcribe_chunk(self, audio_path: str) -> List[Dict[str, Any]]:
        result = self._generate(Path(audio_path))
        return self._parse_result(result)

    def _maybe_restore_gpu(self) -> None:
        """Retry the requested GPU only when a cooldown and memory headroom permit.

        Called under the inference lock. CPU remains usable if probing/loading
        fails; provider allocation is never modified.
        """
        requested = getattr(self, "_configured_device", getattr(self, "_device", "cpu"))
        if getattr(self, "_device", "cpu") != "cpu" or not requested.startswith("cuda"):
            return
        if time.monotonic() < getattr(self, "_gpu_retry_after", 0.0):
            return
        self._gpu_retry_after = time.monotonic() + 300.0
        try:
            if not self._gpu_has_headroom(requested):
                return
            cpu_model = self._model
            self._model = None
            self._device = requested
            try:
                self._load_model(allow_cpu_fallback=False)
            except Exception:
                self._model = cpu_model
                raise
            if self._device == requested:
                logger.info("stt_adapter: restored configured device %s", requested)
        except Exception:
            self._device = "cpu"
            # Drop failed constructor temporaries before a later admission probe.
            import gc
            gc.collect()
            try:
                self._torch.cuda.empty_cache()
            except Exception:
                pass
            logger.warning("stt_adapter: GPU recovery failed; retaining CPU", exc_info=True)

    def _generate(self, audio_path: Path) -> Any:
        with self._infer_lock:
            self._maybe_restore_gpu()
            active_model = self._get_model()
            try:
                if self._torch is not None:
                    try:
                        with self._torch.inference_mode():
                            return active_model.generate(
                                input=str(audio_path),
                                batch_size=1,
                                sentence_timestamp=True,
                                return_raw_text=True,
                                max_single_segment_time=15000,
                                vad_tail_silence=250,
                            )
                    except Exception as ctx_exc:
                        err_str = str(ctx_exc).lower()
                        if self._device != "cpu" and any(k in err_str for k in ("cuda", "device-side", "out of memory", "invalid device")):
                            raise ctx_exc
                        logger.debug("stt_adapter: torch inference context failed", exc_info=True)
                return active_model.generate(
                    input=str(audio_path),
                    batch_size=1,
                    sentence_timestamp=True,
                    return_raw_text=True,
                    max_single_segment_time=15000,
                    vad_tail_silence=250,
                )
            except Exception as exc:
                err_str = str(exc).lower()
                if self._device != "cpu" and any(k in err_str for k in ("cuda", "device-side", "out of memory", "invalid device")):
                    logger.warning(
                        "stt_adapter: CUDA inference error on %s (%s) — falling back to CPU",
                        self._device,
                        exc,
                    )
                    self._gpu_retry_after = time.monotonic() + 300.0
                    self._device = "cpu"
                    self._unload_model()
                    fallback_model = self._get_model()
                    if self._torch is not None:
                        try:
                            with self._torch.inference_mode():
                                return fallback_model.generate(
                                    input=str(audio_path),
                                    batch_size=1,
                                    sentence_timestamp=True,
                                    return_raw_text=True,
                                    max_single_segment_time=15000,
                                    vad_tail_silence=250,
                                )
                        except Exception:
                            pass
                    return fallback_model.generate(
                        input=str(audio_path),
                        batch_size=1,
                        sentence_timestamp=True,
                        return_raw_text=True,
                        max_single_segment_time=15000,
                        vad_tail_silence=250,
                    )
                raise
            finally:
                self._last_used_at = time.time()

    def _parse_result(self, result: Any) -> List[Dict[str, Any]]:
        if result is None:
            return []
        if isinstance(result, list):
            items = [item for item in result if isinstance(item, dict)]
        elif isinstance(result, dict):
            items = [result]
        else:
            text = str(result).strip()
            return [{
                "text": text,
                "src_text": text,
                "start": 0.0,
                "end": 0.0,
                "duration": 0.0,
                "start_ms": 0.0,
                "end_ms": 0.0,
                "duration_ms": 0.0,
                "t_start": 0.0,
                "t_end": 0.0,
            }] if text else []

        segments: List[Dict[str, Any]] = []
        for entry in items:
            sentence_info = entry.get("sentence_info") or []
            if isinstance(sentence_info, list) and sentence_info:
                self._append_sentence_segments(segments, sentence_info)
                continue
            text = str(entry.get("text") or "").strip()
            if text:
                segments.append({
                    "text": text,
                    "src_text": text,
                    "start": 0.0,
                    "end": 0.0,
                    "duration": 0.0,
                    "start_ms": 0.0,
                    "end_ms": 0.0,
                    "duration_ms": 0.0,
                    "t_start": 0.0,
                    "t_end": 0.0,
                })
        return segments

    def _append_sentence_segments(self, segments: List[Dict[str, Any]], sentence_info: list[Any]) -> None:
        for sentence in sentence_info:
            if not isinstance(sentence, dict):
                continue
            text = str(sentence.get("text") or "").strip()
            if not text:
                continue
            timestamps = self._normalize_timestamps(sentence.get("timestamp") or [])
            timestamp_segments = self._segments_from_token_timestamps(text, timestamps)
            if timestamp_segments is not None:
                segments.extend(timestamp_segments)
                continue

            start_ms = sentence.get("start_ms") or sentence.get("start")
            end_ms = sentence.get("end_ms") or sentence.get("end")
            if timestamps:
                start_ms = timestamps[0][0]
                end_ms = timestamps[-1][1]

            segments.append(self._create_segment(text, start_ms, end_ms, token_timestamps=list(timestamps)))

    def _normalize_timestamps(self, timestamps: list[Any]) -> list[tuple[float, float]]:
        normalized: list[tuple[float, float]] = []
        for item in timestamps:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            try:
                start_ms = float(item[0])
                end_ms = float(item[-1])
            except (TypeError, ValueError):
                continue
            if end_ms > start_ms:
                normalized.append((start_ms, end_ms))
        return normalized

    def _segments_from_token_timestamps(self, text: str, timestamps: list[tuple[float, float]]) -> List[Dict[str, Any]] | None:
        speech_chars = [char for char in text if not self._is_timestampless_punctuation(char)]
        if not timestamps or len(timestamps) != len(speech_chars):
            return None

        groups: list[tuple[str, float, float, list[tuple[float, float]]]] = []
        timestamp_index = 0
        current_text = ""
        current_start = 0.0
        current_end = 0.0
        current_token_ts: list[tuple[float, float]] = []
        punctuation_marks = "。！？.!?，,；;：:、"
        for char in text:
            if self._is_timestampless_punctuation(char):
                if current_text:
                    current_text += char
                    if char in punctuation_marks:
                        groups.append((current_text, current_start, current_end, current_token_ts))
                        current_text = ""
                        current_start = 0.0
                        current_end = 0.0
                        current_token_ts = []
                elif groups:
                    previous_text, previous_start, previous_end, previous_token_ts = groups[-1]
                    groups[-1] = (previous_text + char, previous_start, previous_end, previous_token_ts)
                continue

            start_ms, end_ms = timestamps[timestamp_index]
            timestamp_index += 1
            gap_ms = start_ms - current_end if current_text else 0.0
            elapsed_ms = end_ms - current_start if current_text else 0.0
            if current_text and (
                gap_ms > 250
                or elapsed_ms > self._TARGET_SEGMENT_SECONDS * 1000.0
                or len(current_text) >= self._MAX_SEGMENT_CHARS
            ):
                groups.append((current_text, current_start, current_end, current_token_ts))
                current_text = char
                current_start = start_ms
                current_token_ts = [(start_ms, end_ms)]
            else:
                if not current_text:
                    current_start = start_ms
                current_text += char
                current_token_ts.append((start_ms, end_ms))
            current_end = end_ms

        if current_text:
            groups.append((current_text, current_start, current_end, current_token_ts))
        return [
            self._create_segment(group_text, group_start, group_end, token_timestamps=group_token_ts)
            for group_text, group_start, group_end, group_token_ts in groups
        ]

    @staticmethod
    def _is_timestampless_punctuation(char: str) -> bool:
        return char in "，。！？,.!?；;：:、"

    def _create_segment(self, text: str, start_ms: Any, end_ms: Any, token_timestamps: list[tuple[float, float]] | None = None) -> Dict[str, Any]:
        try:
            start_ms_float = float(start_ms) if start_ms is not None else 0.0
            end_ms_float = float(end_ms) if end_ms is not None else start_ms_float + 1000.0
        except (TypeError, ValueError):
            start_ms_float = 0.0
            end_ms_float = 1000.0

        end_ms_float = max(end_ms_float, start_ms_float)
        start = round(start_ms_float / 1000.0, 3)
        end = round(end_ms_float / 1000.0, 3)
        duration_ms = max(0.0, end_ms_float - start_ms_float)
        duration = max(0.0, round(end - start, 3))
        return {
            "text": text,
            "src_text": text,
            "start": start,
            "end": end,
            "duration": duration,
            "start_ms": start_ms_float,
            "end_ms": end_ms_float,
            "duration_ms": duration_ms,
            "t_start": start,
            "t_end": end,
            "token_timestamps": list(token_timestamps) if token_timestamps else [],
        }

    def _model_path_or_id(self, model_root: Path, dirname: str, model_id: str) -> str:
        path = model_root / dirname
        return str(path) if path.exists() else model_id

    def _seconds(self, value: Any, fallback: float = 0.0) -> float:
        try:
            return round(float(value) / 1000.0, 3)
        except (TypeError, ValueError):
            return fallback

    def _import_torch(self) -> Any | None:
        try:
            import torch  # type: ignore
            return torch
        except ImportError:
            return None


_TRANSCRIBER_LOCK = threading.Lock()
_TRANSCRIBER: Optional[STTTranscriber] = None


def get_stt_transcriber() -> STTTranscriber:
    global _TRANSCRIBER
    if _TRANSCRIBER is not None:
        return _TRANSCRIBER
    with _TRANSCRIBER_LOCK:
        if _TRANSCRIBER is None:
            _TRANSCRIBER = STTTranscriber()
        return _TRANSCRIBER


class STTAdapter:
    _FILLER_TEXTS = frozenset({"啊", "啊，", "啊。", "嗯", "嗯，", "嗯。", "呃", "呃，", "呃。", "哦", "哦，", "哦。"})
    _SILENCE_THRESH_OFFSET_DB = 16
    _MIN_SILENCE_MS = 180
    _SHORT_FILLER_MAX_DURATION = 0.8
    _SHORT_TEXT_LONG_SEGMENT_CHARS = 4
    _SHORT_TEXT_LONG_SEGMENT_SECONDS = 3.0
    _SHORT_TEXT_ISLAND_MIN_GAP_MS = 1500
    # Merge fragmented short segments back together so TTS gets natural phrases
    # instead of single-character snippets. A neighbour is merged only when the
    # silence gap is small and the combined phrase stays within target limits.
    # 600ms (was 250) keeps the fragment/char/duration guards but stops the
    # recogniser's sub-word pieces from becoming separate TTS lines.
    _MERGE_MAX_GAP_MS = 600
    _MERGE_TARGET_SECONDS = 4.5
    _MERGE_MIN_SECONDS = 1.2
    _MERGE_MAX_CHARS = 24
    _MERGE_SHORT_DURATION = 0.8
    _MERGE_SHORT_CHARS = 3
    # Constant shift for every segment boundary so speech lines up with the
    # burned-in source subtitles. 0 disables the shift.
    _START_OFFSET_MS = 0

    async def transcribe_chunk(self, audio_path: str) -> STTResult:
        transcriber = get_stt_transcriber()
        for attempt in range(2):
            segments = await asyncio.to_thread(transcriber.transcribe_chunk, audio_path)
            conflicts = self._digital_silence_conflicts(segments, audio_path)
            if not conflicts:
                break
            if attempt == 1:
                raise STTQualityError(conflicts)
        segments = self._refine_segments(segments)
        segments = self._split_long_segments(segments)
        segments = self._split_segments_by_silence(segments, audio_path)
        segments = self._clean_segments_with_audio(segments, audio_path)
        segments.sort(key=lambda s: s.get("start", 0))
        segments = self._merge_fragmented_segments(segments)
        segments = self._apply_start_offset(segments)
        return STTResult(segments=segments, num_segments=len(segments))

    @staticmethod
    def _digital_silence_conflicts(segments, audio_path):
        # Exact zero samples are strong evidence; low RMS/VAD alone is not.
        from pydub import AudioSegment
        audio = AudioSegment.from_file(audio_path)
        conflicts = []
        for index, seg in enumerate(segments):
            if not str(seg.get("text") or seg.get("src_text") or "").strip():
                continue
            start = max(0, int(float(seg.get("start", 0)) * 1000))
            end = min(len(audio), int(float(seg.get("end", 0)) * 1000))
            window = audio[start:end]
            if end > start and window.max == 0:
                conflicts.append(index)
        return conflicts

    def _split_segments_by_silence(
        self, segments: List[Dict[str, Any]], audio_path: str, min_silence_ms: int = 300
    ) -> List[Dict[str, Any]]:
        from pydub import AudioSegment
        from pydub.silence import detect_silence

        try:
            audio = AudioSegment.from_file(audio_path)
        except Exception:
            return segments

        silence_thresh = audio.dBFS - self._SILENCE_THRESH_OFFSET_DB if audio.dBFS != float("-inf") else -50
        result: List[Dict[str, Any]] = []

        for seg in segments:
            start_ms = max(0, int(float(seg.get("start_ms") or seg.get("start", 0.0) * 1000.0)))
            end_ms = min(len(audio), max(start_ms, int(float(seg.get("end_ms") or seg.get("end", 0.0) * 1000.0))))
            token_ts = seg.get("token_timestamps") or []
            text = str(seg.get("text") or seg.get("src_text") or "").strip()

            if end_ms - start_ms < min_silence_ms + 400 or not token_ts or not text:
                result.append(seg)
                continue

            seg_audio = audio[start_ms:end_ms]
            silences = detect_silence(seg_audio, min_silence_len=min_silence_ms, silence_thresh=silence_thresh)
            internal_silences = [s for s in silences if s[0] >= 200 and s[1] <= (end_ms - start_ms) - 200]

            if not internal_silences:
                result.append(seg)
                continue

            # Split segment iteratively at internal silence gaps
            curr_list = [seg]
            for rel_s, rel_e in internal_silences:
                abs_s = start_ms + rel_s
                abs_e = start_ms + rel_e
                mid = (abs_s + abs_e) / 2.0
                new_list: List[Dict[str, Any]] = []
                for item in curr_list:
                    item_toks = item.get("token_timestamps") or []
                    item_txt = str(item.get("text") or "").strip()
                    item_s = float(item.get("start_ms", 0.0))
                    item_e = float(item.get("end_ms", 0.0))
                    if item_s < abs_s and item_e > abs_e and len(item_toks) >= 2:
                        before_toks = [t for t in item_toks if (t[0] + t[1]) / 2.0 < mid]
                        after_toks = [t for t in item_toks if (t[0] + t[1]) / 2.0 >= mid]
                        if before_toks and after_toks:
                            split_idx = len(before_toks)
                            sp_count = 0
                            ch_idx = len(item_txt)
                            for ci, ch in enumerate(item_txt):
                                if not STTTranscriber._is_timestampless_punctuation(ch):
                                    if sp_count == split_idx:
                                        ch_idx = ci
                                        break
                                    sp_count += 1
                            t1 = item_txt[:ch_idx].strip()
                            t2 = item_txt[ch_idx:].strip()
                            if t1 and t2:
                                new_list.append({
                                    "text": t1,
                                    "src_text": t1,
                                    "start": round(before_toks[0][0] / 1000.0, 3),
                                    "end": round(before_toks[-1][1] / 1000.0, 3),
                                    "start_ms": before_toks[0][0],
                                    "end_ms": before_toks[-1][1],
                                    "duration": round((before_toks[-1][1] - before_toks[0][0]) / 1000.0, 3),
                                    "duration_ms": before_toks[-1][1] - before_toks[0][0],
                                    "token_timestamps": before_toks,
                                })
                                new_list.append({
                                    "text": t2,
                                    "src_text": t2,
                                    "start": round(after_toks[0][0] / 1000.0, 3),
                                    "end": round(after_toks[-1][1] / 1000.0, 3),
                                    "start_ms": after_toks[0][0],
                                    "end_ms": after_toks[-1][1],
                                    "duration": round((after_toks[-1][1] - after_toks[0][0]) / 1000.0, 3),
                                    "duration_ms": after_toks[-1][1] - after_toks[0][0],
                                    "token_timestamps": after_toks,
                                })
                                continue
                    new_list.append(item)
                curr_list = new_list
            result.extend(curr_list)

        return result

    def _merge_fragmented_segments(self, segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Glue back over-fragmented neighbours into natural phrases.

        FunASR + VAD often emits one segment per character on punchy Chinese
        dialogue (e.g. "谢" / "谢" / "杀"). Each fragment becomes a separate,
        choppy TTS line. We merge a segment into the previous one when the
        silence gap between them is small and the combined phrase stays within
        target duration/character limits. A merge is only forced when at least
        one side is itself a tiny fragment, so already well-formed sentences are
        left untouched. Never merge across strong sentence-ending punctuation.
        """
        if len(segments) < 2:
            return segments

        # Strong sentence stops stay hard; comma-like marks are soft boundaries
        # so a 80-300ms fragment never becomes its own TTS line.
        hard_punctuation = frozenset("。！？.!?")
        merged: List[Dict[str, Any]] = [dict(segments[0])]
        for seg in segments[1:]:
            prev = merged[-1]
            prev_text = str(prev.get("text") or "").strip()
            seg_text = str(seg.get("text") or "").strip()
            gap_ms = float(seg.get("start_ms", 0.0)) - float(prev.get("end_ms", 0.0))
            combined_chars = len(prev_text) + len(seg_text)
            combined_secs = float(seg.get("end", 0.0)) - float(prev.get("start", 0.0))

            if prev_text and prev_text[-1] in hard_punctuation:
                merged.append(dict(seg))
                continue

            prev_is_fragment = (
                float(prev.get("duration") or 0.0) <= self._MERGE_SHORT_DURATION
                or len(prev_text) <= self._MERGE_SHORT_CHARS
            )
            seg_is_fragment = (
                float(seg.get("duration") or 0.0) <= self._MERGE_SHORT_DURATION
                or len(seg_text) <= self._MERGE_SHORT_CHARS
            )

            prev_too_short = float(prev.get("duration") or 0.0) < self._MERGE_MIN_SECONDS
            seg_too_short = float(seg.get("duration") or 0.0) < self._MERGE_MIN_SECONDS
            if (
                prev_text
                and seg_text
                and (prev_is_fragment or seg_is_fragment or prev_too_short or seg_too_short)
                and 0.0 <= gap_ms <= self._merge_gap_limit_ms()
                and combined_chars <= self._MERGE_MAX_CHARS
                and combined_secs <= self._MERGE_TARGET_SECONDS
            ):
                merged[-1] = self._join_segments(prev, seg)
            else:
                merged.append(dict(seg))
        return merged

    def _merge_gap_limit_ms(self) -> float:
        """Merge gap ceiling, overridable without a code deploy."""
        raw = os.getenv("SEVER_SEGMENT_MERGE_MAX_GAP_MS", "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                logger.warning("Invalid SEVER_SEGMENT_MERGE_MAX_GAP_MS=%r; using %s", raw, self._MERGE_MAX_GAP_MS)
        return float(self._MERGE_MAX_GAP_MS)

    def _start_offset_ms(self) -> float:
        """Boundary shift toward the burned-in subtitles, in milliseconds."""
        raw = os.getenv("SEVER_SEGMENT_START_OFFSET_MS", "").strip()
        if raw:
            try:
                return float(raw)
            except ValueError:
                logger.warning("Invalid SEVER_SEGMENT_START_OFFSET_MS=%r; using %s", raw, self._START_OFFSET_MS)
        return float(self._START_OFFSET_MS)

    def _apply_start_offset(self, segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Shift every boundary by the same constant; 0 leaves segments untouched."""
        offset_ms = self._start_offset_ms()
        if not offset_ms:
            return segments
        offset_s = offset_ms / 1000.0
        shifted: List[Dict[str, Any]] = []
        for seg in segments:
            out = dict(seg)
            start = max(0.0, float(out.get("start", 0.0)) + offset_s)
            end = max(start + 0.05, float(out.get("end", start)) + offset_s)
            out.update(
                {
                    "start": start,
                    "end": end,
                    "start_ms": start * 1000.0,
                    "end_ms": end * 1000.0,
                    "duration": round(end - start, 3),
                    "duration_ms": round((end - start) * 1000.0, 1),
                    "t_start": start,
                    "t_end": end,
                }
            )
            shifted.append(out)
        return shifted

    def _join_segments(self, prev: Dict[str, Any], seg: Dict[str, Any]) -> Dict[str, Any]:
        prev_text = str(prev.get("text") or "").strip()
        seg_text = str(seg.get("text") or "").strip()
        joined_text = (prev_text + seg_text).strip()
        joined = dict(prev)
        joined["text"] = joined_text
        joined["src_text"] = joined_text
        prev_tokens = list(prev.get("token_timestamps") or [])
        seg_tokens = list(seg.get("token_timestamps") or [])
        joined["token_timestamps"] = prev_tokens + seg_tokens
        self._set_segment_end(joined, float(seg.get("end", prev.get("end", 0.0))))
        return joined

    def _clean_segments_with_audio(self, segments: List[Dict[str, Any]], audio_path: str) -> List[Dict[str, Any]]:
        from pydub import AudioSegment
        from pydub.silence import detect_nonsilent

        try:
            audio = AudioSegment.from_file(audio_path)
        except Exception:
            logger.debug("stt_adapter: audio cleanup skipped", exc_info=True)
            return segments

        silence_thresh = audio.dBFS - self._SILENCE_THRESH_OFFSET_DB if audio.dBFS != float("-inf") else -50
        cleaned: List[Dict[str, Any]] = []
        for seg in segments:
            text = str(seg.get("text") or seg.get("src_text") or "").strip()
            if not text:
                continue
            seg["text"] = text
            seg["src_text"] = text
            if self._is_low_energy_filler(seg, audio):
                continue
            split_segments = self._split_short_text_by_audio_islands(seg, audio, silence_thresh, detect_nonsilent)
            if split_segments is not None:
                cleaned.extend(split_segments)
                continue
            cleaned.append(self._trim_segment_to_audio(seg, audio, silence_thresh, detect_nonsilent) or seg)
        return cleaned

    def _is_low_energy_filler(self, seg: Dict[str, Any], audio: Any) -> bool:
        text = str(seg.get("text") or seg.get("src_text") or "").strip()
        duration = float(seg.get("duration") or 0.0)
        if text not in self._FILLER_TEXTS or duration > self._SHORT_FILLER_MAX_DURATION:
            return False
        start_ms = max(0, int(float(seg.get("start_ms") or seg.get("start", 0.0) * 1000.0)))
        end_ms = max(start_ms, int(float(seg.get("end_ms") or seg.get("end", 0.0) * 1000.0)))
        return audio[start_ms:end_ms].max == 0

    def _trim_segment_to_audio(self, seg: Dict[str, Any], audio: Any, silence_thresh: float, detect_nonsilent: Any) -> Dict[str, Any] | None:
        start_ms = max(0, int(float(seg.get("start_ms") or seg.get("start", 0.0) * 1000.0)))
        end_ms = min(len(audio), max(start_ms, int(float(seg.get("end_ms") or seg.get("end", 0.0) * 1000.0))))
        if end_ms <= start_ms:
            return None
        nonsilent = detect_nonsilent(
            audio[start_ms:end_ms],
            min_silence_len=self._MIN_SILENCE_MS,
            silence_thresh=silence_thresh,
        )
        if not nonsilent:
            return None
        first_start = start_ms + nonsilent[0][0]
        last_end = start_ms + nonsilent[-1][1]
        trimmed = dict(seg)
        self._set_segment_start(trimmed, first_start / 1000.0)
        self._set_segment_end(trimmed, last_end / 1000.0)

        # Re-align text using token timestamps if available
        token_ts = seg.get("token_timestamps")
        if token_ts:
            trimmed = self._trim_text_by_token_timestamps(
                trimmed, token_ts, float(first_start), float(last_end)
            )

        return trimmed if trimmed.get("end", 0.0) > trimmed.get("start", 0.0) else None

    def _trim_text_by_token_timestamps(
        self,
        seg: Dict[str, Any],
        token_ts: list[tuple[float, float]],
        new_start_ms: float,
        new_end_ms: float,
    ) -> Dict[str, Any]:
        """Trim text and token_timestamps to only include tokens within the trimmed window.

        A token is considered within the window if its time range overlaps with
        [new_start_ms, new_end_ms].
        """
        text = seg.get("text", "") or seg.get("src_text", "")

        # Find which tokens fall within the trimmed window (+150ms buffer to preserve trailing soft phonemes)
        padded_start_ms = max(0.0, new_start_ms - 150.0)
        padded_end_ms = new_end_ms + 150.0
        kept_token_indices: list[int] = []
        for i, (ts_start, ts_end) in enumerate(token_ts):
            # Token overlaps with trimmed window
            if ts_end >= padded_start_ms and ts_start <= padded_end_ms:
                kept_token_indices.append(i)

        if not kept_token_indices:
            # No tokens in window - clear text since no speech content remains
            seg["token_timestamps"] = []
            seg["text"] = ""
            seg["src_text"] = ""
            return seg

        # Build character mapping to determine which chars to keep
        # Each speech char corresponds to one token; punctuation attaches to preceding speech char
        kept_chars: list[str] = []
        token_idx = 0
        kept_set = set(kept_token_indices)

        for char in text:
            if STTTranscriber._is_timestampless_punctuation(char):
                # Punctuation stays with the preceding speech char
                preceding_token = token_idx - 1 if token_idx > 0 else -1
                if preceding_token in kept_set:
                    kept_chars.append(char)
            else:
                if token_idx in kept_set:
                    kept_chars.append(char)
                token_idx += 1

        new_text = "".join(kept_chars).strip()
        new_token_ts = [token_ts[i] for i in kept_token_indices]

        seg["text"] = new_text
        seg["src_text"] = new_text
        seg["token_timestamps"] = new_token_ts
        return seg

    def _split_short_text_by_audio_islands(
        self,
        seg: Dict[str, Any],
        audio: Any,
        silence_thresh: float,
        detect_nonsilent: Any,
    ) -> List[Dict[str, Any]] | None:
        text = str(seg.get("text") or seg.get("src_text") or "").strip()
        duration = float(seg.get("duration") or 0.0)
        if len(text) > self._SHORT_TEXT_LONG_SEGMENT_CHARS or duration < self._SHORT_TEXT_LONG_SEGMENT_SECONDS:
            return None
        start_ms = max(0, int(float(seg.get("start_ms") or seg.get("start", 0.0) * 1000.0)))
        end_ms = min(len(audio), max(start_ms, int(float(seg.get("end_ms") or seg.get("end", 0.0) * 1000.0))))
        if end_ms <= start_ms:
            return None
        islands = detect_nonsilent(
            audio[start_ms:end_ms],
            min_silence_len=self._MIN_SILENCE_MS,
            silence_thresh=silence_thresh,
        )
        if len(islands) < 2:
            return None
        if any(islands[index + 1][0] - islands[index][1] < self._SHORT_TEXT_ISLAND_MIN_GAP_MS for index in range(len(islands) - 1)):
            return None
        token_ts = seg.get("token_timestamps") or []
        # Without an exact character/token mapping, retain the original segment.
        if not token_ts:
            return None
        split_segments: List[Dict[str, Any]] = []
        assigned = set()
        for island_start, island_end in islands:
            lo, hi = start_ms + island_start, start_ms + island_end
            selected = [i for i, (ts, te) in enumerate(token_ts)
                        if i not in assigned and ts < hi and te > lo]
            if not selected:
                continue
            # Use disjoint token ranges; timestamp trim has padding and can duplicate tokens.
            chars = []
            ti = 0
            selected_set = set(selected)
            for char in text:
                if char in "，。！？、；：,.!?;: \t\n":
                    if ti - 1 in selected_set:
                        chars.append(char)
                else:
                    if ti in selected_set:
                        chars.append(char)
                    ti += 1
            if ti != len(token_ts):
                return None
            sub_seg = dict(seg)
            sub_seg["text"] = sub_seg["src_text"] = "".join(chars).strip()
            sub_seg["token_timestamps"] = [token_ts[i] for i in selected]
            if not (sub_seg.get("text") or "").strip():
                return None
            assigned.update(selected)
            self._set_segment_start(sub_seg, min(lo, token_ts[selected[0]][0]) / 1000.0)
            self._set_segment_end(sub_seg, max(hi, token_ts[selected[-1]][1]) / 1000.0)
            split_segments.append(sub_seg)
        if len(assigned) != len(token_ts):
            return None
        return split_segments or None

    def _fill_segment_gaps(self, segments: List[Dict[str, Any]], audio_path: str) -> List[Dict[str, Any]]:
        """Make segments contiguous by splitting gaps at midpoint.

        VAD returns only speech portions. Gaps between speech are split evenly:
        the first half goes to the preceding segment, second half to the next.
        This ensures video_clip covers the full timeline while distributing
        gap content proportionally.
        """
        if not segments:
            return segments

        segments.sort(key=lambda s: s.get("start", 0))
        total_duration = self._wav_duration(audio_path)

        first = segments[0]
        if first.get("start", 0) > 0.01:
            self._set_segment_start(first, 0.0)

        for i in range(len(segments) - 1):
            curr_end = segments[i].get("end", 0)
            next_start = segments[i + 1].get("start", 0)
            midpoint = round((curr_end + next_start) / 2.0, 3)
            self._set_segment_end(segments[i], midpoint)
            self._set_segment_start(segments[i + 1], midpoint)

        if total_duration > 0 and segments:
            last = segments[-1]
            if total_duration > last.get("end", 0) + 0.01:
                self._set_segment_end(last, total_duration)

        return segments

    @staticmethod
    def _set_segment_end(seg: Dict[str, Any], new_end: float) -> None:
        seg["end"] = round(new_end, 3)
        seg["t_end"] = round(new_end, 3)
        seg["end_ms"] = round(new_end * 1000.0, 1)
        seg["duration"] = round(max(0.0, new_end - seg.get("start", 0)), 3)
        seg["duration_ms"] = round(max(0.0, (new_end - seg.get("start", 0)) * 1000.0), 1)

    @staticmethod
    def _set_segment_start(seg: Dict[str, Any], new_start: float) -> None:
        seg["start"] = round(new_start, 3)
        seg["t_start"] = round(new_start, 3)
        seg["start_ms"] = round(new_start * 1000.0, 1)
        seg["duration"] = round(max(0.0, seg.get("end", 0) - new_start), 3)
        seg["duration_ms"] = round(max(0.0, (seg.get("end", 0) - new_start) * 1000.0), 1)

    @staticmethod
    def _wav_duration(audio_path: str) -> float:
        import wave
        try:
            with wave.open(audio_path) as wf:
                return wf.getnframes() / wf.getframerate()
        except Exception:
            return 0.0

    def _refine_segments(self, segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        refined: List[Dict[str, Any]] = []
        for seg in segments:
            text = seg.get("text", "") or seg.get("src_text", "")
            duration = seg.get("duration", 0.0)
            split_points = self._find_strong_split_points(text)
            if duration >= 5.0 and split_points:
                refined.extend(self._split_by_points(seg, split_points, 6.0))
            else:
                refined.append(seg)
        return refined

    def _split_long_segments(self, segments: List[Dict[str, Any]], max_duration: float = 10.0) -> List[Dict[str, Any]]:
        result = []
        for seg in segments:
            duration = seg.get("duration", 0.0)
            if duration <= max_duration:
                result.append(seg)
                continue

            # Segment is too long - split it
            text = seg.get("text", "") or seg.get("src_text", "")
            start = seg.get("start", 0.0)
            end = seg.get("end", start)
            start_ms = seg.get("start_ms", start * 1000.0)
            end_ms = seg.get("end_ms", end * 1000.0)

            # If token_timestamps available, use token boundary splitting
            token_ts = seg.get("token_timestamps")
            if token_ts:
                sub_segments = self._split_by_token_timestamps(seg, max_duration)
                if sub_segments:
                    result.extend(sub_segments)
                    continue

            # Try to split by punctuation first
            split_points = self._find_split_points(text)
            if split_points:
                sub_segments = self._split_by_points(seg, split_points, max_duration)
                if all(sub.get("duration", 0.0) <= max_duration for sub in sub_segments):
                    result.extend(sub_segments)
                    continue

            num_splits = int(duration / max_duration) + 1
            sub_segments = self._split_evenly(seg, num_splits)
            result.extend(sub_segments)

        return result

    def _find_split_points(self, text: str) -> List[int]:
        import re
        pattern = r'[.!?。！？，,]+'
        return [match.end() for match in re.finditer(pattern, text)]

    def _split_by_token_timestamps(self, seg: Dict[str, Any], max_duration: float) -> List[Dict[str, Any]]:
        """Split a segment at token timestamp boundaries nearest to target duration.

        Uses actual token timestamps to find split points instead of
        character-count proportional estimation. Punctuation between speech
        chars stays with the preceding speech char.
        """
        text = seg.get("text", "") or seg.get("src_text", "")
        token_ts: list[tuple[float, float]] = seg.get("token_timestamps", [])
        seg_start_ms = float(seg.get("start_ms", 0.0))
        seg_end_ms = float(seg.get("end_ms", 0.0))

        if not token_ts or not text:
            return []

        # Build mapping: for each speech char, track its position in text and its timestamp
        # Punctuation chars don't have timestamps - they attach to the preceding speech char
        char_token_map: list[int] = []  # For each char in text, which token index it belongs to (-1 for leading punct)
        token_idx = 0
        for char in text:
            if STTTranscriber._is_timestampless_punctuation(char):
                # Attach to previous token (or -1 if no previous)
                char_token_map.append(token_idx - 1 if token_idx > 0 else -1)
            else:
                char_token_map.append(token_idx)
                token_idx += 1

        max_duration_ms = max_duration * 1000.0
        sub_segments: List[Dict[str, Any]] = []
        current_start_token = 0
        current_start_char = 0

        while current_start_token < len(token_ts):
            # Find the token index where cumulative time from current_start crosses max_duration
            current_start_ms = token_ts[current_start_token][0]
            split_token = len(token_ts)  # default: take all remaining

            for i in range(current_start_token, len(token_ts)):
                token_end = token_ts[i][1]
                if token_end - current_start_ms > max_duration_ms and i > current_start_token:
                    split_token = i
                    break

            # Find the character boundary for this split
            # All chars belonging to tokens [current_start_token, split_token) go in this sub-segment
            split_char = len(text)
            if split_token < len(token_ts):
                # Find first char that belongs to split_token
                for ci, ti in enumerate(char_token_map):
                    if ti >= split_token and ci > current_start_char:
                        split_char = ci
                        break

            sub_text = text[current_start_char:split_char].strip()
            sub_token_ts = token_ts[current_start_token:split_token]

            if sub_text and sub_token_ts:
                sub_start_ms = sub_token_ts[0][0]
                sub_end_ms = sub_token_ts[-1][1]
                sub_seg = self._create_sub_segment(
                    seg,
                    sub_start_ms / 1000.0,
                    sub_end_ms / 1000.0,
                    sub_text,
                    token_timestamps=sub_token_ts,
                )
                sub_segments.append(sub_seg)

            current_start_token = split_token
            current_start_char = split_char

        return sub_segments if sub_segments else []

    def _find_strong_split_points(self, text: str) -> List[int]:
        import re
        pattern = r'[.!?。！？]+'
        matches = list(re.finditer(pattern, text))
        return [match.end() for match in matches[:-1]]

    def _split_by_points(self, seg: Dict[str, Any], split_points: List[int], max_duration: float) -> List[Dict[str, Any]]:
        text = seg.get("text", "") or seg.get("src_text", "")
        start = seg.get("start", 0.0)
        end = seg.get("end", start)
        duration = end - start

        # Calculate approximate time per character
        time_per_char = duration / len(text) if len(text) > 0 else 0

        sub_segments = []
        prev_pos = 0
        prev_time = start

        for split_pos in split_points:
            sub_text = text[prev_pos:split_pos].strip()
            if not sub_text:
                continue

            # Estimate time for this sub-segment
            sub_duration = len(sub_text) * time_per_char
            sub_end = prev_time + sub_duration

            # If this sub-segment would still be too long, we'll handle it in next iteration
            if sub_duration > max_duration * 1.5:
                # Skip this split point, try next one
                continue

            sub_seg = self._create_sub_segment(seg, prev_time, sub_end, sub_text)
            sub_segments.append(sub_seg)

            prev_pos = split_pos
            prev_time = sub_end

        # Add remaining text
        if prev_pos < len(text):
            sub_text = text[prev_pos:].strip()
            if sub_text:
                sub_seg = self._create_sub_segment(seg, prev_time, end, sub_text)
                sub_segments.append(sub_seg)

        return sub_segments if sub_segments else [seg]

    def _split_evenly(self, seg: Dict[str, Any], num_splits: int) -> List[Dict[str, Any]]:
        """Split segment evenly by time."""
        text = seg.get("text", "") or seg.get("src_text", "")
        start = seg.get("start", 0.0)
        end = seg.get("end", start)
        duration = end - start

        sub_duration = duration / num_splits
        chars_per_split = len(text) // num_splits

        sub_segments = []
        for i in range(num_splits):
            sub_start = start + (i * sub_duration)
            sub_end = start + ((i + 1) * sub_duration)

            # Split text roughly evenly
            text_start = i * chars_per_split
            text_end = (i + 1) * chars_per_split if i < num_splits - 1 else len(text)
            sub_text = text[text_start:text_end].strip()

            if sub_text:
                sub_seg = self._create_sub_segment(seg, sub_start, sub_end, sub_text)
                sub_segments.append(sub_seg)

        return sub_segments if sub_segments else [seg]

    def _create_sub_segment(self, parent_seg: Dict[str, Any], start: float, end: float, text: str, token_timestamps: list[tuple[float, float]] | None = None) -> Dict[str, Any]:
        """Create a sub-segment with proper fields."""
        start_ms = start * 1000.0
        end_ms = end * 1000.0
        duration = end - start
        duration_ms = end_ms - start_ms

        return {
            "text": text,
            "src_text": text,
            "start": round(start, 3),
            "end": round(end, 3),
            "duration": round(duration, 3),
            "start_ms": round(start_ms, 1),
            "end_ms": round(end_ms, 1),
            "duration_ms": round(duration_ms, 1),
            "t_start": round(start, 3),
            "t_end": round(end, 3),
            "token_timestamps": list(token_timestamps) if token_timestamps else [],
        }
