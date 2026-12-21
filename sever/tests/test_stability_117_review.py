"""Focused stability 117 regressions, no service or GPU required."""
import json
import runpy
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

fakeredis = pytest.importorskip('fakeredis.aioredis')

from sever.core.blackboard import BlackboardClient
from sever.core.keys import active_jobs_key, inflight_key, job_key, pipeline_active_jobs_key, queue_key


def test_gate_without_approved_images_does_not_invoke_docker(monkeypatch, capsys):
    gate = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/verify_stability_117.py'))
    def no_lookup(*args):
        pytest.fail('gate reached Docker lookup without approved image IDs')
    monkeypatch.setattr(sys, 'argv', ['verify_stability_117.py'])
    monkeypatch.setattr(gate['shutil'], 'which', no_lookup)
    assert gate['main']() == 2
    assert 'image IDs' in capsys.readouterr().out


async def seed_replay(redis):
    job = 'review-replay'
    await redis.sadd(active_jobs_key(), job)
    await redis.hset(job_key(job), mapping={'status': 'running', 'audio_chunk_state': 'pending',
                       'revision:audio_chunk': '1', 'audio_replay_source_dir': '/fixture',
                       'pipeline_slot_released': 'true'})
    row = {'job_id': job, 'item_id': job, 'revision': '1'}
    return job, row


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid_index', ['broken', float('inf')])
async def test_restore_prefers_first_schema_valid_row(invalid_index):
    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        queue = queue_key('audio_chunk')
        await redis.rpush(queue, 'before', json.dumps({**row, 'chunk_index': invalid_index}), 'middle',
                          json.dumps(row), 'after', json.dumps(row))
        assert await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        before, middle, kept, after = await redis.lrange(queue, 0, -1)
        assert (before, middle, after) == ('before', 'middle', 'after')
        assert json.loads(kept)['revision'] == '1'


@pytest.mark.asyncio
async def test_replay_normalizes_zero_index_in_first_valid_position():
    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        queue = queue_key('audio_chunk')
        legacy = {**row, 'item_id': f'job:{job}:chunk:0', 'chunk_index': 0, 'origin': 'first'}
        await redis.rpush(queue, 'before', json.dumps(legacy), 'middle', json.dumps(row), 'after')
        assert await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        before, kept, middle, after = await redis.lrange(queue, 0, -1)
        assert (before, middle, after) == ('before', 'middle', 'after')
        token = await redis.hget(job_key(job), 'audio_replay_admission')
        assert token and json.loads(kept) == {**row, 'origin': 'first', 'audio_replay_admission': token}


@pytest.mark.asyncio
async def test_replay_preserves_current_payload_when_stale_admission_precedes_it():
    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        parent, queue = job_key(job), queue_key('audio_chunk')
        await redis.hset(parent, 'audio_replay_admission', 'current')
        current = {**row, 'audio_replay_admission': 'current', 'origin': 'current'}
        await redis.rpush(queue, json.dumps({**row, 'audio_replay_admission': 'older'}), 'middle',
                          json.dumps(current), 'after')
        assert await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        middle, kept, after = await redis.lrange(queue, 0, -1)
        token = await redis.hget(parent, 'audio_replay_admission')
        assert (middle, after) == ('middle', 'after')
        assert token != 'current' and json.loads(kept) == {**current, 'audio_replay_admission': token}


@pytest.mark.asyncio
@pytest.mark.parametrize('state,status', [('pending', 'running'), ('running', 'interrupted'), ('retry_scheduled', 'running')])
async def test_startup_replay_is_claimable_and_idempotent(state, status):
    from sever.startup.resume import startup_resume

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        parent, queue, slots = job_key(job), queue_key('audio_chunk'), pipeline_active_jobs_key()
        await redis.hdel(parent, 'pipeline_slot_released')
        await redis.sadd(slots, job)
        await redis.hset(parent, mapping={'status': status, 'audio_chunk_state': state})
        await redis.rpush(queue, json.dumps({**row, 'chunk_index': 0}))
        await startup_resume(redis, None)
        deliveries = await redis.lrange(queue, 0, -1)
        fields = await bb.get_job_fields(job)
        assert fields['status'] == 'running'
        token = fields.get('audio_replay_admission')
        assert token and [json.loads(raw) for raw in deliveries] == [{**row, 'audio_replay_admission': token}]
        await startup_resume(redis, None)
        assert await redis.lrange(queue, 0, -1) == deliveries
        assert await bb.create_inflight('audio_chunk', job, 'owner', 60,
                                        {'lease_token': 'owner', **json.loads(deliveries[0])})


