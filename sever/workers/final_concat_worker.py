from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from sever.config.dynamic import get_keep_job_output_artifacts
from sever.core.ffmpeg import FFmpegRunner
from sever.core.stage_worker_base import StageWorkerBase

logger = logging.getLogger(__name__)


@dataclass
class FinalConcatInput:
    job_id: str
    chunk_paths: list[str]
    output_path: str


@dataclass
class FinalConcatOutput:
    job_id: str
    final_video_path: str


class FinalConcatWorker(StageWorkerBase):
    def __init__(self, *args, ffmpeg: FFmpegRunner | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._ffmpeg = ffmpeg or FFmpegRunner()

    async def load_input(self, item: dict) -> FinalConcatInput:
        job_id = item["job_id"]
        job_data = await self._blackboard.get_job_fields(job_id)
        total_chunks = int(job_data.get("num_chunks") or job_data.get("total_chunks") or 0)
        if total_chunks <= 0:
            raise ValueError(f"Missing num_chunks for final concat job {job_id}")

        chunk_paths: list[str] = []
        for chunk_index in range(total_chunks):
            chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
            chunk_path = chunk_data.get("overlay_chunk_path", "")
            if not chunk_path or not Path(chunk_path).exists():
                raise FileNotFoundError(f"Missing overlay chunk for job {job_id} chunk {chunk_index}: {chunk_path}")
            chunk_paths.append(chunk_path)

        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            raise ValueError(f"Missing output_dir for job {job_id}")
        output_path = str(Path(output_dir) / self._final_filename(job_data))
        return FinalConcatInput(job_id=job_id, chunk_paths=chunk_paths, output_path=output_path)

    async def validate_preconditions(self, stage_input: FinalConcatInput) -> None:
        if not stage_input.chunk_paths:
            raise ValueError(f"No overlay chunks for job {stage_input.job_id}")

    async def execute_stage(self, stage_input: FinalConcatInput) -> FinalConcatOutput:
        Path(stage_input.output_path).parent.mkdir(parents=True, exist_ok=True)
        success = await self._ffmpeg.concat_videos(stage_input.chunk_paths, stage_input.output_path, reencode=True)
        if not success:
            raise RuntimeError(f"Final concat failed for job {stage_input.job_id}")
        return FinalConcatOutput(job_id=stage_input.job_id, final_video_path=stage_input.output_path)

    async def persist_done(self, output: FinalConcatOutput) -> None:
        await self._blackboard.set_job_fields(output.job_id, {"final_video_path": output.final_video_path})
        keep_artifacts = await get_keep_job_output_artifacts()
        if not keep_artifacts:
            await self._cleanup_intermediate(output.job_id, keep_path=output.final_video_path)

    async def _cleanup_intermediate(self, job_id: str, keep_path: str = "") -> None:
        """Dọn intermediate files sau concat, giữ final video + background + cover/thumbnail."""
        job_data = await self._blackboard.get_job_fields(job_id)
        output_dir = (job_data or {}).get("output_dir")
        if not output_dir or not Path(output_dir).exists():
            return
        bg_name = Path(job_data.get("background_video_path", "")).name if job_data.get("background_video_path") else ""
        keep_names = {"cover.jpg", "upload_thumbnail.jpg", "thumbnail.jpg"}
        keep_name = Path(keep_path).name if keep_path else ""
        for path in Path(output_dir).iterdir():
            if path.name in keep_names or not path.is_file():
                continue
            if path.name == keep_name or path.name == bg_name:
                continue
            if path.suffix in (".mp4", ".wav", ".json", ".txt", ".srt", ".ass"):
                try:
                    path.unlink()
                except OSError:
                    pass
        for subdir in ("tts", "stt", "audio_chunks", "video_chunks"):
            sub = Path(output_dir) / subdir
            if sub.exists():
                try:
                    shutil.rmtree(sub)
                except OSError:
                    pass

    async def persist_failed(self, error: Exception) -> None:
        pass

    async def emit_next(self, output: FinalConcatOutput) -> None:
        await self._queue_consumer.enqueue(
            "queue:publish",
            {"job_id": output.job_id, "item_id": output.job_id},
        )

    def _final_filename(self, job_data: dict[str, str]) -> str:
        title = job_data.get("translated_title") or job_data.get("title") or "final"
        safe_title = re.sub(r'[<>:"/\\|?*]', " ", title)
        safe_title = re.sub(r"\s+", " ", safe_title).strip().rstrip(".")[:80]
        return f"{safe_title or 'final'}.mp4"
