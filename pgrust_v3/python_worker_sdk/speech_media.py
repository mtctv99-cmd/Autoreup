"""Local PCM and source-timeline contract for speech stages."""
from __future__ import annotations

import os
import re
import tempfile
import wave
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .chunking import DETECT, automatic_boundaries, timeline
from .local_media import LocalMediaWorker, _MOV
from .media_paths import _ATTEMPT, _attempt_path, _checked_path
from .models import CommitResult, PermanentTaskError
from .piper_local import speech_tempo, verify_speech_wav

SPEECH_STAGES = ("job_init", "audio_chunk", "stt", "overlay_chunk", "final_concat", "thumbnail")
_WAV_ATTEMPT = re.compile(_ATTEMPT.pattern.replace(r"\.mp4", r"\.wav"))


def recognize_chunk(wav: Path, start_ms: int, end_ms: int, recognize) -> list[dict]:
    if type(start_ms) is not int or type(end_ms) is not int or not 0 <= start_ms < end_ms:
        raise PermanentTaskError("invalid source timeline")
    duration = end_ms - start_ms
    try:
        with wave.open(str(wav), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) != (1, 2, 16000, "NONE"):
                raise PermanentTaskError("expected mono 16 kHz PCM16 WAV")
            frames = audio.getnframes()
            if frames != duration * 16:
                raise PermanentTaskError("WAV length does not match source interval")
            silence = True
            for offset in range(0, frames, 16000):
                count = min(16000, frames - offset)
                data = audio.readframes(count)
                if len(data) != count * 2:
                    raise PermanentTaskError("truncated WAV")
                silence = silence and not any(data)
    except (EOFError, OSError, wave.Error) as exc:
        raise PermanentTaskError("invalid PCM WAV") from exc
    if silence:
        return []

    segments = recognize(wav)
    if not isinstance(segments, list) or not segments or len(segments) > 2000:
        raise PermanentTaskError("STT requires review: missing or invalid transcript for non-silent PCM")
    result = []
    previous_end = 0
    for segment in segments:
        if not isinstance(segment, dict):
            raise PermanentTaskError("invalid STT segment")
        lo, hi, text = (segment.get(key) for key in ("start_ms", "end_ms", "text"))
        if (type(lo) is not int or type(hi) is not int or not previous_end <= lo < hi <= duration
                or not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 4096):
            raise PermanentTaskError("invalid STT timestamps or text")
        previous_end = hi
        result.append({"start_ms": start_ms + lo, "end_ms": start_ms + hi, "text": text.strip()})
    return result


