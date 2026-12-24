"""Compare known old and new concat recipes on shared, synthetic CPU chunks."""

import argparse
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

from local_demo import DirectContext, verify_media
from python_worker_sdk.local_media import LocalMediaWorker
from python_worker_sdk.models import ClaimedTask


def compare(workspace, repeat, ffmpeg, ffprobe):
    worker = LocalMediaWorker(workspace, ffmpeg=ffmpeg, ffprobe=ffprobe, threads=1)
    ctx = DirectContext()

    def call(number, stage, chunk, payload, lane="vi"):
        task = ClaimedTask(number, "concat-bench", stage, lane, chunk, None, str(number), 0,
                           str(uuid4()), 1, 60, 0, 0, payload)
        return worker(task, ctx).artifacts.get("path")

    payload = {"source_path": "fixture.mp4", "num_chunks": 3}
    call(1, "job_init", None, payload, "")
    chunks = [call(i + 2, "overlay_chunk", i, payload) for i in range(3)]

    def legacy_copy(out):
        # Safe relative paths differ from legacy only in list-file path handling.
        listing = workspace / "legacy.txt"
        listing.write_text("".join(f"file '{p}'\n" for p in chunks), encoding="ascii")
        return subprocess.run([ffmpeg, "-v", "error", "-f", "concat", "-safe", "1", "-i", str(listing),
                               "-map", "0", "-c:v", "copy", "-c:a", "copy", str(out)],
                              capture_output=True, text=True, timeout=30)

    with_subtitles = legacy_copy(workspace / "legacy-with-subtitles.mp4")
    # Time both recipes on A/V-only chunks. The legacy stream-copy command may fail on mov_text.
    for p in chunks:
        chunk = workspace / p
        stripped = chunk.with_name("av-only.mp4")
        subprocess.run([ffmpeg, "-v", "error", "-i", str(chunk), "-map", "0:v:0", "-map", "0:a:0",
                        "-c", "copy", str(stripped)], check=True, timeout=30)
        stripped.replace(chunk)
    worker.mode = "source"  # Only final_concat runs below; source intake already completed.

    def old(run):
        out = workspace / f"legacy-{run}.mp4"
        legacy_copy(out).check_returncode()

        def duration(path):
            return float(subprocess.check_output([ffprobe, "-v", "error", "-show_entries", "format=duration",
                                                  "-of", "csv=p=0", str(path)], text=True, timeout=10))

        expected = sum(duration(workspace / p) for p in chunks)
        if expected <= 0 or abs(duration(out) - expected) / expected > 0.02:
            raise RuntimeError("Legacy duration guard would re-encode; not a stream-copy result")
        ready = workspace / f"legacy-faststart-{run}.mp4"
        qt_faststart = Path(worker.ffmpeg).with_name("qt-faststart")
        if qt_faststart.is_file():
            subprocess.run([str(qt_faststart), str(out), str(ready)], check=True, timeout=30,
                           stdout=subprocess.DEVNULL)
        else:
            subprocess.run([ffmpeg, "-v", "error", "-i", str(out), "-c", "copy", "-movflags", "+faststart",
                            str(ready)], check=True, timeout=30)
        return ready

    times = {"legacy_recipe": [], "pgrust_worker": []}
    media = {}
    for i in range(repeat + 1):
        for arm in (tuple(times) if i % 2 == 0 else tuple(reversed(times))):
            start = time.perf_counter()
            path = old(i) if arm == "legacy_recipe" else workspace / call(5 + i, "final_concat", None, {"inputs": chunks})
            seconds = time.perf_counter() - start
            decoded = verify_media(path, ffmpeg, ffprobe, captions_expected=False)
            if arm in media and media[arm] != decoded:
                raise RuntimeError(f"{arm} did not produce repeatable streams")
            media[arm] = decoded
            if i:
                times[arm].append(round(seconds, 6))
    return {"scope": "concat only; old code recipe, not a benchmark of the whole legacy stack",
            "ffmpeg": subprocess.check_output([ffmpeg, "-version"], text=True, timeout=5).splitlines()[0],
            "same_ordered_chunks": len(chunks), "warmups_per_arm": 1, "seconds": times,
            "median_seconds": {k: statistics.median(v) for k, v in times.items()},
            "same_decoded_video": media["legacy_recipe"]["video"] == media["pgrust_worker"]["video"],
            "same_decoded_audio": media["legacy_recipe"]["audio"] == media["pgrust_worker"]["audio"],
            "subtitle_fixture_legacy_stream_copy": {"returncode": with_subtitles.returncode,
                                                    "stderr": with_subtitles.stderr.strip()[:800]},
            "duration_seconds": {k: v["duration"] for k, v in media.items()},
            "caveat": "Legacy copies AAC; PgRust resamples and re-encodes AAC and probes packet/stream format."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5, choices=range(3, 21), metavar="3..20")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pgrust-concat-") as tmp:
        result = compare(Path(tmp).resolve(), args.repeat, args.ffmpeg, args.ffprobe)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
