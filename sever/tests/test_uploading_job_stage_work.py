"""Regression: UPLOADING is not terminal for remaining languages/channels.

On 2026-10-25..27 the job flipped to UPLOADING when the first channel started
uploading, and stage_worker_base skipped every remaining publish/final_concat
item. 15 multi-channel jobs stuck at partial with 35/51 channel slots never
uploaded (logs_worker_publish_1.log:17512).
"""
from __future__ import annotations

import pytest

from sever.core.enums import JobStatus
from sever.core.stage_worker_base import StageWorkerBase


class _Blackboard:
    def __init__(self, status: str) -> None:
        self._status = status

    async def get_job_fields(self, _job_id: str) -> dict[str, str]:
        return {"status": self._status}


class _StageWorker(StageWorkerBase):
    async def load_input(self, item):  # pragma: no cover - not used
        raise NotImplementedError

    async def validate_preconditions(self, stage_input):  # pragma: no cover
        return None

    async def execute_stage(self, stage_input):  # pragma: no cover
        raise NotImplementedError

    async def persist_done(self, output):  # pragma: no cover
        return None

    async def emit_next(self, output):  # pragma: no cover
        return None


def _worker(stage: str, status: str) -> StageWorkerBase:
    worker = _StageWorker.__new__(_StageWorker)
    worker.stage = stage
    worker._blackboard = _Blackboard(status)  # type: ignore[assignment]
    return worker


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["final_concat", "overlay_chunk", "publish"])
async def test_uploading_job_still_processes_remaining_render_and_publish(stage: str) -> None:
    assert await _worker(stage, JobStatus.UPLOADING.value)._job_is_terminal("job") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["download", "tts", "translate", "watermark"])
async def test_uploading_job_still_stops_early_pipeline_stages(stage: str) -> None:
    assert await _worker(stage, JobStatus.UPLOADING.value)._job_is_terminal("job") is True


@pytest.mark.asyncio
async def test_uploaded_job_is_terminal_for_every_stage() -> None:
    for stage in ("publish", "final_concat", "overlay_chunk", "download"):
        assert await _worker(stage, JobStatus.UPLOADED.value)._job_is_terminal("job") is True
