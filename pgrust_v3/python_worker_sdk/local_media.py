"""CPU-only v1 graph worker for synthetic or authorized local MP4s.

Use a private workspace and identical config across its workers. Keep the
approved source unchanged while its jobs run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .loopback_client import _LoopbackClient
from .media_paths import _ATTEMPT, _attempt_path, _checked_path, _configured_root, _source_parts
from .models import ClaimedTask, CommitResult, PermanentTaskError, WorkerConfig
from .runner import TaskContext, WorkerRunner

LOCAL_STAGES = ("job_init", "overlay_chunk", "final_concat")
_MODES = ("fixture", "mock", "source")
_MOV = ("-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0")
_FPS = 24
_WIDTH, _HEIGHT = 320, 180


class LocalMediaWorker:
    def __init__(
        self, workspace: str | Path, *, mode: str = "fixture", source_path: str = "fixture.mp4",
        source_root: str | Path | None = None, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
        threads: int = 1,
    ) -> None:
        if mode not in _MODES or (mode == "fixture") != (source_root is None):
            raise ValueError("fixture takes no source root; mock and source require one")
        if type(threads) is not int or threads < 1:
            raise ValueError("threads must be positive")
        self.mode = mode
        self.source_path = source_path
        self.source_parts = _source_parts(source_path)
        self.workspace = _configured_root(workspace, create=True)
        self.source_root = _configured_root(source_root) if source_root is not None else None
        if self.source_root is not None and (self.workspace.is_relative_to(self.source_root)
                                             or self.source_root.is_relative_to(self.workspace)):
            raise ValueError("source root and workspace must be separate")
        self.ffmpeg = self._binary(ffmpeg)
        self.ffprobe = self._binary(ffprobe)
        self.threads = str(threads)

    @staticmethod
    def _binary(command: str) -> str:
        path = shutil.which(command)
        if not path or Path(path).suffix.lower() in (".bat", ".cmd"):
            raise ValueError(f"local FFmpeg executable not found: {command}")
        resolved = str(Path(path).resolve(strict=True))
        if resolved.startswith(("//", "\\\\")):
            raise ValueError("FFmpeg executables must be local")
        return resolved

    def _run(self, ctx: TaskContext, args: list[str]) -> bytes:
        if ctx.is_aborted:
            raise RuntimeError("local media lease aborted")
        with subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.workspace, start_new_session=os.name == "posix",
        ) as proc:
            try:
                ctx.register_process(proc)
                output, errors = proc.communicate(timeout=300)
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
        if ctx.is_aborted:
            raise RuntimeError("local media lease aborted")
        if proc.returncode or errors:
            detail = " | ".join(errors.decode(errors="replace").splitlines())[:800]
            raise PermanentTaskError(f"local media tool failed: {detail or proc.returncode}")
        return output

    def _encode(self, ctx: TaskContext, *args: str) -> None:
        self._run(ctx, [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
                        "-filter_threads", self.threads, *args])

    def _probe(self, ctx: TaskContext, path: Path) -> list[dict[str, Any]]:
        info = json.loads(self._run(ctx, [self.ffprobe, "-v", "error", *_MOV, "-count_packets",
                                         "-show_entries", "format=format_name:stream=codec_type,codec_name,width,height,"
                                         "pix_fmt,duration,nb_read_packets,sample_rate,channels:stream_disposition=attached_pic",
                                         "-of", "json", str(path)]))
        streams = info.get("streams", [])
        if ("mp4" not in info.get("format", {}).get("format_name", "").split(",") or not streams):
            raise PermanentTaskError("expected a readable MP4")
        return streams

    @staticmethod
    def _duration(video: dict[str, Any]) -> float:
        try:
            duration = float(video["duration"])
            if math.isfinite(duration) and duration > 0:
                return duration
        except (KeyError, TypeError, ValueError):
            pass
        raise PermanentTaskError("MP4 requires a timed video stream")

    def _source_info(self, ctx: TaskContext, path: Path) -> tuple[int, bool]:
        streams = self._probe(ctx, path)
        video = next((s for s in streams if s["codec_type"] == "video"), {})
        if video.get("disposition", {}).get("attached_pic") or not video.get("nb_read_packets"):
            raise PermanentTaskError("MP4 requires primary motion video")
        return round(self._duration(video) * _FPS), any(s["codec_type"] == "audio" for s in streams)

    def _verify(self, ctx: TaskContext, path: Path, frames: int | None = None) -> int:
        streams = self._probe(ctx, path)
        captions = self.mode != "source"
        codecs = ["h264", "aac"] + (["mov_text"] if captions else [])
        if [s.get("codec_name") for s in streams] != codecs:
            raise PermanentTaskError("MP4 output has unexpected codecs")
        video, audio = streams[:2]
        actual = int(video.get("nb_read_packets", 0))
        if (actual < 1 or (frames is not None and actual != frames)
                or abs(self._duration(video) - actual / _FPS) > 1 / _FPS
                or (video.get("width"), video.get("height"), video.get("pix_fmt")) != (_WIDTH, _HEIGHT, "yuv420p")
                or (audio.get("sample_rate"), audio.get("channels")) != ("48000", 1)
                or not audio.get("nb_read_packets") or (captions and not streams[2].get("nb_read_packets"))):
            raise PermanentTaskError("MP4 output has invalid size, duration or packet data")
        return actual

    def _stage_source(self, ctx: TaskContext, staged: Path, count: int) -> None:
        with tempfile.TemporaryDirectory(dir=staged.parent) as temp:
            pending = Path(temp) / "source.mp4"
            if self.source_root is None:
                self._encode(ctx, "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4",
                             "-f", "lavfi", "-i", "sine=f=440:r=48000:d=4",
                             "-c:v", "libx264", "-threads:v", self.threads, "-preset", "veryfast",
                             "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(pending))
            else:
                approved = _checked_path(self.source_root, self.source_parts)
                shutil.copyfile(approved, pending)
            frames, _ = self._source_info(ctx, pending)
            if frames < count:
                raise PermanentTaskError("need at least one output frame per chunk")
            if ctx.is_aborted:
                raise RuntimeError("local media lease aborted")
            os.replace(pending, staged)

    def _render(self, task: ClaimedTask, ctx: TaskContext, staged: Path, count: int, pending: Path) -> None:
        frames, audio = self._source_info(ctx, staged)
        if frames < count:
            raise PermanentTaskError("need at least one output frame per chunk")
        index = task.chunk_index
        assert index is not None  # Validated by __call__.
        start = frames * index // count
        length = frames * (index + 1) // count - start
        seconds = length / _FPS
        args = ["-ss", f"{start / _FPS:.9f}", *_MOV, "-threads", self.threads, "-i", str(staged)]
        audio_map = "0:a:0"
        if self.mode == "mock" or not audio:
            tone = "sine=f=660:r=48000" if self.mode == "mock" else "anullsrc=r=48000:cl=mono"
            args += ["-f", "lavfi", "-i", tone]
            audio_map = "1:a:0"
        maps = ["-map", "0:v:0", "-map", audio_map]
        if self.mode != "source":
            title = "Fixture" if self.mode == "fixture" else "mock_stt / mock_translate / mock_tts"
            millis = min(round(seconds * 1000), 2000)
            # ponytail: fixed synthetic cue per chunk; add timed transcripts with real providers outside v1.
            cue = pending.with_suffix(".srt")
            cue.write_text(f"1\n00:00:00,000 --> 00:00:{millis // 1000:02d},{millis % 1000:03d}\n"
                           f"{title} {task.language} chunk {index + 1}\n", encoding="ascii")
            args += ["-protocol_whitelist", "file", "-f", "srt", "-i", str(cue)]
            maps += ["-map", f"{2 if audio_map == '1:a:0' else 1}:s:0", "-c:s", "mov_text"]
        self._encode(ctx, *args, *maps, "-t", f"{seconds:.9f}", "-map_metadata", "-1", "-map_chapters", "-1",
                     "-vf", "fps=24,scale=320:180:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                     "pad=320:180:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p",
                     "-af", "apad", "-c:v", "libx264", "-threads:v", self.threads, "-preset", "veryfast",
                     "-bf", "0", "-c:a", "aac", "-ar", "48000", "-ac", "1",
                     "-movflags", "+faststart", str(pending))
        self._verify(ctx, pending, length)

    def _artifact_inputs(self, task: ClaimedTask, ctx: TaskContext, inputs: list[str], field="input_artifacts") -> list[Path]:
        refs = task.payload.get(field)
        if field in task.payload and (not isinstance(refs, list) or len(refs) != len(inputs)):
            raise PermanentTaskError("missing verified artifact references")
        paths = []
        for index, key in enumerate(inputs):
            path = _checked_path(self.workspace, key.split("/"))
            if refs is not None:
                ref = refs[index]
                if (not isinstance(ref, dict) or ref.get("path") != key
                        or type(ref.get("size_bytes")) is not int or ref["size_bytes"] != path.stat().st_size
                        or not 0 < ref["size_bytes"] <= 8 * 1024**3
                        or not isinstance(ref.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", ref["sha256"])):
                    raise PermanentTaskError("invalid artifact checksum reference")
                digest = hashlib.sha256()
                left = ref["size_bytes"] + 1
                with path.open("rb") as stream:
                    while left and (data := stream.read(min(left, 1024**2))):
                        if ctx.is_aborted:
                            raise RuntimeError("local media lease aborted")
                        left -= len(data)
                        digest.update(data)
                if left != 1 or digest.hexdigest() != ref["sha256"]:
                    raise PermanentTaskError("artifact checksum mismatch")
            paths.append(path)
        return paths

    def _concat_inputs(self, task: ClaimedTask, ctx: TaskContext) -> list[tuple[str, int]]:
        inputs = task.payload.get("inputs")
        output = _attempt_path(task)
        if (not isinstance(inputs, list) or not 1 <= len(inputs) <= 128
                or any(not isinstance(p, str) or not _ATTEMPT.fullmatch(p) or p == output for p in inputs)
                or len(set(inputs)) != len(inputs)):
            raise PermanentTaskError("invalid final concat inputs")
        return [(key, self._verify(ctx, path)) for key, path in zip(inputs, self._artifact_inputs(task, ctx, inputs))]

    def __call__(self, task: ClaimedTask, ctx: TaskContext) -> CommitResult:
        if (task.stage not in LOCAL_STAGES or task.segment_index is not None
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task.job_id)
                or not isinstance(task.payload, dict)):
            raise PermanentTaskError("invalid v1 local media task")
        relative = _attempt_path(task)
        if task.payload.get("output_path", relative) != relative:
            raise PermanentTaskError("claim output path does not match task attempt")
        if task.stage == "job_init":
            if task.language != "" or task.chunk_index is not None:
                raise PermanentTaskError("job_init requires no lane or chunk")
        elif not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", task.language):
            raise PermanentTaskError("invalid local media lane")
        if task.stage != "final_concat":
            count = task.payload.get("num_chunks")
            if (task.payload.get("source_path") != self.source_path
                    or type(count) is not int or not 1 <= count <= 128):
                raise PermanentTaskError("source path not allowlisted or invalid chunk count")
            if task.stage == "overlay_chunk" and (type(task.chunk_index) is not int or not 0 <= task.chunk_index < count):
                raise PermanentTaskError("invalid chunk index")
            key = hashlib.sha256(f"{task.job_id}/{self.mode}/{self.source_path}".encode("ascii")).hexdigest()
            staged = _checked_path(self.workspace, ["staged", key, "source.mp4"], create=task.stage == "job_init")
            if task.stage == "job_init":
                self._stage_source(ctx, staged, count)
                return CommitResult(artifacts={"kind": "initialized"})
        else:
            if task.chunk_index is not None:
                raise PermanentTaskError("final_concat requires no chunk index")
            inputs = self._concat_inputs(task, ctx)

        output = _checked_path(self.workspace, relative.split("/"), create=True)
        if output.exists():
            raise PermanentTaskError("attempt output already exists")
        with tempfile.TemporaryDirectory(dir=output.parent) as temp:
            pending = Path(temp) / "output.mp4"
            if task.stage == "overlay_chunk":
                self._render(task, ctx, staged, count, pending)
                kind = "rendered_chunk"
            else:
                # Place list at workspace root so FFmpeg's safe relative paths work on Windows and POSIX.
                with tempfile.NamedTemporaryFile(dir=self.workspace, suffix=".ffconcat", delete=False) as listing:
                    manifest = Path(listing.name)
                    for path, frames in inputs:
                        listing.write(f"file '{path}'\nduration {frames / _FPS:.9f}\n".encode("ascii"))
                try:
                    self._encode(ctx, "-protocol_whitelist", "file", "-format_whitelist", "concat,mov",
                                 "-f", "concat", "-safe", "1", "-i", str(manifest), "-map", "0",
                                 "-c", "copy", "-c:a", "aac", "-af", "aresample=async=1:first_pts=0",
                                 "-movflags", "+faststart", str(pending))
                finally:
                    manifest.unlink()
                self._verify(ctx, pending, sum(frames for _, frames in inputs))
                kind = "finalized"
            if ctx.is_aborted:
                raise RuntimeError("local media lease aborted")
            os.replace(pending, output)
        return CommitResult(artifacts={"kind": kind, "path": relative})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--mode", choices=_MODES, default="fixture")
    parser.add_argument("--source-path", default="fixture.mp4")
    parser.add_argument("--source-root")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--worker-id", default="local-cpu-media")
    parser.add_argument("--auth-token")
    parser.add_argument("--drain", action="store_true", help="Exit on first empty claim.")
    args = parser.parse_args(argv)
    try:
        client = _LoopbackClient(args.api_url, auth_token=args.auth_token)
        handler = LocalMediaWorker(args.workspace, mode=args.mode, source_path=args.source_path,
                                   source_root=args.source_root, ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
                                   threads=args.threads)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    runner = WorkerRunner(client=client, config=WorkerConfig(args.worker_id, list(LOCAL_STAGES), max_tasks=1),
                          handler=handler)
    try:
        if args.drain:
            while runner.run_once():
                pass
        else:
            runner.run_forever()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
