"""Live Playwright Chromium verification of fontend_v3 -> Vite proxy -> Rust control_plane -> malisper/pgrust."""

import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT.parent / "fontend_v3"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_http(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"timeout waiting for {url}")


def main():
    from playwright.sync_api import sync_playwright

    cp_port = free_port()
    pg_port = free_port()
    vite_port = free_port()
    op_tok = secrets.token_hex(32)
    wk_tok = secrets.token_hex(32)

    wsl_script = f"""
set -euo pipefail
ulimit -s 65520
export PATH="/tmp/autoreup-engine.vWPdqlRP/unpacked/pgrust-0.4-beta-linux-x86_64/bin:/usr/local/bin:/usr/bin:/bin"
export LD_LIBRARY_PATH="/tmp/autoreup-engine.vWPdqlRP/unpacked/pgrust-0.4-beta-linux-x86_64/lib:${{LD_LIBRARY_PATH:-}}"
PGDATA=$(mktemp -d /tmp/pgrust-ui-pg.XXXXXX)
WS=$(mktemp -d /tmp/pgrust-ui-ws.XXXXXX)
PGPID=""
CPPID=""
cleanup() {{
  [ -n "$CPPID" ] && kill -TERM "$CPPID" >/dev/null 2>&1 || true
  [ -n "$PGPID" ] && kill -TERM "$PGPID" >/dev/null 2>&1 || true
  rm -rf "$PGDATA" "$WS"
}}
trap cleanup EXIT
initdb -D "$PGDATA" -U postgres --auth=trust >/dev/null
postgres -D "$PGDATA" -h 127.0.0.1 -p {pg_port} -k "$PGDATA" -c io_method=sync -c max_stack_depth=60000 >"$PGDATA/pg.log" 2>&1 &
PGPID=$!
for _ in $(seq 1 50); do
  if psql -h 127.0.0.1 -p {pg_port} -U postgres -d postgres -c "SELECT 1" >/dev/null 2>&1; then break; fi
  sleep 0.1
done
cd /mnt/c/Users/MaiThanhChu/Desktop/reup/Autoreup/pgrust_v3
for f in migrations/*.sql; do
  psql -h 127.0.0.1 -p {pg_port} -U postgres -d postgres -v ON_ERROR_STOP=1 -f "$f" >/dev/null
done
PGRUST_BIND="127.0.0.1:{cp_port}" \
PGRUST_STORE="postgres" \
PGRUST_DATABASE_URL="postgres://postgres@127.0.0.1:{pg_port}/postgres?sslmode=disable" \
PGRUST_ARTIFACT_ROOT="$WS" \
PGRUST_OPERATOR_TOKEN="{op_tok}" \
PGRUST_WORKER_TOKEN="{wk_tok}" \
/tmp/autoreup-rust.Pt1otwQh/target/debug/control_plane &
CPPID=$!
wait "$CPPID"
"""

    wsl_proc = subprocess.Popen(
        ["wsl", "-e", "bash", "-lc", wsl_script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    vite_proc = None
    try:
        cp_url = f"http://127.0.0.1:{cp_port}"
        wait_http(f"{cp_url}/health", timeout=30.0)

        # Seed a real job via /api/v2/jobs
        req = urllib.request.Request(
            f"{cp_url}/api/v2/jobs",
            data=json.dumps({
                "job_id": "ui_smoke_1",
                "source_url": "demo_clip.mp4",
                "title": "UI Smoke Test Job",
                "num_chunks": 2,
                "target_languages": ["vi"],
                "workflow_mode": "subtitle_only",
            }).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-API-Key": op_tok},
        )
        with urllib.request.urlopen(req, timeout=10.0) as r:
            assert r.status == 201

        vite_env = {**os.environ, "VITE_BACKEND_PROXY_TARGET": cp_url}
        vite_bin = str(FRONTEND / "node_modules" / ".bin" / "vite.cmd")
        vite_proc = subprocess.Popen(
            [vite_bin, "--host", "127.0.0.1", "--port", str(vite_port), "--strictPort"],
            cwd=str(FRONTEND),
            env=vite_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        ui_url = f"http://127.0.0.1:{vite_port}"
        wait_http(ui_url, timeout=30.0)

        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        http_errors = []
        page_errors = []
        console_errors = []

        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=str(chrome) if chrome.is_file() else None,
                headless=True,
            )
            context = browser.new_context()
            page = context.new_page()
            page.add_init_script(f"sessionStorage.setItem('sever_api_key', {json.dumps(op_tok)});")
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on(
                "response",
                lambda res: http_errors.append((res.status, res.url))
                if "/api/" in res.url and res.status >= 400
                else None,
            )

            for route, wait_text in [
                ("/", None),
                ("/jobs", "ui_smoke_1"),
                ("/jobs/ui_smoke_1", "UI Smoke Test Job"),
                ("/settings", None),
                ("/upload-queue", None),
            ]:
                page.goto(f"{ui_url}{route}", wait_until="networkidle", timeout=20_000)
                if wait_text:
                    page.wait_for_timeout(500)
                    body_text = page.inner_text("body")
                    assert wait_text in body_text, f"route {route} missing {wait_text!r}; body={body_text[:400]!r}"
                else:
                    page.wait_for_timeout(600)

            browser.close()

        assert not http_errors, f"API HTTP errors in browser: {http_errors}"
        assert not page_errors, f"Uncaught page errors: {page_errors}"
        assert not console_errors, f"Console errors: {console_errors}"
        print(f"UI Smoke PASS: fontend_v3 (5 routes) -> Vite proxy ({ui_url}) -> Rust control_plane ({cp_url}) -> malisper/pgrust; 0 HTTP>=400, 0 console/page errors")
    finally:
        if vite_proc and vite_proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(vite_proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if wsl_proc.poll() is None:
            wsl_proc.terminate()
            try:
                wsl_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                wsl_proc.kill()


if __name__ == "__main__":
    main()
