from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MergeConcatResult:
    video_path: str

    def __post_init__(self) -> None:
        if not self.video_path:
            raise ValueError("video_path is required")


class MergeAdapter:
    """Intended adapter for local merge concat and output path normalization."""

    async def merge_videos(
        self,
        input_paths: list[str],
        output_path: str,
        *,
        timeout: int,
    ) -> MergeConcatResult | None:
        if not input_paths:
            return None
        if len(input_paths) == 1:
            import shutil

            shutil.copy2(input_paths[0], output_path)
            return MergeConcatResult(video_path=output_path)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as file:
            for path in input_paths:
                escaped = path.replace("'", "'\\''")
                file.write(f"file '{escaped}'\n")
            list_file = file.name

        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-f", "concat",
                "-safe", "0",
                "-i", list_file,
                "-c", "copy",
                "-y", output_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                logger.error("merge: ffmpeg concat timeout %ds", timeout)
                try:
                    proc.kill()
                except Exception:
                    pass
                return None
            if proc.returncode != 0:
                logger.error("merge: ffmpeg concat error: %s", stderr.decode()[:300])
                return None
            return MergeConcatResult(video_path=output_path) if Path(output_path).exists() else None
        finally:
            try:
                os.unlink(list_file)
            except Exception:
                pass

    def final_video_path(self, *, output_dir: str, translated_title: str, job_id: str) -> str:
        import re

        safe_title = re.sub(r'[<>:"/\\|?*]', "-", translated_title)[:80].strip("- .")
        if not safe_title:
            safe_title = job_id
        return os.path.join(output_dir, f"{safe_title}_final.mp4")
