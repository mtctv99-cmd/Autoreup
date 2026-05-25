from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AudioChunkResult:
    num_chunks: int
    chunk_paths: list[str]
    split_points: list[float]
    video_chunk_paths: list[str]


class AudioChunkAdapter:
    """Intended adapter for audio extraction and chunking tools."""

    async def split_into_chunks(self, stage_input: Any) -> AudioChunkResult:
        from sever.services.audio_chunk_service import AudioChunkService

        service = AudioChunkService()
        output = await service.split_into_chunks(
            job_id=stage_input.job_id,
            video_path=stage_input.video_path,
            vocals_path=stage_input.vocals_path,
            output_dir=stage_input.output_dir,
            background_video_path=stage_input.background_video_path,
        )
        return AudioChunkResult(
            num_chunks=output["num_chunks"],
            chunk_paths=output["chunk_paths"],
            split_points=output["split_points"],
            video_chunk_paths=output["video_chunk_paths"],
        )
