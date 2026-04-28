from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from sever.config.static import get_models_dir, get_stt_device

logger = logging.getLogger(__name__)

# Singleton lock and instance
_FUNASR_LOCK = threading.Lock()
_FUNASR_RUNNER: Optional[STTService] = None

class STTService:
    """FunASR model wrapper for speech-to-text inference.
    
    Inherits logic from legacy STT worker:
    - Uses Paraformer-large (v1) for ASR.
    - Uses FSMN-VAD for voice activity detection.
    - Uses CT-Transformer for punctuation.
    """

    def __init__(self, model_root: Optional[str] = None, device: Optional[str] = None):
        from funasr import AutoModel

        # Resolve model paths
        if model_root:
            model_root_path = Path(model_root)
        else:
            # v2 default path
            v2_models = get_models_dir()
            # Try to find Paraformer in v2 data dir or fallback to legacy
            if (v2_models / "modelscope/hub/models/iic").exists():
                model_root_path = v2_models / "modelscope/hub/models/iic"
            else:
                # Fallback to legacy path during migration
                project_root = Path(__file__).resolve().parents[2]
                model_root_path = project_root / "legacy/data/models/modelscope/hub/models/iic"

        asr_path = model_root_path / "speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"
        vad_path = model_root_path / "speech_fsmn_vad_zh-cn-16k-common-pytorch"
        punc_path = model_root_path / "punc_ct-transformer_cn-en-common-vocab471067-large"

        stt_device = device or get_stt_device()
        
        logger.info("stt_service: loading FunASR models from %s on %s", model_root_path, stt_device)
        
        self._infer_lock = threading.Lock()
        
        try:
            import torch
            self._torch = torch
        except ImportError:
            self._torch = None

        self.model = AutoModel(
            model=str(asr_path),
            vad_model=str(vad_path),
            punc_model=str(punc_path),
            device=stt_device,
            trust_remote_code=True,
            disable_update=True,
        )
        logger.info("stt_service: FunASR models loaded successfully")

    @classmethod
    def get_instance(cls) -> STTService:
        """Singleton access pattern."""
        global _FUNASR_RUNNER
        if _FUNASR_RUNNER is not None:
            return _FUNASR_RUNNER
        
        with _FUNASR_LOCK:
            if _FUNASR_RUNNER is None:
                _FUNASR_RUNNER = cls()
            return _FUNASR_RUNNER

    def transcribe(self, audio_path: str) -> List[Dict[str, Any]]:
        """Transcribe audio and return segments with timestamps.
        
        Inherits parameters from legacy for consistent segmentation.
        """
        logger.info("stt_service: transcribing %s", audio_path)
        
        with self._infer_lock:
            # Use inference_mode if torch is available
            if self._torch is not None:
                with self._torch.inference_mode():
                    result = self._run_generate(audio_path)
            else:
                result = self._run_generate(audio_path)

        if not result:
            return []

        segments = self._parse_result(result)
        logger.info("stt_service: generated %d raw segments", len(segments))
        
        return segments

    def _run_generate(self, audio_path: str) -> Any:
        return self.model.generate(
            input=audio_path,
            batch_size=1,
            sentence_timestamp=True,
            return_raw_text=True,
            max_single_segment_time=15000,
            vad_tail_silence=800,
        )

    def _parse_result(self, result: Any) -> List[Dict[str, Any]]:
        """Parse raw FunASR output into a clean list of segments."""
        segs = []
        
        # Normalize to list
        if isinstance(result, dict):
            items = [result]
        elif isinstance(result, list):
            items = result
        else:
            return [{"text": str(result).strip(), "start": 0.0, "end": 0.0}]

        idx = 0
        for entry in items:
            sentence_info = entry.get("sentence_info") or []
            
            # Sentence-level (preferred)
            if sentence_info:
                for sentence in sentence_info:
                    text = (sentence.get("text") or "").strip()
                    if not text: continue
                    
                    start_ms, end_ms = self._sentence_time_range(sentence)

                    segs.append({
                        "idx": idx,
                        "text": text,
                        "start": float(start_ms) / 1000.0,
                        "end": float(end_ms) / 1000.0,
                        "duration": (float(end_ms) - float(start_ms)) / 1000.0
                    })
                    idx += 1
            # Fallback to word-level timestamps or plain text
            else:
                text = (entry.get("text") or "").strip()
                if not text: continue
                
                # Try to get overall timestamps
                timestamps = entry.get("timestamp") or []
                if timestamps:
                    start = float(timestamps[0][0] if isinstance(timestamps[0], (list, tuple)) else timestamps[0])
                    end = float(timestamps[-1][-1] if isinstance(timestamps[-1], (list, tuple)) else timestamps[-1])
                else:
                    start, end = 0.0, 0.0
                    
                segs.append({
                    "idx": idx,
                    "text": text,
                    "start": start / 1000.0,
                    "end": end / 1000.0,
                    "duration": (end - start) / 1000.0
                })
                idx += 1
                
        return segs

    def _sentence_time_range(self, sentence: dict[str, Any]) -> tuple[float, float]:
        start = sentence.get("start")
        end = sentence.get("end")
        if start is not None and end is not None:
            return float(start), float(end)

        timestamps = sentence.get("timestamp") or []
        if timestamps:
            first = timestamps[0]
            last = timestamps[-1]
            start_ms = first[0] if isinstance(first, (list, tuple)) else first
            end_ms = last[-1] if isinstance(last, (list, tuple)) else last
            return float(start_ms), float(end_ms)

        start_ms = float(start or 0.0)
        return start_ms, float(end if end is not None else start_ms + 1000.0)

    def merge_broken_segments(self, segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Logic to merge segments cut mid-sentence (Inherited from legacy)."""
        if not segments:
            return []

        merged = []
        buffer = None

        for seg in segments:
            text = seg['text'].strip()
            # Chinese punctuation check
            ends_properly = text.endswith(('。', '？', '！', '，', '、'))

            if buffer is None:
                buffer = seg.copy()
            else:
                gap = (seg['start'] - buffer['end']) * 1000
                combined_duration = (seg['end'] - buffer['start']) * 1000

                # Merge if gap < 1s, previous didn't end properly, and total < 10s
                if gap < 1000 and not ends_properly and combined_duration < 10000:
                    buffer['end'] = seg['end']
                    buffer['duration'] = buffer['end'] - buffer['start']
                    buffer['text'] += seg['text']
                else:
                    merged.append(buffer)
                    buffer = seg.copy()

        if buffer:
            merged.append(buffer)

        # Re-index
        for i, s in enumerate(merged):
            s['idx'] = i
            
        return merged