@pytest.mark.asyncio
async def test_audio_worker_handoff_survives_lost_consumer_and_fences_stale_revision():
    import asyncio
    from sever.core.inflight import InflightService
    from sever.core.queue_consumer import QueueConsumerBase
    from sever.core.revisions import lease_context
    from sever.workers.audio_chunk_worker import AudioChunkWorker

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        queue, lease = queue_key('audio_chunk'), inflight_key('audio_chunk', job)
        assert await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        current = (await redis.lrange(queue, 0, -1))[0]
        await redis.lpush(queue, json.dumps({**row, 'revision': '0'}))
        calls = []

        def consumer(name):
            worker = AudioChunkWorker(redis, BlackboardClient(redis), QueueConsumerBase(redis), None,
                                      InflightService(bb), None, 'audio_chunk', queue, name)
            return worker

        lost = consumer('lost')

        async def die(item, *_):
            calls.append((item, lease_context.get()[1]))
            raise ConnectionError('fixture loses consumer before stage start')

        lost._process_claimed_item = die
        with pytest.raises(ConnectionError, match='fixture loses consumer'):
            await lost._consume_next()
        assert await redis.lrange(queue, 0, -1) == [current]
        assert calls[0][0]['revision'] == '1'
        assert (await bb.get_inflight('audio_chunk', job))['lease_token'] == calls[0][1]
        assert await redis.delete(lease) == 1  # expiry, not an application acknowledgement

        async def start(item, *_):
            from sever.core.revisions import revision_context
            ctx = revision_context.set((job, 'audio_chunk', item['revision']))
            try:
                assert await replacement._mark_stage_running(item)
                calls.append((item, lease_context.get()[1]))
            finally:
                revision_context.reset(ctx)

        replacement, contender = consumer('replacement'), consumer('contender')
        replacement._process_claimed_item = contender._process_claimed_item = start
        await asyncio.gather(replacement._consume_next(), contender._consume_next())
        assert len(calls) == 2 and calls[1][1] != calls[0][1]
        assert await redis.llen(queue) == 0
        assert await redis.hget(job_key(job), 'audio_chunk_state') == 'running'


@pytest.mark.asyncio
async def test_audio_worker_reconciles_legacy_row_with_live_admission():
    from sever.workers.audio_chunk_worker import AudioChunkWorker

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        queue = queue_key('audio_chunk')
        await redis.lset(queue, 0, json.dumps(row))
        worker = AudioChunkWorker(redis, bb, None, None, None, None, 'audio_chunk', queue, 'fixture')
        started = []

        async def process(item, *_):
            assert await worker._mark_stage_running(item)
            started.append(item['audio_replay_admission'])

        worker._process_claimed_item = process
        await worker._consume_next()
        await worker._consume_next()
        assert started == [await redis.hget(job_key(job), 'audio_replay_admission')]
        assert not await redis.llen(queue)


@pytest.mark.asyncio
async def test_job_init_uses_free_slot_for_eligible_replay_before_new_job(monkeypatch):
    from sever.workers.job_init_worker import JobInitWorker

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, _ = await seed_replay(redis)
        worker = JobInitWorker.__new__(JobInitWorker)
        worker._blackboard, worker._running = bb, True
        await redis.set('sv2:pipeline:max_active_jobs', '1')
        await redis.hset(job_key('fresh'), 'status', 'pending')

        async def stop(_):
            worker._running = False

        from sever.core.revisions import lease_context
        lease = inflight_key('job_init', 'fresh')
        await redis.set(lease, json.dumps({'lease_token': 'fresh-owner'}), ex=60)
        monkeypatch.setattr('sever.workers.job_init_worker.asyncio.sleep', stop)
        context = lease_context.set((lease, 'fresh-owner'))
        try:
            assert not await worker._wait_and_claim_pipeline_slot('fresh')
        finally:
            lease_context.reset(context)
        assert await redis.smembers(pipeline_active_jobs_key()) == {job}
        assert await redis.llen(queue_key('audio_chunk')) == 1


