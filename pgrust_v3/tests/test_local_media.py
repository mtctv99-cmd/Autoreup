from contextlib import redirect_stderr
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from python_worker_sdk.models import ClaimedTask, CommitResult, PermanentTaskError

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def claim(stage="job_init", task_id=1, chunk=None, payload=None, language=None):
    if payload is None:
        payload = {"source_path": "fixture.mp4", "num_chunks": 2}
    return ClaimedTask(task_id, "job-1", stage, (language or "vi") if stage != "job_init" else "",
                       chunk, None, "unused", 1, str(UUID(int=task_id)), 1, 60, 0, 0.0, payload)


class DirectContext:
    is_aborted = False

    def register_process(self, proc):
        pass


@unittest.skipUnless(FFMPEG and FFPROBE, "local ffmpeg and ffprobe required")
class LocalMediaTests(unittest.TestCase):
    def setUp(self):
        from python_worker_sdk import local_media

        self.media = local_media
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "workspace with spaces"
        self.work.mkdir()
        self.worker = local_media.LocalMediaWorker(self.work)
        self.ctx = DirectContext()

    def inspect(self, path):
        return json.loads(subprocess.check_output([
            FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
        ]))

    def dispatch(self, task):
        result = self.worker(task, self.ctx)
        self.assertEqual(result, CommitResult(artifacts=result.artifacts))
        return result.artifacts

    def render(self):
        self.assertEqual(self.dispatch(claim()), {"kind": "initialized"})
        inputs = []
        for index in range(2):
            artifact = self.dispatch(claim("overlay_chunk", index + 2, index))
            self.assertEqual(artifact["kind"], "rendered_chunk")
            self.assertTrue((self.work / artifact["path"]).is_file())
            inputs.append(artifact["path"])
        final = self.dispatch(claim("final_concat", 4, payload={"inputs": inputs}))
        self.assertEqual(final, {"kind": "finalized",
                                "path": "attempts/4/1/00000000-0000-0000-0000-000000000004/output.mp4"})
        return self.work / final["path"]

    def test_fixture_encodes_real_chunks_and_concatenates_captions_in_order(self):
        self.assertEqual(self.media.LOCAL_STAGES, ("job_init", "overlay_chunk", "final_concat"))
        final = self.render()
        info = self.inspect(final)
        self.assertEqual([s["codec_name"] for s in info["streams"]], ["h264", "aac", "mov_text"])
        self.assertAlmostEqual(float(info["format"]["duration"]), 4.0, delta=0.12)
        video = info["streams"][0]
        self.assertEqual((video["width"], video["height"], video["avg_frame_rate"]), (320, 180, "24/1"))
        subprocess.run([FFMPEG, "-v", "error", "-xerror", "-i", str(final), "-f", "null", "-"], check=True)
        captions = subprocess.check_output([FFMPEG, "-v", "error", "-i", str(final), "-map", "0:s:0",
                                            "-f", "srt", "pipe:1"]).decode()
        self.assertIn("Fixture vi chunk 1", captions)
        self.assertLess(captions.index("Fixture vi chunk 1"), captions.index("Fixture vi chunk 2"))

    def test_source_and_mock_modes_stage_authorized_mp4_and_differ_in_audio_and_captions(self):
        sources = self.root / "source with spaces"
        sources.mkdir()
        video = sources / "fixture.mp4"
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x120:r=24:d=4",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=4", "-c:v", "libx264",
                        "-c:a", "aac", str(video)], check=True)
        for mode in ("source", "mock"):
            with self.subTest(mode=mode):
                self.work = self.root / mode
                self.work.mkdir()
                self.worker = self.media.LocalMediaWorker(self.work, mode=mode, source_root=sources)
                final = self.render()
                info = self.inspect(final)
                self.assertEqual([s["codec_type"] for s in info["streams"]],
                                 ["video", "audio"] + (["subtitle"] if mode == "mock" else []))
                audio = subprocess.check_output([FFMPEG, "-v", "error", "-i", str(final), "-map", "0:a:0",
                                                 "-f", "s16le", "pipe:1"])
                self.assertEqual(any(audio), mode == "mock")
                if mode == "mock":
                    caption = subprocess.check_output([FFMPEG, "-v", "error", "-i", str(final), "-map", "0:s:0",
                                                       "-f", "srt", "pipe:1"])
                    self.assertIn(b"mock_stt / mock_translate / mock_tts", caption)

    def test_rejects_unconfigured_sources_and_invalid_chunks(self):
        for source in ("../fixture.mp4", r"C:\fixture.mp4", "https://example.net/video.mp4", "other.mp4"):
            with self.subTest(source=source), self.assertRaises(PermanentTaskError):
                self.dispatch(claim(payload={"source_path": source, "num_chunks": 2}))
        self.dispatch(claim())
        with self.assertRaises(PermanentTaskError):
            self.dispatch(claim("overlay_chunk", 2, 2))
        self.assertFalse((self.work / "attempts").exists())

    def test_claim_output_path_must_match_attempt(self):
        self.dispatch(claim())
        task = claim("overlay_chunk", 2, 0)
        payload = {**task.payload, "output_path": "../../elsewhere.mp4"}
        with self.assertRaises(PermanentTaskError):
            self.dispatch(replace(task, payload=payload))
        self.assertFalse((self.work / "attempts").exists())

    def test_slices_fixture_at_non_even_frame_counts(self):
        payload = {"source_path": "fixture.mp4", "num_chunks": 7}
        self.dispatch(claim(payload=payload))
        inputs = []
        for index in range(7):
            artifact = self.dispatch(claim("overlay_chunk", index + 2, index, payload=payload))
            inputs.append(artifact["path"])
        final = self.dispatch(claim("final_concat", 9, payload={"inputs": inputs}))
        self.assertAlmostEqual(float(self.inspect(self.work / final["path"])["streams"][0]["duration"]),
                               4.0, delta=0.042)

    def test_rejects_bad_attempt_paths_and_does_not_publish_corrupt_chunks(self):
        with self.assertRaises(PermanentTaskError):
            self.dispatch(replace(claim("overlay_chunk", 2, 0), lease_id="../../bad"))
        with self.assertRaises(PermanentTaskError):
            self.dispatch(claim("final_concat", 4, payload={"inputs": ["../../fixture.mp4"]}))
        chunk = "attempts/2/1/00000000-0000-0000-0000-000000000002/output.mp4"
        wrong_file = self.work / chunk
        wrong_file.parent.mkdir(parents=True)
        wrong_file.write_bytes(b"not a real MP4")
        with self.assertRaises(PermanentTaskError):
            self.dispatch(claim("final_concat", 4, payload={"inputs": [chunk]}))
        self.assertFalse((self.work / "attempts/4").exists())

    def test_rejects_chunk_with_valid_mp4_headers_but_broken_media_packets(self):
        self.dispatch(claim())
        artifact = self.dispatch(claim("overlay_chunk", 2, 0))
        chunk = self.work / artifact["path"]
        packets = json.loads(subprocess.check_output([FFPROBE, "-v", "error", "-select_streams", "v:0",
                                                     "-show_packets", "-of", "json", str(chunk)]))["packets"]
        start, size = (int(packets[-1][key]) for key in ("pos", "size"))
        with chunk.open("r+b") as media:
            media.seek(start)
            media.write(bytes(size))
        with self.assertRaises(PermanentTaskError):
            self.dispatch(claim("final_concat", 4, payload={"inputs": [artifact["path"]]}))
        self.assertEqual(list((self.work / "attempts/4").rglob("output.mp4")), [])

    def test_rejects_workspace_attempt_links(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.dispatch(claim())
        link = self.work / "attempts"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(outside)],
                           check=True, capture_output=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(PermanentTaskError):
            self.dispatch(claim("overlay_chunk", 2, 0))
        self.assertEqual(list(outside.iterdir()), [])

    def test_rejects_source_link_outside_allowlist_root(self):
        sources = self.root / "sources"
        sources.mkdir()
        outside = self.root / "unapproved.mp4"
        outside.write_bytes(b"do not inspect")
        os.link(outside, sources / "fixture.mp4")
        self.worker = self.media.LocalMediaWorker(self.work, mode="source", source_root=sources)
        with self.assertRaisesRegex(PermanentTaskError, "link"):
            self.dispatch(claim())


