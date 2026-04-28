from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

@dataclass(frozen=True)
class STTResult:
    segments: List[Dict[str, Any]]
    num_segments: int

class STTAdapter:
    """Adapter for Speech-to-Text services."""

    async def transcribe(self, audio_path: str, merge_segments: bool = False) -> STTResult:
        from sever.services.stt_service import STTService
        
        # Get singleton instance (model loading happens here if first time)
        service = STTService.get_instance()
        
        # Inference is blocking, but we can run it in a thread to keep async loop alive
        import asyncio
        segments = await asyncio.to_thread(service.transcribe, audio_path)
        
        if merge_segments:
            segments = service.merge_broken_segments(segments)
            
        return STTResult(
            segments=segments,
            num_segments=len(segments)
        )
