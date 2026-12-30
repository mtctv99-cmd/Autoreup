"""Persistent CPU/CUDA FunASR adapter for trusted, already installed local model snapshots."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Iterable


class LocalFunASR:
    def __init__(self, model, vad, punc, *, device: str = "cpu", ncpu: int = 2):
        paths = [Path(p).resolve(strict=True) for p in (model, vad, punc)]
        for path in paths:
            for name in ("configuration.json", "config.yaml", "model.pt"):
                if not (path / name).is_file():
                    raise FileNotFoundError(path / name)

        from funasr import AutoModel
        import torch

        torch.set_num_interop_threads(1)
        offline = {"trust_remote_code": False, "check_latest": False}
        self.model = AutoModel(
            model=str(paths[0]),
            vad_model=str(paths[1]),
            punc_model=str(paths[2]),
            device=device,
            ncpu=ncpu,
            disable_update=True,
            disable_pbar=True,
            vad_kwargs=offline,
            punc_kwargs=offline,
            log_level="WARNING",
            **offline,
        )

    def __call__(self, wav):
        results = self.model.generate(input=str(wav), sentence_timestamp=True, batch_size_s=30)
        if not results:
            return []
        result = results[0]
        if str(result.get("text", "")).strip() and not result.get("sentence_info"):
            raise RuntimeError("FunASR returned recognition without sentence timestamps")
        return [
            {"start_ms": int(s["start"]), "end_ms": int(s["end"]), "text": str(s["text"])}
            for s in result.get("sentence_info", [])
        ]


class FunASRPool:
    """Process-wide persistent FunASR instance cache avoiding 25s cold reload per chunk."""

    _lock = threading.Lock()
    _instances: dict[tuple[str, str, str, str], LocalFunASR] = {}

    @classmethod
    def get(cls, model, vad, punc, *, device: str = "cpu", ncpu: int = 2) -> LocalFunASR:
        key = (str(Path(model).resolve()), str(Path(vad).resolve()), str(Path(punc).resolve()), device)
        with cls._lock:
            inst = cls._instances.get(key)
            if inst is None:
                inst = LocalFunASR(model, vad, punc, device=device, ncpu=ncpu)
                cls._instances[key] = inst
            return inst


def merge_overlap_segments(
    chunk_windows: Iterable[tuple[int, int, int]],
    raw_segments: Iterable[dict],
) -> list[dict]:
    """Deduplicates overlapping STT segments across adjacent chunk cuts (`T05`)."""
    windows = {int(idx): (int(lo), int(hi)) for idx, lo, hi in chunk_windows}
    if not windows:
        return []
    last_idx = max(windows)
    kept: list[dict] = []
    for seg in raw_segments:
        idx = int(seg["chunk_index"])
        if idx not in windows:
            continue
        start_ms = int(seg["start_ms"])
        end_ms = int(seg["end_ms"])
        text = str(seg.get("text", "")).strip()
        if not text or end_ms <= start_ms:
            continue
        nom_lo, nom_hi = windows[idx]
        midpoint = start_ms + (end_ms - start_ms) // 2
        in_owner = (nom_lo <= midpoint <= nom_hi) if idx == last_idx else (nom_lo <= midpoint < nom_hi)
        if not in_owner:
            continue
        kept.append({"start_ms": start_ms, "end_ms": end_ms, "text": text, "chunk_index": idx})

    kept.sort(key=lambda s: (s["start_ms"], s["end_ms"], s["chunk_index"]))
    deduped: list[dict] = []
    for seg in kept:
        if deduped and seg["start_ms"] < deduped[-1]["end_ms"]:
            prev = deduped[-1]
            overlap = prev["end_ms"] - seg["start_ms"]
            if "".join(prev["text"].split()) == "".join(seg["text"].split()):
                continue
            if overlap * 2 >= (seg["end_ms"] - seg["start_ms"]):
                continue
            seg["start_ms"] = prev["end_ms"]
            if seg["end_ms"] <= seg["start_ms"]:
                continue
        deduped.append(seg)
    return deduped
