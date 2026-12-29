"""Verify two subtitle-only lanes using local speech and a digitally silent chunk."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
from time import perf_counter
from uuid import uuid4
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
from local_demo import DirectContext, control_plane, request, require_ready
from python_worker_sdk.client import ControlPlaneClient
from python_worker_sdk.funasr_local import LocalFunASR
from python_worker_sdk.models import ClaimedTask, CommitResult, WorkerConfig
from python_worker_sdk.piper_local import LocalPiper
from python_worker_sdk.runner import WorkerRunner
from python_worker_sdk.speech_media import LocalSpeechWorker, SPEECH_STAGES, _srt_time
from python_worker_sdk.translate_local import LocalTranslation

LANES = ("vi", "en")


def require(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def tool(name, *args):
    return subprocess.check_output([name, "-v", "error", *map(str, args)], timeout=60)


def make_source(wav, source):
    with wave.open(str(wav), "rb") as audio:
        require(audio.getparams()[:3] == (1, 2, 16000), "fixture must be 16kHz mono PCM16")
        seconds = (audio.getnframes() + 15999) // 16000
    require(1 <= seconds <= 30, "fixture speech must be 1â€“30 seconds after rounding")
    tool("ffmpeg", "-f", "lavfi", "-i", f"testsrc2=s=160x128:r=25:d={2 * seconds}",
         "-f", "wav", "-i", wav, "-af", f"adelay={seconds * 1000}:all=1,apad",
         "-map", "0:v:0", "-map", "1:a:0", "-t", 2 * seconds, "-c:v", "libx264",
         "-threads:v", 1, "-c:a", "alac", source)
    return seconds


def direct(worker, source):
    task_id, job_id = 0, uuid4().hex

    def run(stage, payload, chunk=None, lane=""):
        nonlocal task_id
        task_id += 1
        task = ClaimedTask(task_id, job_id, stage, lane, chunk, None, str(task_id), 0,
                           str(uuid4()), 1, 60, 0, 0, payload)
        return worker(task, DirectContext()).artifacts

    start = perf_counter()
    mode = {"source_path": source.name, "workflow_mode": "subtitle_only"}
    inputs = {lane: [] for lane in LANES}
    probe = run("job_init", mode | {"num_chunks": 2})
    duration = probe["duration_ms"]
    mode["source_artifact_path"] = probe["path"]
    thumbnail = run("thumbnail", mode)["path"]
    transcripts = []
    for i, (lo, hi) in enumerate(((0, duration // 2), (duration // 2, duration))):
        window = {"start_ms": lo, "end_ms": hi}
        audio = run("audio_chunk", mode | window, i)
        transcript = run("stt", {"audio": audio} | window, i)
        transcripts.append(transcript)
        for lane in LANES:
            inputs[lane].append(run("overlay_chunk", mode | window | {"num_chunks": 2,
                                    "transcript": transcript}, i, lane)["path"])
    outputs = [run("final_concat", mode | {"inputs": inputs[lane], "transcripts": transcripts},
                   lane=lane)["path"] for lane in LANES]
    return outputs, [transcripts[1]["segments"]] * len(LANES), perf_counter() - start, thumbnail


def fixture_handler(worker):
    # The generated test pattern has no watermark or external metadata.
    def handle(task, ctx):
        if task.stage == "metadata":
            duration = task.payload.get("duration_ms")
            require(type(duration) is int and duration > 0, "invalid probe duration")
            return CommitResult(artifacts={"kind": "metadata", "duration_ms": duration})
        if task.stage == "watermark":
            return CommitResult(artifacts={"kind": "watermark_plan", "regions": []})
        return worker(task, ctx)

    return handle


def scheduled_plan(mode, lanes):
    supported = [*SPEECH_STAGES, "metadata", "watermark"]
    translating = mode in ("subtitle_translated", "tts_dubbed")
    if translating:
        supported.append("translate")
    if mode == "tts_dubbed":
        supported.append("tts")
    expected = Counter({("job_init", ""): 1, ("metadata", ""): 1, ("watermark", ""): 1,
                        ("audio_chunk", ""): 2, ("stt", ""): 2, ("thumbnail", ""): 1})
    for lane in lanes:
        expected[("overlay_chunk", lane)] = 2
        expected[("final_concat", lane)] = 1
        if translating:
            expected[("translate", lane)] = 2
        if mode == "tts_dubbed":
            expected[("tts", lane)] = 2
    return supported, expected


def scheduled(port, worker, source, seconds, operator_token, worker_token, *, rollback=True, mock_translate=False, lanes=LANES):
    finals, transcripts, stages = {}, {}, []
    translations = {lane: {} for lane in lanes}

    class Client(ControlPlaneClient):
        def _post_json(self, path, payload):
            status, response = request(port, "POST", path, payload, token=worker_token)
            if path.endswith("/claim"):
                for task in (response or {}).get("tasks", []):
                    stages.append((task["stage"], task["language"]))
                    claimed[task["task_id"]] = task
            elif path.endswith("/fail"):
                raise RuntimeError(f"worker failed task {payload['task_id']}: {payload['error_message']}")
            elif path.endswith("/commit"):
                task = claimed[payload["task_id"]]
                output = payload["artifacts"]
                if output["kind"] == "finalized":
                    finals[task["language"]] = output["path"]
                elif task["stage"] == "thumbnail":
                    finals["thumbnail"] = output["path"]
                elif task["stage"] == "stt":
                    transcripts[task["chunk_index"]] = output
                elif task["stage"] == "translate":
                    translations[task["language"]][task["chunk_index"]] = output
            return status, response or {}

    job_id, claimed = uuid4().hex, {}
    translating = worker.translate is not None
    mode = "tts_dubbed" if worker.synthesize else "subtitle_translated" if translating else "subtitle_only"
    request(port, "POST", "/v1/jobs", {"job_id": job_id, "source_url": source.name,
            "target_languages": list(lanes), "workflow_mode": mode, "num_chunks": 2}, token=operator_token)
    supported, expected = scheduled_plan(mode, lanes)
    runner = WorkerRunner(client=Client(f"http://127.0.0.1:{port}"),
                          config=WorkerConfig("speech-smoke", supported), handler=fixture_handler(worker))
    count = sum(expected.values())

    def drain(limit):
        for _ in range(limit):
            if not runner.run_once():
                break
        _, progress = request(port, "GET", "/jobs/progress", token=operator_token)
        view = next((row for row in progress if row["job_id"] == job_id), {})
        require_ready(view, count)
        require(view.get("thumbnail_state") == "done", "thumbnail did not finish")

    started = perf_counter()
    drain(count + 1)
    elapsed = perf_counter() - started
    require(Counter(stages) == expected, f"unexpected stages: {stages}")
    require(set(finals) == {*lanes, "thumbnail"}, f"missing outputs: {finals}")
    require(set(transcripts) == {0, 1} and transcripts[0] == {"kind": "no_speech"}
            and transcripts[1]["kind"] == "transcribed", f"unexpected STT outputs: {transcripts}")
    segments = transcripts[1]["segments"]
    require(segments and all(seconds * 1000 <= s["start_ms"] < s["end_ms"] <= 2000 * seconds
                             for s in segments), f"STT not rebased to source: {segments}")
    if rollback:
        first = dict(finals)
        stages.clear()
        request(port, "POST", "/agent/rollback", {"idempotency_key": uuid4().hex, "job_id": job_id,
                "stage": "overlay_chunk", "language": lanes[0], "reason": "local sibling isolation check"},
                token=operator_token)
        drain(4)
        require(stages == [("overlay_chunk", lanes[0])] * 2 + [("final_concat", lanes[0])]
                and finals[lanes[0]] != first[lanes[0]] and all(finals[lane] == first[lane] for lane in lanes[1:]),
                f"lane rollback invalidated unrelated stages: {stages}")
        first = dict(finals)
        stages.clear()
        request(port, "POST", "/agent/rollback", {"idempotency_key": uuid4().hex, "job_id": job_id,
                "stage": "thumbnail", "reason": "local thumbnail isolation check"}, token=operator_token)
        drain(2)
        require(stages == [("thumbnail", "")] and finals["thumbnail"] != first["thumbnail"]
                and all(finals[lane] == first[lane] for lane in lanes), "thumbnail rollback invalidated a final")
    if translating:
        times = [(item["start_ms"], item["end_ms"]) for item in segments]
        lane_cues = []
        for lane in lanes:
            by_chunk = translations[lane]
            require(set(by_chunk) == {0, 1} and by_chunk[0] == {"kind": "no_speech"}
                    and by_chunk[1]["kind"] == "translated", f"translation coverage mismatch: {lane}")
            cues = by_chunk[1]["segments"]
            require([(item["start_ms"], item["end_ms"]) for item in cues] == times, f"translation shifted timing: {lane}")
            if mock_translate:
                require([item["text"] for item in cues] == [f"[mock {lane}] {s['text']}" for s in segments],
                        f"mock lane mismatch: {lane}")
            lane_cues.append(cues)
        segments = lane_cues
    else:
        segments = [segments] * len(lanes)
    return [finals[lane] for lane in lanes], segments, elapsed, finals["thumbnail"]


def verify_video(source, output, seconds, segments, *, dubbed=False):
    streams = json.loads(tool("ffprobe", "-show_streams", "-of", "json", output))["streams"]
    require([s["codec_name"] for s in streams] == ["h264", "alac", "mov_text"], streams)
    video = streams[0]
    require((video["width"], video["height"], video["r_frame_rate"], int(video["nb_frames"]))
            == (160, 128, "25/1", seconds * 50), video)
    require(abs(float(video["duration"]) - 2 * seconds) < 0.001, video)
    def decode(path, stream):
        return tool("ffmpeg", "-xerror", "-i", path, "-map", stream, "-f", "streamhash", "-hash", "sha256", "-")
    audio = decode(output, "0:a:0")
    if dubbed:
        pcm = tool("ffmpeg", "-xerror", "-i", output, "-map", "0:a:0", "-f", "s16le", "-")
        require(streams[1]["sample_rate"] == "16000" and streams[1]["channels"] == 1, "invalid dubbed format")
        require(len(pcm) == 2 * seconds * 32000 and not any(pcm[:seconds * 32000]) and any(pcm[seconds * 32000:]),
                "dubbed audio lost its timeline or speech")
        require(audio != decode(source, "0:a:0"), "dubbed track still uses source audio")
    else:
        require(audio == decode(source, "0:a:0"), "decoded audio differed from source")
    captions = tool("ffmpeg", "-xerror", "-i", output, "-map", "0:s:0", "-f", "srt", "-").decode("utf-8")
    expected = [f"{_srt_time(s['start_ms'])} --> {_srt_time(s['end_ms'])}\n{' '.join(s['text'].split())}"
                for s in segments]
    actual = [re.sub(r"^\d+\n", "", block) for block in captions.strip().split("\n\n") if block]
    require(actual == expected, f"decoded subtitles differed: {actual}")
    return {"video": decode(output, "0:v:0").decode().strip(), "audio": audio.decode().strip(), "cues": actual}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "wav", "model", "vad", "punc", "out"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--fixture-postgres-port", type=int)
    parser.add_argument("--repeat", type=int, choices=range(1, 11), help="Measured pairs after one warmup per arm")
    translation = parser.add_mutually_exclusive_group()
    translation.add_argument("--mock-translate", action="store_true", help="Verify lane-specific captions with marked mock translations")
    translation.add_argument("--translation-port", type=int, help="Explicit local OpenAI-compatible lab provider")
    parser.add_argument("--translation-model")
    parser.add_argument("--piper-vi", type=Path, help="Add real Vietnamese TTS using this local ONNX model")
    parser.add_argument("--retain-artifacts", action="store_true", help="Keep attempt files in new output directory for backup tests")
    args = parser.parse_args()
    if args.piper_vi is not None and args.translation_port is None:
        parser.error("--piper-vi requires an explicit Vietnamese translation lab provider")
    lanes = ("vi",) if args.piper_vi else LANES
    synthesizer = LocalPiper({"vi": args.piper_vi}) if args.piper_vi else None
    if (args.mock_translate or args.translation_port is not None) and args.repeat:
        parser.error("translation smoke verifies wiring, not timing")
    if (args.translation_port is None) != (args.translation_model is None):
        parser.error("--translation-port and --translation-model must be used together")
    database_url = None
    if args.fixture_postgres_port is not None:
        require(1024 <= args.fixture_postgres_port <= 65535 and hasattr(socket, "if_nameindex")
                and {name for _, name in socket.if_nameindex()} == {"lo"}, "PostgreSQL needs a loopback-only namespace")
        database_url = f"postgres://demo@127.0.0.1:{args.fixture_postgres_port}/demo"
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "FUNASR_MODELSCOPE_LOCAL_ONLY",
                "TORCH_FORCE_WEIGHTS_ONLY_LOAD"):
        os.environ[key] = "1"
    os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    allowed = set()
    translator = None
    if args.translation_port is not None:
        translator = LocalTranslation(args.translation_port, args.translation_model)
        allowed.add(("127.0.0.1", args.translation_port))
    elif args.mock_translate:
        translator = lambda texts, lane: [f"[mock {lane}] {text}" for text in texts]
    blocked = []

    def audit(event, args):
        if event == "socket.connect" and args[1] in allowed:
            return
        if event.startswith("socket.") and event.split(".", 1)[1] in {
            "connect", "getaddrinfo", "gethostbyname", "gethostbyaddr", "getnameinfo", "sendto", "sendmsg",
        }:
            if event == "socket.getaddrinfo" and args[:2] in allowed:
                return
            blocked.append(event)
            raise RuntimeError(f"local lab blocked {event}")

    sys.addaudithook(audit)
    args.out = args.out.resolve()
    require(not args.out.exists(), "--out must not exist")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".speech-", dir=args.out.parent) as temp:
        scratch = Path(temp)
        started = perf_counter()
        recognize = LocalFunASR(args.model, args.vad, args.punc)
        model_seconds = perf_counter() - started
        source = scratch / "source" / "speech.mp4"
        source.parent.mkdir()
        seconds = make_source(args.wav.resolve(strict=True), source)
        times = {"direct": [], "pgrust": []}
        reference = {}
        published = scratch / "verified"
        published.mkdir()
        artifact_root = scratch / "scheduled"
        artifact_root.mkdir()
        with control_plane(args.binary.resolve(strict=True), scratch, database_url,
                           artifact_root=artifact_root, allow_loopback=allowed) as (port, backend, operator, worker_token):
            require(backend == ("postgres" if database_url else "memory"), f"unexpected backend: {backend}")
            for repeat in range((args.repeat or 0) + 1):
                order = ("direct", "pgrust") if repeat % 2 == 0 else ("pgrust", "direct")
                for arm in order if args.repeat else ("pgrust",):
                    work = artifact_root if arm == "pgrust" else scratch / f"{repeat}-direct"
                    worker = LocalSpeechWorker(work, source_root=source.parent,
                                               source_path=source.name, recognize=recognize, translate=translator,
                                               synthesize=synthesizer)
                    outputs, segments, elapsed, thumbnail = (direct(worker, source) if arm == "direct" else
                        scheduled(port, worker, source, seconds, operator, worker_token, rollback=repeat == 0,
                                  mock_translate=args.mock_translate, lanes=lanes))
                    image = tool("ffmpeg", "-xerror", "-i", worker.workspace / thumbnail,
                                 "-f", "streamhash", "-hash", "sha256", "-").decode().strip()
                    require(image.startswith("0,v,SHA256="), "thumbnail did not decode")
                    for lane, path, cues in zip(lanes, outputs, segments, strict=True):
                        info = verify_video(source, worker.workspace / path, seconds, cues,
                                            dubbed=synthesizer is not None) | {"thumbnail": image}
                        require(info == reference.setdefault(lane, info), "benchmark output differs after decode")
                    if translator is None:
                        require(reference[LANES[0]] == reference[LANES[1]], "source captions differ by lane")
                    if repeat:
                        times[arm].append(elapsed)
                    if arm == "pgrust" and repeat == 0:
                        first_elapsed = elapsed
                        shutil.copyfile(worker.workspace / outputs[0], published / "video.mp4")
                        if translator is not None:
                            for lane, path in zip(lanes[1:], outputs[1:], strict=True):
                                shutil.copyfile(worker.workspace / path, published / f"{lane}.mp4")
                        shutil.copyfile(worker.workspace / thumbnail, published / "thumbnail.jpg")
        require(not blocked, f"blocked network attempts: {blocked}")
        if args.retain_artifacts:
            (artifact_root / "attempts").rename(published / "attempts")
        result = {"backend": backend, "duration_seconds": 2 * seconds, "model_load_seconds": model_seconds,
                  "first_run_seconds": first_elapsed, "lanes": lanes, "rollback": "verified",
                  "media": reference if translator is not None else reference[lanes[0]],
                  "translation": "mock" if args.mock_translate else "local_http" if translator else "none",
                  "tts": "piper_local" if synthesizer else "none"}
        if args.repeat:
            result.update(baseline="direct_same_handler_not_sever_v2", warmups_per_arm=1, seconds=times,
                          median_seconds={arm: statistics.median(items) for arm, items in times.items()})
        text = json.dumps(result, ensure_ascii=False, indent=2)
        (published / "verification.json").write_text(text + "\n", encoding="utf-8")
        published.rename(args.out)
        print(text)


if __name__ == "__main__":
    main()
