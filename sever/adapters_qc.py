from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class QCResult:
    audio_path: str
    passed: bool
    qc_mode: str


class QCAdapter:
    """Intended adapter for audio quality checks and local media cleanup."""

    async def evaluate_audio(self, stage_input: Any) -> QCResult:
        from sever.workers.qc_worker import AudioQualityChecker

        output = await AudioQualityChecker().evaluate_audio(stage_input)
        return QCResult(
            audio_path=output.audio_path,
            passed=output.passed,
            qc_mode=output.qc_mode,
        )