def _srt_time(ms):
    seconds, millis = divmod(ms, 1000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


class LocalSpeechWorker(LocalMediaWorker):
    def __init__(self, workspace, *, source_root, source_path, recognize, translate=None, synthesize=None,
                 stt_profile="funasr_local", **tools):
        super().__init__(workspace, mode="source", source_root=source_root, source_path=source_path, **tools)
        if stt_profile not in ("funasr_local", "mock"):
            raise ValueError("unsupported local STT profile")
        self.stt_profile = stt_profile
        self.recognize = recognize
        self.translate = translate
        self.synthesize = synthesize

    def _synthesize(self, task, ctx, relative, lo, hi):
        transcript = task.payload.get("transcript")
        if task.payload.get("workflow_mode") != "tts_dubbed":
            raise PermanentTaskError("invalid TTS workflow mode")
        if transcript == {"kind": "no_speech"}:
            return CommitResult(artifacts=transcript)
        if not isinstance(transcript, dict) or transcript.get("kind") != "translated" or self.synthesize is None:
            raise PermanentTaskError("TTS requires translated cues and a voice")
        segments = transcript.get("segments")
        if not isinstance(segments, list) or not 1 <= len(segments) <= 2000 or hi - lo > 600_000:
            raise PermanentTaskError("invalid synthesis chunk")
        output = _checked_path(self.workspace, relative.split("/"), create=True)
        if output.exists():
            raise PermanentTaskError("attempt output already exists")
        with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
            pending = Path(tmp) / "output.wav"
            pos = lo
            with wave.open(str(pending), "wb") as combined:
                combined.setparams((1, 2, 16000, 0, "NONE", "not compressed"))

                def silence(ms):
                    for offset in range(0, ms, 1000):
                        combined.writeframesraw(bytes(min(1000, ms - offset) * 32))

                for segment in segments:
                    if ctx.is_aborted:
                        raise RuntimeError("synthesis lease aborted")
                    if not isinstance(segment, dict):
                        raise PermanentTaskError("invalid synthesis cue")
                    start, end, text = (segment.get(k) for k in ("start_ms", "end_ms", "text"))
                    if (type(start) is not int or type(end) is not int or not pos <= start < end <= hi
                            or not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 4096):
                        raise PermanentTaskError("invalid synthesis cue")
                    raw = Path(tmp) / "raw.wav"
                    fitted = Path(tmp) / "fit.wav"
                    self.synthesize(text, task.language, raw)
                    tempo = speech_tempo(verify_speech_wav(raw), end - start)
                    self._encode(ctx, "-protocol_whitelist", "file", "-f", "wav", "-i", str(raw),
                                 "-af", f"atempo={tempo:.9f}", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(fitted))
                    with wave.open(str(fitted), "rb") as speech:
                        frames = speech.getnframes()
                        if not 0 < frames <= (end - start) * 16:
                            raise PermanentTaskError("synthesized speech does not fit after tempo conversion")
                        silence(start - pos)
                        combined.writeframesraw(speech.readframes(frames))
                    pos = start + frames // 16
                    if frames % 16:
                        # Round each placement to milliseconds without shifting the following cue.
                        combined.writeframesraw(bytes((16 - frames % 16) * 2))
                        pos += 1
                    raw.unlink()
                    fitted.unlink()
                silence(hi - pos)
            if ctx.is_aborted:
                raise RuntimeError("synthesis lease aborted")
            os.replace(pending, output)
        return CommitResult(artifacts={"kind": "dubbed_audio", "path": relative, "size_bytes": output.stat().st_size})

    def _translation(self, task, ctx):
        transcript = task.payload.get("transcript")
        if task.payload.get("workflow_mode") not in ("subtitle_translated", "tts_dubbed"):
            raise PermanentTaskError("invalid translation mode")
        if transcript == {"kind": "no_speech"}:
            return CommitResult(artifacts=transcript)
        if not isinstance(transcript, dict) or transcript.get("kind") != "transcribed":
            raise PermanentTaskError("translation requires source transcript")
        segments = transcript.get("segments")
        if (not isinstance(segments, list) or not 1 <= len(segments) <= 2000
                or any(not isinstance(s, dict) or type(s.get("start_ms")) is not int
                       or type(s.get("end_ms")) is not int or not 0 <= s["start_ms"] < s["end_ms"]
                       or not isinstance(s.get("text"), str) or not s["text"].strip() for s in segments)):
            raise PermanentTaskError("invalid translation source")
        if self.translate is None:
            raise PermanentTaskError("translation provider not configured")
        if ctx.is_aborted:
            raise RuntimeError("translation lease aborted")
        texts = self.translate([s["text"] for s in segments], task.language)
        if (not isinstance(texts, list) or len(texts) != len(segments)
                or any(not isinstance(t, str) or not t.strip() or len(t.encode("utf-8")) > 4096 for t in texts)):
            raise PermanentTaskError("invalid translation provider output")
        return CommitResult(artifacts={"kind": "translated", "segments": [
            {"start_ms": s["start_ms"], "end_ms": s["end_ms"], "text": text.strip()}
            for s, text in zip(segments, texts)
        ]})

    def _native(self, ctx, path):
        streams = self._probe(ctx, path)
        video = [s for s in streams if s.get("codec_type") == "video"]
        if len(video) != 1 or video[0].get("disposition", {}).get("attached_pic"):
            raise PermanentTaskError("expected one native video stream")
        v = video[0]
        if not int(v.get("nb_read_packets", 0)) or not v.get("width") or not v.get("height"):
            raise PermanentTaskError("source contains no video frames")
        try:
            duration = Decimal(v["duration"])
            if not duration.is_finite() or not 0 < duration <= 86400:
                raise ValueError
            ms = int(duration * 1000 + Decimal("0.5"))
        except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
            raise PermanentTaskError("invalid source duration") from exc
        return ms, (v["width"], v["height"]), streams

    def _dubbed_track(self, task, ctx, pending, duration, transcripts):
        entries = task.payload.get("dubbed_audio")
        if not isinstance(entries, list) or len(entries) != len(transcripts):
            raise PermanentTaskError("missing dubbed chunk coverage")
        keys = []
        for entry, transcript in zip(entries, transcripts):
            if transcript == {"kind": "no_speech"} and entry == transcript:
                continue
            if (not isinstance(entry, dict) or entry.get("kind") != "dubbed_audio"
                    or not isinstance(entry.get("path"), str) or not _WAV_ATTEMPT.fullmatch(entry["path"])
                    or type(entry.get("size_bytes")) is not int or transcript.get("kind") != "translated"):
                raise PermanentTaskError("invalid dubbed chunk reference")
            keys.append(entry["path"])
        if len(set(keys)) != len(keys):
            raise PermanentTaskError("reused dubbed audio chunk")
        checked = iter(self._artifact_inputs(task, ctx, keys, "dubbed_artifacts"))
        bounds = timeline(task.payload, duration, len(entries))
        track = pending.with_suffix(".wav")
        with wave.open(str(track), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            for index, entry in enumerate(entries):
                frames = (bounds[index + 1] - bounds[index]) * 16
                if entry == {"kind": "no_speech"}:
                    for pos in range(0, frames, 16000):
                        output.writeframesraw(bytes(min(frames - pos, 16000) * 2))
                    continue
                path = next(checked)
                if path.stat().st_size != entry["size_bytes"]:
                    raise PermanentTaskError("dubbed chunk size changed")
                with wave.open(str(path), "rb") as source:
                    if source.getparams()[:5] != (1, 2, 16000, frames, "NONE"):
                        raise PermanentTaskError("dubbed chunk length does not match source interval")
                    for pos in range(0, frames, 16000):
                        if ctx.is_aborted:
                            raise RuntimeError("dubbed audio lease aborted")
                        count = min(frames - pos, 16000)
                        data = source.readframes(count)
                        if len(data) != count * 2:
                            raise PermanentTaskError("truncated dubbed chunk")
                        output.writeframesraw(data)
        return track

    def _final(self, task, ctx, staged, pending):
        duration, geometry, original = self._native(ctx, staged)
        inputs, transcripts = (task.payload.get(k) for k in ("inputs", "transcripts"))
        if (not isinstance(inputs, list) or not isinstance(transcripts, list)
                or not 1 <= len(inputs) == len(transcripts) <= 128
                or any(not isinstance(p, str) or not _ATTEMPT.fullmatch(p) or p == _attempt_path(task) for p in inputs)
                or len(set(inputs)) != len(inputs)):
            raise PermanentTaskError("invalid native final inputs")
        frames = 0
        for path in self._artifact_inputs(task, ctx, inputs):
            _, shape, streams = self._native(ctx, path)
            if shape != geometry or len(streams) != 1 or streams[0].get("codec_name") != "h264":
                raise PermanentTaskError("incompatible native video chunk")
            frames += int(streams[0]["nb_read_packets"])
        if frames != int(next(s for s in original if s["codec_type"] == "video")["nb_read_packets"]):
            raise PermanentTaskError("native video frame count changed")

        cues, previous_end = [], 0
        mode = task.payload.get("workflow_mode")
        expected_kind = "translated" if mode in ("subtitle_translated", "tts_dubbed") else "transcribed"
        bounds = timeline(task.payload, duration, len(transcripts))
        for index, transcript in enumerate(transcripts):
            if transcript == {"kind": "no_speech"}:
                continue
            if not isinstance(transcript, dict) or transcript.get("kind") != expected_kind:
                raise PermanentTaskError("invalid transcript output")
            segments = transcript.get("segments")
            if not isinstance(segments, list) or not segments:
                raise PermanentTaskError("missing transcript segments")
            for segment in segments:
                if not isinstance(segment, dict):
                    raise PermanentTaskError("invalid subtitle cue")
                lo, hi, text = (segment.get(k) for k in ("start_ms", "end_ms", "text"))
                if (type(lo) is not int or type(hi) is not int or not max(previous_end, bounds[index]) <= lo < hi <= bounds[index + 1]
                        or not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 4096):
                    raise PermanentTaskError("invalid subtitle timeline")
                previous_end = hi
                cues.append(f"{len(cues) + 1}\n{_srt_time(lo)} --> {_srt_time(hi)}\n{' '.join(text.split())}\n\n")
        # ponytail: concat CFR-compatible chunks, then mux the original audio once; fail on drift.
        with tempfile.NamedTemporaryFile(dir=self.workspace, suffix=".ffconcat", delete=False) as listing:
            manifest = Path(listing.name)
            listing.write("".join(f"file '{path}'\n" for path in inputs).encode("ascii"))
        try:
            args = ["-protocol_whitelist", "file", "-format_whitelist", "concat,mov", "-f", "concat",
                    "-safe", "1", "-i", str(manifest)]
            if mode == "tts_dubbed":
                track = self._dubbed_track(task, ctx, pending, duration, transcripts)
                args += ["-protocol_whitelist", "file", "-f", "wav", "-i", str(track)]
                audio_codec = "alac"
            else:
                args += [*_MOV, "-i", str(staged)]
                audio_codec = "copy"
            maps = ["-map", "0:v:0", "-map", "1:a:0?", "-c:v", "copy", "-c:a", audio_codec]
            if cues:
                srt = pending.with_suffix(".srt")
                srt.write_text("".join(cues), encoding="utf-8")
                args += ["-protocol_whitelist", "file", "-f", "srt", "-i", str(srt)]
                maps += ["-map", "2:s:0", "-c:s", "mov_text"]
            self._encode(ctx, *args, *maps, "-map_metadata", "-1", "-movflags", "+faststart", str(pending))
        finally:
            manifest.unlink()
        final_ms, final_shape, final_streams = self._native(ctx, pending)
        final_video = next(s for s in final_streams if s["codec_type"] == "video")
        if (final_shape != geometry or abs(final_ms - duration) > 50 or int(final_video["nb_read_packets"]) != frames
                or any(s["codec_type"] == "subtitle" for s in final_streams) != bool(cues)):
            raise PermanentTaskError("final changed native frame, timing or caption coverage")

    def __call__(self, task, ctx):
        stage, payload = task.stage, task.payload
        if (stage not in (*SPEECH_STAGES, "translate", "tts") or task.segment_index is not None
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task.job_id) or not isinstance(payload, dict)):
            raise PermanentTaskError("invalid speech task")
        threads = self.threads
        if "config" in payload:
            config = payload["config"]
            settings = config.get("settings") if isinstance(config, dict) else None
            if not isinstance(settings, dict) or type(config.get("version_id")) is not int or config["version_id"] < 1:
                raise PermanentTaskError("invalid pinned configuration")
            if settings.get("stt_profile") != self.stt_profile:
                raise PermanentTaskError("worker does not support pinned STT profile")
            count = settings.get("render_threads")
            if type(count) is not int or not 1 <= count <= 16:
                raise PermanentTaskError("invalid pinned render thread count")
            threads = str(count)
        shared = stage in ("job_init", "audio_chunk", "stt", "thumbnail")
        if (shared and task.language != "") or (not shared and not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", task.language)):
            raise PermanentTaskError("invalid speech task lane")
        if stage in ("job_init", "final_concat", "thumbnail"):
            if task.chunk_index is not None:
                raise PermanentTaskError("unexpected chunk index")
        elif type(task.chunk_index) is not int or not 0 <= task.chunk_index < 128:
            raise PermanentTaskError("invalid speech chunk index")
        relative = _attempt_path(task)
        suffix = {"audio_chunk": ".wav", "tts": ".wav", "thumbnail": ".jpg"}.get(stage, ".mp4")
        relative = relative.removesuffix(".mp4") + suffix
        if payload.get("output_path", relative) != relative:
            raise PermanentTaskError("claim output path does not match attempt")
        if stage == "translate":
            return self._translation(task, ctx)
        if stage in ("audio_chunk", "stt", "overlay_chunk", "tts"):
            lo, hi = payload.get("start_ms"), payload.get("end_ms")
            if type(lo) is not int or type(hi) is not int or not 0 <= lo < hi <= 86_400_000:
                raise PermanentTaskError("invalid chunk interval")
        if stage == "tts":
            return self._synthesize(task, ctx, relative, lo, hi)
        if stage == "stt":
            audio = payload.get("audio")
            if (not isinstance(audio, dict) or audio.get("kind") != "audio_chunk"
                    or not isinstance(audio.get("path"), str) or not _WAV_ATTEMPT.fullmatch(audio["path"])
                    or type(audio.get("size_bytes")) is not int):
                raise PermanentTaskError("invalid WAV reference")
            path, = self._artifact_inputs(task, ctx, [audio["path"]])
            if path.stat().st_size != audio["size_bytes"]:
                raise PermanentTaskError("WAV size changed after commit")
            segments = recognize_chunk(path, lo, hi, self.recognize)
            return CommitResult(artifacts={"kind": "transcribed", "segments": segments} if segments else {"kind": "no_speech"})
        if stage != "audio_chunk" and payload.get("workflow_mode") not in ("subtitle_only", "subtitle_translated", "tts_dubbed", "original_vocals"):
            raise PermanentTaskError("invalid speech workflow mode")
        downloaded = stage == "job_init" and "source_artifact_path" in payload
        if downloaded and not payload.get("source_artifacts"):
            raise PermanentTaskError("missing verified download")
        if stage == "job_init" and not downloaded and payload.get("source_path") != self.source_path:
            raise PermanentTaskError("source is not allowlisted")
        output = _checked_path(self.workspace, relative.split("/"), create=True)
        if output.exists():
            raise PermanentTaskError("attempt output already exists")
        if stage != "job_init" or downloaded:
            key = payload.get("source_artifact_path")
            if not isinstance(key, str) or not _ATTEMPT.fullmatch(key) or key == relative:
                raise PermanentTaskError("invalid source artifact reference")
            # ponytail: hash each source read in durable mode; add a verified cache only after measuring I/O.
            staged, = self._artifact_inputs(task, ctx, [key], "source_artifacts")
        with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
            pending = Path(tmp) / output.name
            if stage == "job_init":
                source = staged if downloaded else _checked_path(self.source_root, self.source_parts)
                if not 0 < source.stat().st_size <= 8 * 1024**3:
                    raise PermanentTaskError("invalid source size")
                with source.open("rb") as reader, pending.open("xb") as writer:
                    size = 0
                    while data := reader.read(1024**2):
                        size += len(data)
                        if size > 8 * 1024**3:
                            raise PermanentTaskError("invalid source size")
                        if ctx.is_aborted:
                            raise RuntimeError("local media lease aborted")
                        writer.write(data)
                duration, _, streams = self._native(ctx, pending)
                count = payload.get("num_chunks", 1 if downloaded else None)
                bounds = None
                if payload.get("auto_chunks") is True:
                    metadata = b""
                    if duration >= 330000 and any(s["codec_type"] == "audio" for s in streams):
                        metadata = self._run(ctx, [self.ffmpeg, "-v", "error", "-nostdin", "-xerror",
                                                   *_MOV, "-i", str(pending), "-map", "0:a:0", "-af", DETECT,
                                                   "-f", "null", "-"])
                    bounds = automatic_boundaries(duration, metadata)
                    count = len(bounds) - 1
                video = next(s for s in streams if s["codec_type"] == "video")
                if type(count) is not int or not 1 <= count <= min(duration, int(video["nb_read_packets"])):
                    raise PermanentTaskError("invalid number of chunks for native input")
                artifacts = {"kind": "source_probed", "duration_ms": duration, "path": relative, "size_bytes": size}
                if bounds is not None:
                    artifacts["boundaries_ms"] = bounds
            elif stage == "final_concat":
                self._final(task, ctx, staged, pending)
                artifacts = {"kind": "finalized", "path": relative}
            elif stage == "thumbnail":
                self._encode(ctx, *_MOV, "-i", str(staged), "-map", "0:v:0", "-frames:v", "1",
                             "-vf", "scale=w='min(1280,iw)':h=-1", "-c:v", "mjpeg", "-threads:v", threads,
                             "-q:v", "3", "-f", "image2", "-update", "1", str(pending))
                self._encode(ctx, "-protocol_whitelist", "file", "-f", "mjpeg", "-i", str(pending),
                             "-frames:v", "1", "-f", "null", "-")
                artifacts = {"kind": "thumbnail", "path": relative}
            else:
                duration, geometry, streams = self._native(ctx, staged)
                if hi > duration:
                    raise PermanentTaskError("chunk exceeds source duration")
                clip = ["-ss", f"{lo / 1000:.3f}", *_MOV, "-i", str(staged), "-t", f"{(hi - lo) / 1000:.3f}"]
                if stage == "audio_chunk":
                    if any(s["codec_type"] == "audio" for s in streams):
                        self._encode(ctx, *clip, "-map", "0:a:0", "-af", "apad", "-ac", "1", "-ar", "16000",
                                     "-c:a", "pcm_s16le", str(pending))
                    else:
                        with wave.open(str(pending), "wb") as audio:
                            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                            for offset in range(0, hi - lo, 1000):
                                audio.writeframesraw(bytes(min(1000, hi - lo - offset) * 32))
                    artifacts = {"kind": "audio_chunk", "path": relative, "size_bytes": pending.stat().st_size}
                else:
                    self._encode(ctx, *clip, "-map", "0:v:0", "-c:v", "libx264", "-threads:v", threads,
                                 "-preset", "veryfast", "-bf", "0", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough", str(pending))
                    if self._native(ctx, pending)[1] != geometry:
                        raise PermanentTaskError("render changed native frame size")
                    artifacts = {"kind": "rendered_chunk", "path": relative}
            if ctx.is_aborted:
                raise RuntimeError("local media lease aborted")
            os.replace(pending, output)
        return CommitResult(artifacts=artifacts)


def main(argv=None):
    import argparse
    from .funasr_local import LocalFunASR
    from .loopback_client import _LoopbackClient
    from .models import WorkerConfig
    from .piper_local import LocalPiper
    from .runner import WorkerRunner
    from .translate_local import LocalTranslation

    parser = argparse.ArgumentParser(description="Run the local subtitle and dubbing worker.")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--source-path", required=True)
    for key in ("workspace", "source-root", "model", "vad", "punc"):
        parser.add_argument(f"--{key}", required=True, type=Path)
    parser.add_argument("--translation-port", type=int)
    parser.add_argument("--translation-model")
    parser.add_argument("--piper-vi", type=Path)
    parser.add_argument("--worker-id", default="local-speech")
    parser.add_argument("--node-id", default="local-node")
    parser.add_argument("--drain", action="store_true", help="Exit after the first empty claim")
    args = parser.parse_args(argv)
    if (args.translation_port is None) != (args.translation_model is None) or (args.piper_vi and args.translation_port is None):
        parser.error("translation requires a port and model; Piper requires translation")
    try:
        client = _LoopbackClient(args.api_url, auth_token=os.environ.get("PGRUST_WORKER_TOKEN"))
        for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "FUNASR_MODELSCOPE_LOCAL_ONLY", "TORCH_FORCE_WEIGHTS_ONLY_LOAD"):
            os.environ[key] = "1"
        os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
        translator = LocalTranslation(args.translation_port, args.translation_model) if args.translation_port else None
        synth = LocalPiper({"vi": args.piper_vi}) if args.piper_vi else None
        handler = LocalSpeechWorker(args.workspace, source_root=args.source_root, source_path=args.source_path,
                                    recognize=LocalFunASR(args.model, args.vad, args.punc), translate=translator, synthesize=synth)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    stages = list(SPEECH_STAGES)
    if translator:
        stages.append("translate")
    if synth:
        stages.append("tts")
    runner = WorkerRunner(client=client, config=WorkerConfig(args.worker_id, stages, node_id=args.node_id), handler=handler)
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
