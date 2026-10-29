"""Audit a rendered chunk's audio timeline without any speech recognizer.

Answers "does the dub speak where the source says nothing?" from measured audio
energy plus the production FunASR segment file, never from a second ASR pass.
Whisper-style transcription is deliberately absent: on music and silence it
invents fluent sentences, which turned earlier audits into false positives.

Checks per chunk:
  * planned TTS windows that carry no audio at all (TTS silent / misplaced file)
  * TTS energy inside gaps where the plan says nothing should play (spill)
  * TTS energy over source silence, where silence = no FunASR segment AND
    source RMS below --speech-floor (music beds stay audible at low RMS)
  * background gain inside vs outside speech, derived from the render config

Usage (on the server, from the sever_v2 directory):
    .venv/bin/python -m sever.tools.audit_audio_timeline --job <job id> --chunks 0,10
    .venv/bin/python -m sever.tools.audit_audio_timeline --job <id> --show-filter
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sever.config.static import get_output_dir
from sever.services.overlay_render_service import (
    OverlayPlan,
    OverlayRenderService,
    _db_to_linear,
    _volume_to_linear,
)

STEP_S = 0.25  # RMS window
TTS_FLOOR = 0.02  # RMS above this counts as TTS audio playing
SPEECH_FLOOR_LINEAR = 10 ** (-35 / 20)  # -35 dBFS: below this the source is quiet


@dataclass
class Envelope:
    rms: List[float]

    @classmethod
    def from_wav(cls, path: str, step: float = STEP_S) -> "Envelope":
        with wave.open(path) as handle:
            raw = handle.readframes(handle.getnframes())
        samples = array("h")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
        width = max(1, int(step * 16000))
        values: List[float] = []
        for start in range(0, len(samples), width):
            window = samples[start : start + width]
            if not window:
                break
            energy = sum(float(s) * float(s) for s in window) / len(window)
            values.append((energy ** 0.5) / 32768.0)
        return cls(values)

    def at(self, seconds: float) -> float:
        index = int(seconds / STEP_S)
        if index < 0 or index >= len(self.rms):
            return 0.0
        return self.rms[index]

    def rms_between(self, start: float, end: float) -> float:
        lo, hi = max(0, int(start / STEP_S)), min(len(self.rms), int(end / STEP_S) + 1)
        window = self.rms[lo:hi]
        return sum(window) / len(window) if window else 0.0


def _run(cmd: Sequence[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}\n{result.stderr[-500:]}")


def _duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def _audio_stream_count(path: str) -> int:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout
    return len([line for line in out.splitlines() if line.strip()])


def _extract(path: str, out_path: str, stream: Optional[int] = None, filter_args: Sequence[str] = ()) -> str:
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", path]
    if stream is not None:
        cmd += ["-map", f"0:a:{stream}"]
    cmd += list(filter_args)
    cmd += ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out_path]
    _run(cmd)
    return out_path


def _find_job_dir(job_id: str) -> Path:
    for entry in get_output_dir().iterdir():
        if entry.is_dir() and entry.name.startswith(job_id):
            return entry
    raise FileNotFoundError(f"job directory not found for {job_id}")


def _full_job_id(job_dir: Path) -> str:
    """Directory names are "<uuid>_<title>"; Redis keys need the uuid only."""
    return job_dir.name.split("_", 1)[0]


def _overlay_file(job_dir: Path, chunk: int, lang: str) -> Optional[Path]:
    folder = job_dir / "overlay_chunks"
    if not folder.is_dir():
        return None
    for path in folder.glob(f"chunk_*_{lang}.mp4"):
        stem = path.stem[len("chunk_"):]
        number = stem.split("_")[0]
        if number.isdigit() and int(number) == chunk:
            return path
    return None


def _segment_rows(job_id: str, chunk: int, lang: str) -> List[Dict[str, Any]]:
    import redis

    client = redis.Redis(host=os.getenv("SEVER_REDIS_HOST", "127.0.0.1"),
                         port=int(os.getenv("SEVER_REDIS_PORT", "6379")), decode_responses=True)
    suffix = "" if lang in ("", "vi") else f":{lang}"
    rows: List[Dict[str, Any]] = []
    for key in client.scan_iter(match=f"job:{job_id}:chunk:{chunk}:segment:*", count=1000):
        fields = client.hgetall(key)
        rows.append({
            "index": int(key.rsplit(":", 1)[1]),
            "start": float(fields.get("start") or 0.0),
            "end": float(fields.get("end") or 0.0),
            "tts_ms": float(fields.get(f"tts_duration_ms{suffix}") or 0.0),
            "tts_path": fields.get(f"audio_path{suffix}") or "",
            "tts_state": fields.get(f"tts_state{suffix}") or "",
            "translated": fields.get(f"translated{suffix}") or "",
        })
    rows.sort(key=lambda row: row["index"])
    return rows


def _source_segments(job_dir: Path, chunk: int) -> List[Tuple[float, float]]:
    path = job_dir / "stt" / f"chunk_{chunk}_segments.jsonl"
    if not path.exists():
        return []
    spans: List[Tuple[float, float]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            spans.append((float(row.get("start") or 0.0), float(row.get("end") or 0.0)))
    return sorted(spans)


def _gaps(occupancy: Iterable[Tuple[float, float]], total: float, min_len: float = 0.8) -> List[Tuple[float, float]]:
    gaps: List[Tuple[float, float]] = []
    cursor = 0.0
    for start, end in sorted(occupancy):
        if start - cursor >= min_len:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if total - cursor >= min_len:
        gaps.append((cursor, total))
    return gaps


def _runs(hits: List[float], step: float = STEP_S) -> List[Tuple[float, float]]:
    runs: List[Tuple[float, float]] = []
    start: Optional[float] = None
    previous = 0.0
    for value in hits:
        if start is not None and value - previous <= step + 1e-6:
            previous = value
            continue
        if start is not None:
            runs.append((start, previous + step))
        start, previous = value, value
    if start is not None:
        runs.append((start, previous + step))
    return runs


def audit_chunk(job_id: str, chunk: int, lang: str, workdir: Path, render_config: Dict[str, Any]) -> Dict[str, Any]:
    job_dir = _find_job_dir(job_id)
    job_id = _full_job_id(job_dir)
    overlay = _overlay_file(job_dir, chunk, lang)
    if overlay is None:
        return {"chunk": chunk, "error": "no overlay file"}
    source_wav = job_dir / f"audio_chunk_{chunk}.wav"
    if not source_wav.exists():
        return {"chunk": chunk, "error": "no source audio"}

    if _audio_stream_count(str(overlay)) < 2:
        return {"chunk": chunk, "error": "overlay has no clean TTS stream (0:a:1)"}
    total = _duration(str(overlay))
    rows = _segment_rows(job_id, chunk, lang)
    service = OverlayRenderService.__new__(OverlayRenderService)
    plan: OverlayPlan = service._build_overlay_plan(
        [
            {
                "abs_start_ms": row["start"] * 1000.0,
                "abs_end_ms": row["end"] * 1000.0,
                "tts_duration_ms": row["tts_ms"],
                "tts_path": row["tts_path"],
                "translated_text": row["translated"],
            }
            for row in rows
        ],
        total * 1000.0,
        render_config,
    )

    background_filter = service._build_background_filter(
        plan,
        render_config.get("overlay", {}),
        render_config.get("background_audio", {}),
        True,
    )

    mix_path = str(workdir / f"mix_{chunk}.wav")
    tts_path = str(workdir / f"tts_{chunk}.wav")
    src_path = str(workdir / f"src_{chunk}.wav")
    _extract(str(overlay), mix_path, stream=0)
    _extract(str(overlay), tts_path, stream=1)
    _extract(str(source_wav), src_path)

    mix, tts, src = Envelope.from_wav(mix_path), Envelope.from_wav(tts_path), Envelope.from_wav(src_path)

    planned = [
        (entry.plan_start_ms / 1000.0, (entry.plan_start_ms + entry.plan_duration_ms) / 1000.0)
        for entry in plan.entries
    ]
    silent_windows = [
        (round(start, 2), round(end, 2))
        for start, end in planned
        if end - start >= 0.3 and tts.rms_between(start + 0.05, max(start + 0.05, end - 0.05)) < TTS_FLOOR
    ]

    source_spans = _source_segments(job_dir, chunk)
    true_gaps = _gaps(planned, total)
    tts_in_gap_hits: List[float] = []
    for gap_start, gap_end in true_gaps:
        index = 0
        while gap_start + index * STEP_S < gap_end:
            moment = gap_start + index * STEP_S
            if tts.at(moment) > TTS_FLOOR:
                tts_in_gap_hits.append(moment)
            index += 1
    tts_in_gap_runs = _runs(tts_in_gap_hits)

    def is_source_speech(seconds: float) -> bool:
        return any(start - 0.1 <= seconds <= end + 0.1 for start, end in source_spans)

    over_silence_hits = [
        index * STEP_S
        for index in range(int(total / STEP_S))
        if tts.at(index * STEP_S) > TTS_FLOOR
        and not is_source_speech(index * STEP_S)
        and src.at(index * STEP_S) < SPEECH_FLOOR_LINEAR
    ]

    # Background level under the dub, where it can be measured without
    # subtracting two lossy codecs: inside a planned speech region the original
    # is ducked, so a moment with no TTS has mix ~= source * duck_gain. Outside
    # every planned region the configured background gain applies.
    def _gain_median(moments: List[float]) -> Optional[float]:
        values = [
            20.0 * math.log10(max(mix.at(moment), 1e-9) / max(src.at(moment), 1e-9))
            for moment in moments
            if src.at(moment) > SPEECH_FLOOR_LINEAR and mix.at(moment) > 0
        ]
        if not values:
            return None
        values.sort()
        return round(values[len(values) // 2], 1)

    ducked_moments: List[float] = []
    for start, end in planned:
        moment = start
        while moment < end:
            if tts.at(moment) < TTS_FLOOR:
                ducked_moments.append(moment)
            moment += STEP_S
    gap_moments = [
        start + index * STEP_S
        for start, end in true_gaps
        for index in range(max(1, int((end - start) / STEP_S)))
        if tts.at(start + index * STEP_S) < TTS_FLOOR
    ]
    ducked_gain = _gain_median(ducked_moments)
    outside_gain = _gain_median(gap_moments)

    base_gain = _background_gain(render_config, plan)
    return {
        "chunk": chunk,
        "lang": lang,
        "duration_s": round(total, 2),
        "n_segments": len(rows),
        "planned_tts_s": round(sum(end - start for start, end in planned), 1),
        "planned_windows_without_audio": len(silent_windows),
        "planned_windows_without_audio_examples": silent_windows[:5],
        "n_true_gaps": len(true_gaps),
        "tts_in_gap_s": round(len(tts_in_gap_hits) * STEP_S, 2),
        "tts_in_gap_runs": [(round(a, 2), round(b, 2)) for a, b in tts_in_gap_runs if b - a >= 0.5][:8],
        "source_speech_s": round(sum(end - start for start, end in source_spans), 1),
        "tts_over_source_silence_s": round(len(over_silence_hits) * STEP_S, 2),
        "background_under_dub_db": ducked_gain,
        "background_under_dub_windows": len(ducked_moments),
        "background_outside_speech_db": outside_gain,
        "background_gain": base_gain,
        "background_filter": background_filter[:160],
    }


def _background_gain(render_config: Dict[str, Any], plan: OverlayPlan) -> Dict[str, float]:
    overlay_config = render_config.get("overlay", {})
    bg = render_config.get("background_audio", {})
    if not isinstance(bg, dict):
        bg = {}
    if bg.get("enabled") is False:
        return {"outside_db": -120.0, "inside_db": -120.0}
    outside = _volume_to_linear(bg.get("volume", "-20dB"))
    duck = _db_to_linear(float(bg.get("duck_db", -20.0) or -20.0))
    muting = overlay_config.get("mute_original_in_speech", True) if isinstance(overlay_config, dict) else True
    inside = outside * duck if muting and plan.entries else outside

    def db(value: float) -> float:
        return round(20.0 * math.log10(value), 1) if value > 0 else -120.0

    return {"outside_db": db(outside), "inside_db": db(inside)}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--job", required=True, help="job id (or its unique prefix)")
    parser.add_argument("--chunks", default="0", help="comma separated chunk indexes, e.g. 0,10")
    parser.add_argument("--lang", default="vi", help="overlay language suffix (vi/th/km)")
    parser.add_argument("--json", dest="json_path", default="", help="write full result JSON here")
    parser.add_argument("--show-filter", action="store_true", help="only print the background filter for chunk 0")
    args = parser.parse_args(argv)

    chunks = [int(part) for part in args.chunks.split(",") if part.strip()]
    render_config = {"overlay": {"max_atempo": 1.15, "min_gap_keep_ms": 200},
                     "background_audio": {"enabled": True, "volume": "-20dB",
                                          "duck_db": -20.0, "duck_pad_ms": 300.0, "duck_fade_ms": 150.0}}

    with tempfile.TemporaryDirectory(prefix="audio-audit-") as tmp:
        workdir = Path(tmp)
        if args.show_filter:
            job_dir = _find_job_dir(args.job)
            rows = _segment_rows(_full_job_id(job_dir), chunks[0], args.lang)
            service = OverlayRenderService.__new__(OverlayRenderService)
            plan = service._build_overlay_plan(
                [
                    {"abs_start_ms": row["start"] * 1000.0, "abs_end_ms": row["end"] * 1000.0,
                     "tts_duration_ms": row["tts_ms"], "tts_path": row["tts_path"],
                     "translated_text": row["translated"]}
                    for row in rows
                ],
                300000.0,
                render_config,
            )
            print(json.dumps({
                "job_dir": str(job_dir),
                "n_entries": len(plan.entries),
                "gain": _background_gain(render_config, plan),
                "filter_prefix": service._build_background_filter(
                    plan, render_config["overlay"], render_config["background_audio"], True
                )[:200],
            }, ensure_ascii=False, indent=1))
            return 0

        results = [audit_chunk(args.job, chunk, args.lang, workdir, render_config) for chunk in chunks]

    print(json.dumps(results, ensure_ascii=False, indent=1))
    if args.json_path:
        Path(args.json_path).write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
