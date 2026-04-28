from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SegmentRenderResult:
    r1_path: str


class SegmentRenderAdapter:
    """Intended adapter for local segment render composition."""

    async def render_segment(self, stage_input: Any) -> SegmentRenderResult:
        from sever.workers.segment_render_worker import SegmentRenderer

        output = await SegmentRenderer().render_segment(stage_input)
        return SegmentRenderResult(r1_path=output.r1_path)