class LocalMediaCliTests(unittest.TestCase):
    def test_cli_refuses_external_api_and_does_not_use_proxy_or_follow_redirect(self):
        from python_worker_sdk.local_media import main

        with tempfile.TemporaryDirectory() as directory:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
                main(["--workspace", directory, "--api-url", "http://example.net:8000", "--drain"])
            self.assertEqual(result.exception.code, 2)
            seen = []

            class Redirect(BaseHTTPRequestHandler):
                def do_POST(self):
                    seen.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                    self.send_response(307)
                    self.send_header("Location", "/must-not-follow")
                    self.end_headers()

                def log_message(self, format, *args):
                    pass

            if not FFMPEG or not FFPROBE:
                self.skipTest("local ffmpeg and ffprobe required")
            with HTTPServer(("127.0.0.1", 0), Redirect) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    env = {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
                           "NO_PROXY": "", "no_proxy": ""}
                    with patch.dict(os.environ, env):
                        cli = subprocess.run([sys.executable, "-m", "python_worker_sdk.local_media", "--workspace",
                                              directory, "--api-url", f"http://127.0.0.1:{server.server_port}", "--drain"],
                                             capture_output=True, text=True, timeout=15)
                finally:
                    server.shutdown()
                    thread.join()
            self.assertNotEqual(cli.returncode, 0)
            self.assertIn("HTTP 307", cli.stderr)
            self.assertEqual([path for path, _ in seen], ["/internal/workers/claim"])
            self.assertEqual(json.loads(seen[0][1])["max_tasks"], 1)


if __name__ == "__main__":
    unittest.main()
