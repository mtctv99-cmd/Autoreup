from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class VideoClipResult:
    successful_clips: list[dict]
    failed_indices: list[int]


class VideoClipAdapter:
    """Intended adapter for local video clip extraction."""

    async def create_clips(self, stage_input: Any) -> VideoClipResult:
        from sever.workers.video_clip_worker import VideoClipper

        output = await VideoClipper().create_clips(stage_input)
        return VideoClipResult(
            successful_clips=output.successful_clips,
            failed_indices=output.failed_indices,
        )