@pytest.mark.asyncio
async def test_replay_backlog_and_stale_delivery_across_admissions(monkeypatch):
    from sever.core.queue_consumer import QueueConsumerBase
    from sever.core.revisions import lease_context
    from sever.workers.job_init_worker import JobInitWorker

    now = datetime.now(timezone.utc)
    class Clock(datetime):
        offset = 0
        @classmethod
        def now(cls, tz=None):
            return (now + timedelta(seconds=cls.offset)).astimezone(tz)

    for module in ('sever.workers.job_init_worker', 'sever.core.blackboard'):
        monkeypatch.setattr(module + '.datetime', Clock)
    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        worker = JobInitWorker.__new__(JobInitWorker)
        worker._blackboard = bb
        queue = queue_key('audio_chunk')
        await redis.rpush(queue, json.dumps(row))
        assert await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        Clock.offset = 31 * 60
        assert await worker._count_active_pipeline_jobs() == 1, 'valid backlog lost slot'
        delivery = await QueueConsumerBase(redis).dequeue(queue)
        assert delivery and not await redis.llen(queue)
        assert await worker._count_active_pipeline_jobs() == 0, 'lost delivery kept slot'
        Clock.offset += 61
        assert await BlackboardClient(redis).schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        current = await QueueConsumerBase(redis).dequeue(queue)

        async def claim(item, token, ttl=60):
            return await bb.create_inflight('audio_chunk', job, token, ttl, {
                'job_id': job, 'lease_token': token, 'revision': item['revision'],
                'audio_replay_admission': item.get('audio_replay_admission', ''),
            })

        assert not await claim(delivery, 'old-delivery'), 'delivery from earlier admission claimed'
        assert await claim(current, 'expired-owner')
        lease = inflight_key('audio_chunk', job)
        # Fixture removes only the expired lease; verify stale token fencing,
        # not fakeredis's expiry clock implementation.
        assert await redis.delete(lease) == 1
        assert await claim(current, 'new-owner')
        context = lease_context.set((lease, 'expired-owner'))
        try:
            await bb.delete_inflight('audio_chunk', job)
        finally:
            lease_context.reset(context)
        assert (await bb.get_inflight('audio_chunk', job))['lease_token'] == 'new-owner'


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['limit', 'cancel', 'revision', 'lease'])
async def test_slot_claim_rechecks_live_admission(monkeypatch, change):
    from sever.workers.job_init_worker import JobInitWorker

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        job = 'waiting-fixture'
        worker = JobInitWorker.__new__(JobInitWorker)
        worker._blackboard = BlackboardClient(redis)
        worker._running = True
        parent, slots = job_key(job), pipeline_active_jobs_key()
        await redis.hset(parent, mapping={'status': 'pending', 'revision:job_init': '1', 'pipeline_slot_released': 'true'})
        await redis.set('sv2:pipeline:max_active_jobs', '2')
        await redis.sadd(slots, 'other')

        async def change_after_count():
            if change == 'limit':
                await redis.set('sv2:pipeline:max_active_jobs', '1')
            elif change == 'cancel':
                await redis.hset(parent, 'status', 'cancelled')
            elif change == 'revision':
                await redis.hset(parent, 'revision:job_init', '2')
            else:
                await redis.set(lease, json.dumps({'lease_token': 'new-owner'}), ex=60)
            return 1

        async def stop_waiting(_):
            worker._running = False

        from sever.core.revisions import lease_context
        lease = inflight_key('job_init', job)
        await redis.set(lease, json.dumps({'lease_token': 'old-owner'}), ex=60)
        monkeypatch.setattr(worker, '_count_active_pipeline_jobs', change_after_count)
        monkeypatch.setattr('sever.workers.job_init_worker.asyncio.sleep', stop_waiting)
        context = lease_context.set((lease, 'old-owner'))
        try:
            await worker._wait_and_claim_pipeline_slot(job)
        finally:
            lease_context.reset(context)
        assert await redis.smembers(slots) == {'other'}, f'claim ignored live {change}'
        assert await redis.hget(parent, 'pipeline_slot_released') == 'true'


