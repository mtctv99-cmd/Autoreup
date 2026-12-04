"""Final hold admission must cover direct, overlay and retry queue producers."""
import json
from types import SimpleNamespace

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.lua_scripts import LUA_ENQUEUE_DEDUP
from sever.core.queue_consumer import QueueConsumerBase
from sever.tests.test_blackboard import _FakeRedis
from sever.tests.test_final_recovery_hold import hold_redis
from sever.workers.overlay_chunk_worker import OverlayChunkOutput, OverlayChunkWorker


async def _queue_values(redis, key):
    return [v.decode() if isinstance(v, bytes) else v for v in await redis.lrange(key, 0, -1)]


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['blackboard', 'enqueue', 'nack'])
@pytest.mark.parametrize('language', ['vi', 'th', 'km'])
@pytest.mark.parametrize('hold', ['true', 'false', None])
async def test_final_queue_hold_admission_preserves_job_and_other_work(hold_redis, entry, language, hold):
    redis = hold_redis
    fields = {'status': 'running', 'final_concat_state': 'failed',
              'final_concat_state:th': 'done', 'retry_count': '5',
              'segments': '[{"text":"preserved"}]'}
    if hold is not None:
        fields['recovery_terminal'] = hold
    await redis.hset('job:held', mapping=fields)
    # A hold belongs to this job, not other jobs queued on the same stage.
    await redis.hset('job:other', mapping={'recovery_terminal': 'true'})
    payload = {'job_id': 'held', 'item_id': f'held:{language}', 'language': language}
    serialized = json.dumps(payload, sort_keys=True)
    await redis.rpush('queue:final_concat', 'other-payload', serialized)
    await redis.rpush('queue:publish', 'publish-preserved')
    before_hashes = [await redis.hgetall('job:held'), await redis.hgetall('job:other')]
    if entry == 'blackboard':
        result = await BlackboardClient(redis).enqueue_stage_item('final_concat', payload)
    elif entry == 'enqueue':
        result = await QueueConsumerBase(redis).enqueue('queue:final_concat', payload)
    else:
        result = await QueueConsumerBase(redis).nack(payload, 'queue:final_concat')
    if hold == 'true':
        assert await _queue_values(redis, 'queue:final_concat') == ['other-payload', serialized]
        if entry == 'blackboard':
            assert result == -1
    else:
        expected = [serialized, 'other-payload'] if entry == 'nack' else ['other-payload', serialized]
        assert await _queue_values(redis, 'queue:final_concat') == expected
        if entry == 'blackboard':
            assert result == 2
    assert [await redis.hgetall('job:held'), await redis.hgetall('job:other')] == before_hashes
    assert await _queue_values(redis, 'queue:publish') == ['publish-preserved']


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['blackboard', 'enqueue', 'nack'])
async def test_hold_arriving_at_atomic_enqueue_boundary_rejects_item(entry):
    class HoldAtScriptRedis(_FakeRedis):
        def register_script(self, source):
            script = super().register_script(source)
            if source != LUA_ENQUEUE_DEDUP:
                return script

            async def arriving_hold(*, keys, args):
                assert keys == ['queue:final_concat', 'job:held']
                assert args[1] == ('LPUSH' if entry == 'nack' else 'RPUSH')
                # Models a hold written after caller-side readiness/validation,
                # immediately before the actual atomic Redis script executes.
                self._hashes.setdefault('job:held', {})['recovery_terminal'] = 'true'
                return await script(keys=keys, args=args)
            return arriving_hold

    redis = HoldAtScriptRedis()
    payload = {'job_id': 'held', 'item_id': 'held:vi', 'language': 'vi'}
    if entry == 'blackboard':
        assert await BlackboardClient(redis).enqueue_stage_item('final_concat', payload) == -1
    elif entry == 'enqueue':
        await QueueConsumerBase(redis).enqueue('queue:final_concat', payload)
    else:
        await QueueConsumerBase(redis).nack(payload, 'queue:final_concat')
    assert await _queue_values(redis, 'queue:final_concat') == []


@pytest.mark.asyncio
async def test_overlay_ready_then_held_does_not_enqueue_final(hold_redis, monkeypatch):
    redis = hold_redis
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = QueueConsumerBase(redis)

    async def ready_then_held(*_args):
        await redis.hset('job:held', mapping={'recovery_terminal': 'true'})
        return SimpleNamespace(ready=True)

    monkeypatch.setattr('sever.workers.overlay_chunk_worker.check_stage_readiness', ready_then_held)
    await worker.emit_next(OverlayChunkOutput('held', 0, '/preserved/chunk.mp4', 1000, 'th'))
    assert await _queue_values(redis, 'queue:final_concat') == []


@pytest.mark.asyncio
async def test_hold_does_not_block_other_jobs_or_other_stages(hold_redis):
    redis = hold_redis
    await redis.hset('job:held', mapping={'recovery_terminal': 'true'})
    bb = BlackboardClient(redis)
    assert await bb.enqueue_stage_item('final_concat', {'job_id': 'other', 'item_id': 'other:vi', 'language': 'vi'}) == 1
    assert await bb.enqueue_stage_item('stt', {'job_id': 'held', 'item_id': 'held:chunk:0', 'chunk_index': 0}) == 1
    assert len(await _queue_values(redis, 'queue:final_concat')) == len(await _queue_values(redis, 'queue:stt')) == 1
