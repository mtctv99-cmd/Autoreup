"""Loopback-only warm FunASR STT endpoint for the Rust media worker.

One inference at a time. Busy requests return 429 without a server-side queue.
Disconnecting a client cannot interrupt an in-flight PyTorch inference. Its result
is discarded on write failure and never committed by this service.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import threading
import wave

ENGINE = "funasr_local"


def validate_bind_and_root(host, artifact_root):
    if not ipaddress.ip_address(host).is_loopback or ":" in host:
        raise ValueError("FunASR service requires an IPv4 loopback address")
    root = Path(artifact_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("artifact root must be a directory")
    return root


def make_server(host, port, *, artifact_root, recognize, device="cpu", ncpu=2,
                model_paths=None):
    root = validate_bind_and_root(host, artifact_root)
    busy = threading.Lock()
    identity = dict(engine=ENGINE, ready=True, vad=True, punctuation=True,
                    sentence_timestamp=True, batch_size_s=30,
                    device=device, ncpu=ncpu, max_concurrency=1,
                    models=model_paths or {}, artifact_root=str(root))

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_):
            pass

        def reply(self, status, body):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                if status == 429:
                    self.send_header("Retry-After", "1")
                self.end_headers()
                self.wfile.write(data)
            except (ConnectionError, TimeoutError):
                pass
            self.close_connection = True

        def do_GET(self):
            self.reply(200, identity) if self.path == "/health" else self.reply(404, {"error": "not_found"})

        def do_POST(self):
            if self.path != "/stt":
                return self.reply(404, {"error": "not_found"})
            try:
                if self.headers.get("Transfer-Encoding"):
                    raise ValueError("chunked bodies unsupported")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    raise ValueError("invalid body length")
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("incomplete request")
                payload = json.loads(raw)
                wav = Path(payload["wav_path"]).resolve(strict=True)
                if not wav.is_relative_to(root) or not wav.is_file():
                    raise ValueError("audio must be inside artifact root")
                with wave.open(str(wav), "rb") as audio:
                    if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) != (1, 2, 16000, "NONE"):
                        raise ValueError("audio must be mono PCM16 16 kHz WAV")
            except (ValueError, TypeError, KeyError, OSError, EOFError, wave.Error):
                return self.reply(400, {"error": "invalid_audio_request"})
            if not busy.acquire(blocking=False):
                return self.reply(429, {"error": "stt_busy", "engine": ENGINE})
            try:
                segments = recognize(wav)
                self.reply(200, dict(engine=ENGINE, time_base="relative", segments=segments))
            except Exception:
                # No alternate model or engine is attempted after inference failure.
                self.reply(500, {"error": "funasr_inference_failed", "engine": ENGINE})
            finally:
                busy.release()

    return ThreadingHTTPServer((host, port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("model", "vad-model", "punc-model", "artifact-root"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=18081, type=int)
    parser.add_argument("--device", default="cpu", choices=("cpu", "cuda", "cuda:0"))
    parser.add_argument("--ncpu", default=2, type=int)
    args = parser.parse_args(argv)
    if args.ncpu < 1:
        parser.error("ncpu must be positive")
    validate_bind_and_root(args.host, args.artifact_root)
    model_paths = {name: str(getattr(args, name).resolve(strict=True))
                   for name in ("model", "vad_model", "punc_model")}
    # All three snapshots are local and required. Never download or switch engine.
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "FUNASR_MODELSCOPE_LOCAL_ONLY", "TORCH_FORCE_WEIGHTS_ONLY_LOAD"):
        os.environ[name] = "1"
    if args.device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    from .funasr_local import LocalFunASR
    model = LocalFunASR(args.model, args.vad_model, args.punc_model,
                        device=args.device, ncpu=args.ncpu)
    server = make_server(args.host, args.port, artifact_root=args.artifact_root,
                         recognize=model, device=args.device, ncpu=args.ncpu,
                         model_paths=model_paths)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
