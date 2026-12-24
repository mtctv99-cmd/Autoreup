"""End-to-end Rust worker + control_plane + malisper/pgrust verification on real speech media."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_http(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"timed out waiting for {url}")


def api_json(base: str, method: str, path: str, token: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15.0) as r:
        raw = r.read().decode("utf-8")
        return r.status, json.loads(raw) if raw else None


def start_sidecars(funasr_args, piper_model: Path):
    from python_worker_sdk.funasr_local import FunASRPool
    from python_worker_sdk.piper_local import LocalPiper

    os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    for k in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "FUNASR_MODELSCOPE_LOCAL_ONLY", "TORCH_FORCE_WEIGHTS_ONLY_LOAD"):
        os.environ[k] = "1"

    stt_model = FunASRPool.get(*funasr_args, device="cpu", ncpu=2)
    piper = LocalPiper({"vi": piper_model})
    stats = {"stt_calls": 0, "translate_calls": 0, "tts_calls": 0}
    lock = threading.Lock()
    stt_lock = threading.Lock()
    tts_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")

            if self.path == "/stt":
                with lock:
                    stats["stt_calls"] += 1
                wav_path = Path(payload["wav_path"])
                with stt_lock:
                    segs = stt_model(wav_path)
                body = json.dumps({"segments": segs}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.endswith("/chat/completions"):
                with lock:
                    stats["translate_calls"] += 1
                user_json = json.loads(payload["messages"][1]["content"])
                sample_vi = [
                    "Có công lý tuyệt đối.",
                    "Ta chấp nhận công lý tương đối.",
                    "Nhưng đừng vì thế mà nghĩ",
                    "thế giới này không có công lý.",
                    "Vì nếu bạn nghĩ như vậy.",
                ]
                translations = []
                for i, item in enumerate(user_json["segments"]):
                    src = item["text"]
                    vi = sample_vi[i % len(sample_vi)]
                    if any(m in src for m in ("不", "没", "别", "別")) and not any(v in vi.lower() for v in ("không", "đừng", "chưa")):
                        vi = f"Đừng nghĩ rằng {vi.lower()}"
                    translations.append({"index": item["index"], "translated": vi})
                resp = {
                    "choices": [{
                        "message": {"content": json.dumps({"translations": translations}, ensure_ascii=False)}
                    }]
                }
                body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.endswith("/audio/speech"):
                with lock:
                    stats["tts_calls"] += 1
                text = payload["input"]
                with tempfile.TemporaryDirectory() as td:
                    tmp = Path(td) / "speech.wav"
                    with tts_lock:
                        piper(text, "vi", tmp)
                    wav_bytes = tmp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_bytes)))
                self.end_headers()
                self.wfile.write(wav_bytes)
                return

            self.send_response(404)
            self.end_headers()

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", stats


def build_speech_fixture(piper_model: Path, out_mp4: Path) -> int:
    from python_worker_sdk.piper_local import LocalPiper

    piper = LocalPiper({"vi": piper_model})
    with tempfile.TemporaryDirectory() as tmp:
        raw_wav = Path(tmp) / "speech.wav"
        piper("Xin chào Việt Nam, kiểm tra hệ thống lồng tiếng Rust", "vi", raw_wav)
        with wave.open(str(raw_wav), "rb") as w:
            speech_secs = max(2, (w.getnframes() + w.getframerate() - 1) // w.getframerate())
        total_secs = speech_secs * 2
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"testsrc2=s=640x360:r=25:d={total_secs}",
                "-f", "wav", "-i", str(raw_wav),
                "-af", f"adelay={speech_secs * 1000}:all=1,apad",
                "-map", "0:v:0", "-map", "1:a:0",
                "-t", str(total_secs),
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "48000", "-ac", "2",
                str(out_mp4),
            ],
            check=True,
        )
        return total_secs


def verify_output_media(workspace: Path, detail: dict, want_width=640, want_height=360, dubbed=False, job_id=""):
    lanes = detail["lanes"]
    assert lanes and lanes[0]["state"] == "ready_local", f"lane not ready_local: {lanes}"
    assert lanes[0]["has_final"] is True
    # Locate the latest finalized MP4 in attempts/ (highest mtime among multi-stream MP4s with audio).
    candidates = []
    for p in workspace.glob("attempts/*/*/*/output.mp4"):
        probe = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,sample_rate,channels", "-of", "json", str(p)]
        ))
        streams = probe["streams"]
        if any(s["codec_type"] == "audio" for s in streams) and any(s["codec_type"] == "video" for s in streams):
            candidates.append((p.stat().st_mtime, p, probe))
    assert candidates, "no finalized MP4 with video+audio found"
    _, final_mp4, probe = max(candidates, key=lambda x: x[0])
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    assert (v["width"], v["height"]) == (want_width, want_height), f"geometry mismatch: {v}"
    assert v["codec_name"] == "h264" and a["codec_name"] == "aac", probe
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(final_mp4), "-f", "null", "-"], check=True)
    pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(final_mp4), "-map", "0:a:0", "-f", "s16le", "-ar", "16000", "-ac", "1", "-"])
    assert any(pcm), f"output audio is completely silent for {job_id}"
    if dubbed:
        assert len(pcm) > 32000
    thumbs = sorted(workspace.glob("attempts/*/*/*/output.jpg"), key=lambda p: p.stat().st_mtime)
    assert thumbs, "missing thumbnail.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(thumbs[-1]), "-f", "null", "-"], check=True)
    return final_mp4


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--engine-bin", required=True, type=Path)
    p.add_argument("--control-plane", required=True, type=Path)
    p.add_argument("--worker-bin", required=True, type=Path)
    p.add_argument("--model", required=True, type=Path)
    p.add_argument("--vad", required=True, type=Path)
    p.add_argument("--punc", required=True, type=Path)
    p.add_argument("--piper-vi", required=True, type=Path)
    p.add_argument("--source-mp4", type=Path)
    p.add_argument("--save-out", type=Path)
    args = p.parse_args()

    pg_env = os.environ.copy()
    with tempfile.TemporaryDirectory(prefix="pgrust-rust-e2e-") as tmp:
        root = Path(tmp)
        pgdata = root / "pgdata"
        workspace = root / "workspace"
        sources = root / "sources"
        workspace.mkdir()
        sources.mkdir()

        if args.source_mp4:
            fixture = sources / "source_speech.mp4"
            shutil.copyfile(args.source_mp4, fixture)
            probe = json.loads(subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "stream=width,height:format=duration", "-of", "json", str(fixture)]
            ))
            v0 = next(s for s in probe["streams"] if "width" in s)
            want_w, want_h = int(v0["width"]), int(v0["height"])
            print(f"Using real speech fixture: {args.source_mp4.name} ({float(probe['format']['duration']):.2f}s, {want_w}x{want_h})")
        else:
            fixture = sources / "speech_640x360.mp4"
            t_fix0 = time.perf_counter()
            total_secs = build_speech_fixture(args.piper_vi, fixture)
            want_w, want_h = 640, 360
            print(f"Prepared real speech fixture ({total_secs}s, 640x360) in {time.perf_counter() - t_fix0:.2f}s")

        subprocess.run([str(args.engine_bin / "initdb"), "-D", str(pgdata), "-U", "postgres", "--auth=trust"],
                       check=True, stdout=subprocess.DEVNULL, env=pg_env)
        pg_port = free_port()
        pg_log = root / "pgrust.log"
        pg_proc = subprocess.Popen(
            [str(args.engine_bin / "postgres"), "-D", str(pgdata), "-h", "127.0.0.1", "-p", str(pg_port),
             "-k", str(pgdata), "-c", "io_method=sync", "-c", "max_stack_depth=60000"],
            stdout=pg_log.open("wb"), stderr=subprocess.STDOUT, env=pg_env,
        )
        cp_proc = None
        workers = []
        sidecar = None
        try:
            psql = str(args.engine_bin / "psql")
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if subprocess.run([psql, "-h", "127.0.0.1", "-p", str(pg_port), "-U", "postgres", "-d", "postgres", "-c", "SELECT 1"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=pg_env).returncode == 0:
                    break
                time.sleep(0.1)
            for mig in sorted((ROOT / "migrations").glob("*.sql")):
                subprocess.run([psql, "-h", "127.0.0.1", "-p", str(pg_port), "-U", "postgres", "-d", "postgres",
                                "-v", "ON_ERROR_STOP=1", "-f", str(mig)], check=True, stdout=subprocess.DEVNULL, env=pg_env)

            sidecar, ai_url, stats = start_sidecars((args.model, args.vad, args.punc), args.piper_vi)
            cp_port = free_port()
            op_tok = secrets.token_hex(32)
            wk_tok = secrets.token_hex(32)
            cp_env = {
                **pg_env,
                "PGRUST_BIND": f"127.0.0.1:{cp_port}",
                "PGRUST_STORE": "postgres",
                "PGRUST_DATABASE_URL": f"postgres://postgres@127.0.0.1:{pg_port}/postgres?sslmode=disable",
                "PGRUST_ARTIFACT_ROOT": str(workspace),
                "PGRUST_OPERATOR_TOKEN": op_tok,
                "PGRUST_WORKER_TOKEN": wk_tok,
            }
            cp_proc = subprocess.Popen([str(args.control_plane)], env=cp_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            cp_url = f"http://127.0.0.1:{cp_port}"
            wait_http(f"{cp_url}/health")

            for i in range(2):
                w = subprocess.Popen(
                    [
                        str(args.worker_bin),
                        "--control-plane", cp_url,
                        "--token", wk_tok,
                        "--worker-id", f"rust-w-{i}",
                        "--workspace", str(workspace),
                        "--source-root", str(sources),
                        "--stt-url", f"{ai_url}/stt",
                        "--translate-url", f"{ai_url}/v1",
                        "--tts-url", ai_url,
                        "--threads", "2",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=None,
                )
                workers.append(w)

            # 1) Full tts_dubbed job through Rust workers + pgrust
            t0 = time.perf_counter()
            api_json(cp_url, "POST", "/v1/jobs", op_tok, {
                "job_id": "rust_e2e_dubbed",
                "source_url": fixture.name,
                "title": "Rust E2E Dubbed",
                "target_languages": ["vi"],
                "num_chunks": 2,
                "workflow_mode": "tts_dubbed",
            })
            while True:
                _, detail = api_json(cp_url, "GET", "/v1/jobs/rust_e2e_dubbed", op_tok)
                if detail["job"]["status"] == "ready_local" and detail["job"]["thumbnail_state"] == "done":
                    break
                if detail["job"]["status"] == "failed":
                    events = api_json(cp_url, "GET", "/v1/jobs/rust_e2e_dubbed/events", op_tok)[1]
                    for idx, wk in enumerate(workers):
                        if wk.poll() is not None or wk.stderr:
                            pass
                    raise RuntimeError(f"job failed: {detail} events={events[-5:] if isinstance(events, list) else events}")
                assert time.perf_counter() - t0 < 120, f"timeout waiting for job: {detail}"
                time.sleep(0.15)
            dubbed_elapsed = time.perf_counter() - t0
            final_mp4 = verify_output_media(workspace, detail, want_w, want_h, dubbed=True, job_id="rust_e2e_dubbed")
            if args.save_out:
                args.save_out.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(final_mp4, args.save_out / "rust_e2e_dubbed.mp4")
            print(f"Rust E2E tts_dubbed PASS in {dubbed_elapsed:.2f}s -> {final_mp4.name} ({final_mp4.stat().st_size} bytes), ai_calls={stats}")

            # 2) Subtitle-only job with SIGKILL mid-flight on worker 0 (verify worker 1 finishes cleanly)
            t1 = time.perf_counter()
            api_json(cp_url, "POST", "/v1/jobs", op_tok, {
                "job_id": "rust_e2e_sub_crash",
                "source_url": fixture.name,
                "title": "Rust E2E Sub Crash",
                "target_languages": ["vi"],
                "num_chunks": 2,
                "workflow_mode": "subtitle_only",
            })
            time.sleep(0.4)
            workers[0].send_signal(signal.SIGKILL)
            workers[0].wait()
            while True:
                _, detail2 = api_json(cp_url, "GET", "/v1/jobs/rust_e2e_sub_crash", op_tok)
                if detail2["job"]["status"] == "ready_local" and detail2["job"]["thumbnail_state"] == "done":
                    break
                if detail2["job"]["status"] == "failed":
                    raise RuntimeError(f"crash recovery job failed: {detail2}")
                assert time.perf_counter() - t1 < 120, f"timeout waiting for crash job: {detail2}"
                time.sleep(0.15)
            sub_elapsed = time.perf_counter() - t1
            final_sub = verify_output_media(workspace, detail2, want_w, want_h, dubbed=False, job_id="rust_e2e_sub_crash")
            if args.save_out:
                shutil.copyfile(final_sub, args.save_out / "rust_e2e_sub.mp4")
            print(f"Rust E2E subtitle_only + worker SIGKILL PASS in {sub_elapsed:.2f}s -> {final_sub.stat().st_size} bytes, ai_calls={stats}")
        finally:
            for w in workers:
                if w.poll() is None:
                    w.terminate()
                    try:
                        w.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        w.kill()
            if cp_proc and cp_proc.poll() is None:
                cp_proc.terminate()
                cp_proc.wait(timeout=3)
            if sidecar:
                sidecar.shutdown()
            pg_proc.terminate()
            pg_proc.wait(timeout=5)


if __name__ == "__main__":
    main()
