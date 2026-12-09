from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sever.core.enums import StageState
from sever.recovery import tts_gap_reconciler as gap


class _FakeRedis:
    def __init__(self, chunk_keys: list[str], queue_items: list[dict]) -> None:
        self._chunk_keys = chunk_keys
        self.queue = [json.dumps(i) for i in queue_items]

    async def scan_iter(self, match: str, count: int = 1000):
        for k in self._chunk_keys:
            yield k

    async def lrange(self, name: str, start: int, end: int):
        return list(self.queue) if name == "queue:overlay_chunk" else []


class _FakeBlackboard:
    def __init__(self, job_id: str, chunks: dict[int, dict[str, str]], queue_items: list[dict]) -> None:
        self.job_id = job_id
        self.chunks = chunks
        self.redis_client = _FakeRedis([f"job:{job_id}:chunk:{i}" for i in chunks], queue_items)
        self.set_calls: list[tuple[int, dict]] = []
        self.enqueued: list[dict] = []

    async def get_chunk_fields(self, job_id: str, idx: int):
        return dict(self.chunks.get(idx) or {})

    async def set_chunk_fields(self, job_id: str, idx: int, fields: dict):
        self.set_calls.append((idx, fields))
        self.chunks[idx].update(fields)

    async def enqueue_stage_item(self, stage: str, item: dict):
        self.enqueued.append(item)
        self.redis_client.queue.append(json.dumps(item))


@pytest.mark.asyncio
async def test_overlay_reconcile_skips_running_and_already_queued_chunks(monkeypatch) -> None:
    job_id = "job-abc"
    chunks = {
        0: {"overlay_chunk_state": StageState.RUNNING.value},          # đang render -> bỏ qua
        1: {"overlay_chunk_state": StageState.RETRY_SCHEDULED.value},  # đã có trong queue -> bỏ qua
        2: {"overlay_chunk_state": StageState.DONE.value},             # xong -> bỏ qua
        3: {"overlay_chunk_state": StageState.PENDING.value},          # mất item -> phải đẩy lại
    }
    queued = [{"job_id": job_id, "chunk_index": 1, "item_id": f"job:{job_id}:chunk:1:vi", "language": "vi"}]
    bb = _FakeBlackboard(job_id, chunks, queued)

    async def fake_auto(blackboard, jid):
        return {"status": "running"}

    async def fake_ready(blackboard, jid, stage, chunk_index=None):
        return SimpleNamespace(ready=True, reason="")

    monkeypatch.setattr(gap.recovery_executor, "_automatic_tts_recovery_job", fake_auto)
    monkeypatch.setattr(gap, "check_stage_readiness", fake_ready)

    pushed = await gap._enqueue_ready_overlay_chunks(bb, job_id, ["vi"])

    assert pushed == 1
    assert [i["chunk_index"] for i in bb.enqueued] == [3]
    # Chunk đang render không bị reset sang retry_scheduled
    assert bb.chunks[0]["overlay_chunk_state"] == StageState.RUNNING.value
    assert all(idx == 3 for idx, _ in bb.set_calls)

    # Gọi lần 2 không được đẩy trùng chunk 3 nữa
    pushed_again = await gap._enqueue_ready_overlay_chunks(bb, job_id, ["vi"])
    assert pushed_again == 0