@pytest.mark.asyncio
async def test_priority_metadata_index_covers_physical_queue():
    from sever.recovery.recovery_worker import RecoveryWorker

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        worker = RecoveryWorker.__new__(RecoveryWorker)
        worker._redis, worker._blackboard = redis, BlackboardClient(redis)
        await redis.hset(job_key('priority-job'), mapping={'status': 'running', 'revision:metadata': '2'})
        await redis.rpush('queue:metadata:priority', json.dumps({'job_id': 'priority-job', 'item_id': 'priority-job', 'revision': '2'}))
        assert not await redis.llen('queue:metadata')
        await worker._refresh_queue_cache()
        assert await worker._cached_queue_contains('metadata', 'priority-job')


@pytest.mark.asyncio
@pytest.mark.parametrize('late', ['enqueue', 'claim'])
async def test_scan_stale_index_does_not_clear_live_queue_state(monkeypatch, late):
    from sever.recovery.recovery_worker import RecoveryWorker

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        worker = RecoveryWorker(redis, bb, None)
        job = 'live-after-index'
        parent, queue = job_key(job), 'queue:metadata:priority'
        await redis.hset(parent, mapping={'status': 'running', 'metadata_state': 'retry_scheduled',
                                         'job_init_state': 'done', 'queue_state': 'queued', 'revision:metadata': '1'})
        await redis.sadd(active_jobs_key(), job)
        from sever.core.keys import all_jobs_key
        await redis.sadd(all_jobs_key(), job)
        refresh = worker._refresh_queue_cache

        async def race():
            await refresh()
            if late == 'enqueue':
                await redis.hset(parent, 'revision:metadata', '2')
                await redis.rpush(queue, json.dumps({'job_id': job, 'item_id': job, 'revision': '2'}))
            else:
                assert await bb.create_inflight('metadata', job, 'owner', 60, {'job_id': job, 'lease_token': 'new'})

        monkeypatch.setattr(worker, '_refresh_queue_cache', race)
        assert not await worker.scan_blackboard()
        assert await redis.hget(parent, 'queue_state') == 'queued'


@pytest.mark.asyncio
async def test_executor_stale_queue_cleanup_keeps_new_delivery():
    from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.recovery_executor import execute_decision

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        job, queue = 'executor-race', 'queue:metadata:priority'
        bb = BlackboardClient(redis)
        await redis.hset(job_key(job), mapping={'status': 'running', 'metadata_state': 'pending',
                                               'queue_state': 'queued', 'revision:metadata': '2'})
        row = json.dumps({'job_id': job, 'item_id': job, 'revision': '2'})
        await redis.rpush(queue, row)
        candidate = RecoveryCandidate(job, job, 'metadata', QueueState.QUEUED, RuntimeState.IDLE, 0, 0, None, None, None)
        decision = ClassifierDecision(ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE, 'metadata', 'queue missing at snapshot')
        await execute_decision(redis, bb, None, decision, candidate)
        assert await redis.lrange(queue, 0, -1) == [row]
        assert await redis.hget(job_key(job), 'queue_state') == 'queued'


@pytest.mark.asyncio
@pytest.mark.parametrize('admission', ['', 'current'])
async def test_automatic_recovery_preserves_audio_admission(admission):
    from sever.core.enums import StageState

    async with fakeredis.FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, row = await seed_replay(redis)
        await redis.hset(job_key(job), mapping={'audio_chunk_state': 'running', 'audio_replay_admission': admission})
        assert await bb.schedule_stage_recovery(job, 'audio_chunk', StageState.RUNNING, payload=row, automatic_parent=True)
        payload = json.loads((await redis.lrange(queue_key('audio_chunk'), 0, -1))[0])
        token = await redis.hget(job_key(job), 'audio_replay_admission')
        assert token and payload['audio_replay_admission'] == token
        assert not admission or token == admission
        assert await bb.create_inflight('audio_chunk', job, 'owner', 60,
                                        {'job_id': job, 'lease_token': 'owner', **payload})
