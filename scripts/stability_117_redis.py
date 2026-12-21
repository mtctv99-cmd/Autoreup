"""Synthetic regressions. Run only inside the isolated Redis fixture container."""
import asyncio
import json
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from types import ModuleType
from unittest.mock import patch

from redis.asyncio import Redis

sys.path.insert(0, '/src')

# Never instantiate browser or GPU services in this fixture.
class Disabled:
    def __init__(self, *args, **kwargs):
        raise AssertionError('media/browser disabled in this fixture')


for name, symbols in {'DrissionPage': ('ChromiumOptions', 'ChromiumPage'),
                      'sever.services.overlay_render_service': ('OverlayRenderService',)}.items():
    module = ModuleType(name)
    for symbol in symbols:
        setattr(module, symbol, Disabled)
    sys.modules[name] = module

from sever.core.blackboard import BlackboardClient
from sever.core.keys import active_jobs_key, inflight_key, job_key, pipeline_active_jobs_key, queue_key
from sever.core.queue_consumer import QueueConsumerBase
from sever.core.revisions import lease_context
from sever.core.enums import StageState
from sever.workers.job_init_worker import JobInitWorker


async def crash_audio_handoff(redis, point):
    # No inherited Redis connection or address; child uses only the gate's Unix socket.
    code = '''
import asyncio, sys
from datetime import datetime, timezone
from redis.asyncio import Redis
sys.path.insert(0, '/src')
from sever.core.blackboard import BlackboardClient
from sever.core.keys import inflight_key
from sever.core.revisions import lease_context, revision_context
from sever.services.audio_chunk_service import AudioChunkService

async def main():
    async with Redis(unix_socket_path='/sock/redis.sock', decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        now = datetime.now(timezone.utc).isoformat()
        item = await bb.claim_audio_queue_item('crash-fixture', 'dead-owner', 3, now)
        assert item
        if sys.argv[1] in {'after-start', 'after-metadata'}:
            job = item['job_id']
            lease_context.set((inflight_key('audio_chunk', job), 'dead-owner'))
            assert await bb.start_claimed_audio_item(item)
            if sys.argv[1] == 'after-metadata':
                revision_context.set((job, 'audio_chunk', item.get('revision', '0')))
                await AudioChunkService(bb).persist_chunks(job, 2, ['a.wav', 'b.wav'], [0, 1, 2],
                                                           ['a.mp4', 'b.mp4'], enqueue_stt=True)
        print('at-transition', flush=True)
        await asyncio.Future()

asyncio.run(main())
'''
    proc = await asyncio.create_subprocess_exec(sys.executable, '-I', '-B', '-c', code, point,
                                                stdout=asyncio.subprocess.PIPE)
    try:
        assert await asyncio.wait_for(proc.stdout.readline(), 5) == b'at-transition\n'
        assert (await BlackboardClient(redis).get_inflight('audio_chunk', 'synthetic-replay'))['lease_token'] == 'dead-owner'
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
    assert proc.returncode == -signal.SIGKILL
    deadline = time.monotonic() + 5
    while await redis.exists(inflight_key('audio_chunk', 'synthetic-replay')):
        assert time.monotonic() < deadline, 'crashed consumer lease did not expire'
        await asyncio.sleep(0.05)


async def replay(redis):
    bb = BlackboardClient(redis)
    worker = JobInitWorker.__new__(JobInitWorker)
    worker._blackboard = bb
    job = 'synthetic-replay'
    parent, slots, queue = job_key(job), pipeline_active_jobs_key(), queue_key('audio_chunk')
    row = json.dumps({'job_id': job, 'item_id': job, 'revision': '1'}, sort_keys=True)
    duplicate = json.dumps(json.loads(row), separators=(',', ':'))
    await redis.sadd(active_jobs_key(), job)
    await redis.hset(parent, mapping={
        'status': 'running', 'audio_chunk_state': 'pending', 'audio_replay_source_dir': '/synthetic',
        'pipeline_slot_released': 'true', 'revision:audio_chunk': '1', 'stage_retry_at': str(time.time() + 3600),
    })
    broken = json.dumps({**json.loads(row), 'chunk_index': 'invalid'})
    await redis.rpush(queue, 'before', broken, 'middle', row, 'after', duplicate, row)

    async def claim(token, item, ttl=60):
        return await bb.create_inflight('audio_chunk', job, token, ttl, {
            'job_id': job, 'lease_token': token, 'revision': item['revision'],
            'audio_replay_admission': item.get('audio_replay_admission', ''),
        })

    assert not await claim('parked', json.loads(row))
    assert await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
    assert await worker._count_active_pipeline_jobs() == 1, 'restored replay re-parked by stale legacy cooldown'
    before, middle, kept, after = await redis.lrange(queue, 0, -1)
    assert (before, middle, after) == ('before', 'middle', 'after')
    assert json.loads(kept)['revision'] == '1'
    assert await redis.lpop(queue, 2) == ['before', 'middle']
    assert await redis.rpop(queue) == 'after'
    await redis.set('sv2:pipeline:max_active_jobs', 1)
    await redis.hset(job_key('fresh'), mapping={'status': 'pending'})
    worker._running = True
    now = datetime.now(timezone.utc)
    class Later(datetime):
        delay = 31 * 60
        @classmethod
        def now(cls, tz=None):
            return (now + timedelta(seconds=cls.delay)).astimezone(tz)

    with patch('sever.workers.job_init_worker.datetime', Later), patch('sever.core.blackboard.datetime', Later):
        assert await worker._count_active_pipeline_jobs() == 1, 'valid backlog lost slot'
        # Real BLPOP then close the fixture consumer connection before claim.
        async with Redis(unix_socket_path='/sock/redis.sock', decode_responses=True) as consumer:
            delayed = await QueueConsumerBase(consumer).dequeue(queue)
        assert delayed and not await redis.llen(queue)
        assert await worker._count_active_pipeline_jobs() == 0, 'lost delivery kept slot'
        fresh_lease = inflight_key('job_init', 'fresh')
        await redis.set(fresh_lease, json.dumps({'lease_token': 'fresh-owner'}), ex=30)
        ctx = lease_context.set((fresh_lease, 'fresh-owner'))
        try:
            assert await asyncio.wait_for(worker._wait_and_claim_pipeline_slot('fresh'), 1)
        finally:
            lease_context.reset(ctx)
        Later.delay += 61
        assert not await bb.schedule_missing_audio_replay(job, await bb.get_job_fields(job))
        assert await redis.smembers(slots) == {'fresh'}
        await redis.srem(slots, 'fresh')
        latest = await bb.get_job_fields(job)
        assert not await bb.schedule_missing_audio_replay(job, {**latest, 'revision:audio_chunk': '0'})
        assert await BlackboardClient(redis).schedule_missing_audio_replay(job, latest)

    current = (await redis.lrange(queue, 0, -1))[0]
    await redis.lpush(queue, json.dumps({**json.loads(current), 'revision': '0'}), json.dumps(delayed))
    await crash_audio_handoff(redis, 'before-start')
    assert await redis.lrange(queue, 0, -1) == [current]
    await crash_audio_handoff(redis, 'after-start')
    assert await redis.llen(queue) == 0 and await redis.hget(parent, 'audio_chunk_state') == 'running'
    reopened = BlackboardClient(redis)
    assert await reopened.schedule_stage_recovery(job, 'audio_chunk', StageState.RUNNING,
                                                  payload=json.loads(current), automatic_parent=True)

    async def compete(token):
        async with Redis(unix_socket_path='/sock/redis.sock', decode_responses=True) as consumer:
            return await BlackboardClient(consumer).claim_audio_queue_item(token, token, 30, now.isoformat())

    tokens = [f'consumer-{n}' for n in range(8)]
    results = await asyncio.gather(*(compete(token) for token in tokens))
    assert sum(item is not None for item in results) == 1
    winner, item = next((token, item) for token, item in zip(tokens, results) if item is not None)
    lease = inflight_key('audio_chunk', job)
    ctx = lease_context.set((lease, 'dead-owner'))
    try:
        assert not await reopened.start_claimed_audio_item(item)
        await reopened.delete_inflight('audio_chunk', job)
    finally:
        lease_context.reset(ctx)
    assert (await reopened.get_inflight('audio_chunk', job))['lease_token'] == winner
    ctx = lease_context.set((lease, winner))
    try:
        assert await reopened.start_claimed_audio_item(item)
        assert await redis.llen(queue) == 0
    finally:
        lease_context.reset(ctx)
    print('P0: schema/order/slot/lease fencing and SIGKILL before and after handoff OK')


class MeasuredRedis(Redis):
    calls = rows = 0

    async def lrange(self, name, start, end):
        rows = await super().lrange(name, start, end)
        if name == queue_key('tts'):
            self.calls += 1
            self.rows += len(rows)
        return rows


async def recovery_index(redis):
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.recovery_worker import RecoveryWorker

    job = 'synthetic-recovery'
    await redis.hset(job_key(job), mapping={'status': 'running', 'revision:tts': '1'})
    queue = queue_key('tts')
    def segment(i):
        return f'{job}:chunk:0:segment:{i}'

    for offset in range(0, 75000, 1000):
        await redis.rpush(queue, *(json.dumps({'job_id': job, 'chunk_index': 0, 'segment_index': i,
                                               'item_id': segment(i), 'revision': '1'})
                                   for i in range(offset, offset + 1000)))
    await redis.rpush(queue, json.dumps({'job_id': job, 'item_id': segment(75000), 'revision': '0'}),
                       json.dumps({'job_id': job, 'item_id': segment(75001) + ':th', 'revision': '1'}))
    worker = RecoveryWorker.__new__(RecoveryWorker)
    worker._redis, worker._blackboard = redis, BlackboardClient(redis)
    await redis.hset(job_key('priority-only'), mapping={'status': 'running', 'revision:metadata': '2'})
    await redis.rpush('queue:metadata:priority', json.dumps({'job_id': 'priority-only', 'item_id': 'priority-only', 'revision': '2'}))
    redis.calls = redis.rows = 0
    start = time.perf_counter()
    await worker._refresh_queue_cache()
    indexed = time.perf_counter()
    assert await worker._cached_queue_contains('metadata', 'priority-only')
    results = []
    for i in range(74972, 75004):
        candidate = RecoveryCandidate(job, segment(i), 'tts', QueueState.QUEUED, RuntimeState.IDLE,
                                      0, 0, None, 0, i)
        results.append((await worker._build_classifier_input(candidate)).queue_contains_item)
    print(f'P1: fixture={await redis.llen(queue)} candidates={len(results)} LRANGE={redis.calls} rows={redis.rows} '
          f'index={indexed - start:.3f}s snapshots={time.perf_counter() - indexed:.3f}s', flush=True)
    assert redis.calls == 1, 'candidate snapshots reread full TTS queue'
    assert results == [True] * 28 + [False] * 4, 'wrong revision or language sibling matched'


async def recovery_cycle(redis):
    from sever.core.keys import all_jobs_key, segment_key
    from sever.recovery.recovery_worker import RecoveryWorker

    job = 'cycle-fixture'
    await redis.sadd(active_jobs_key(), job)
    await redis.sadd(all_jobs_key(), job)
    await redis.hset(job_key(job), mapping={'status': 'running', 'revision:tts': '1'})
    identity = segment_key(job, 0, 75005)
    # Stale shared queue hint amid 75k unrelated TTS rows. A separate failed
    # metadata fixture proves useful progress, not merely a faster empty pass.
    await redis.hset(identity, mapping={'tts_state': 'retry_scheduled', 'queue_state': 'queued', 'runtime_state': 'idle'})
    marker = 'cycle-metadata'
    await redis.sadd(active_jobs_key(), marker)
    await redis.sadd(all_jobs_key(), marker)
    await redis.hset(job_key(marker), mapping={'status': 'running', 'metadata_state': 'running',
                                               'video_url': 'https://fixture.invalid/video'})
    worker = RecoveryWorker(redis, BlackboardClient(redis), None, scan_interval=0)
    worker._running = True
    async def one_cycle(_):
        worker._running = False
    calls = redis.calls
    start = time.perf_counter()
    # Replace only the inter-cycle sleep, not any phase or queue operations.
    with patch('sever.recovery.recovery_worker.asyncio.sleep', one_cycle):
        await asyncio.wait_for(worker.run(), timeout=90)
    elapsed = time.perf_counter() - start
    advanced = await redis.hget(job_key(marker), 'metadata_state') == 'retry_scheduled'
    print(f'P1 full cycle: seconds={elapsed:.3f} tts_LRANGE={redis.calls - calls} metadata_progress={int(advanced)}', flush=True)
    assert advanced, 'full recovery cycle made no metadata progress'


async def crash_audio_metadata(redis):
    from sever.core.keys import chunk_key

    job = 'synthetic-replay'
    parent, queue = job_key(job), queue_key('audio_chunk')
    # Separate synthetic job state from the prior handoff case by finishing its fixture lease first.
    await redis.delete(inflight_key('audio_chunk', job))
    fields = await redis.hgetall(parent)
    await redis.hset(parent, 'audio_chunk_state', 'pending')
    await redis.rpush(queue, json.dumps({'job_id': job, 'item_id': job, 'revision': fields['revision:audio_chunk'],
                                         'audio_replay_admission': fields['audio_replay_admission']}))
    await crash_audio_handoff(redis, 'after-metadata')
    assert await redis.hget(parent, 'num_chunks') == '2'
    assert await redis.hget(parent, 'audio_chunk_state') == 'done'
    assert await redis.hget(chunk_key(job, 0), 'audio_segment_path') == 'a.wav'
    assert await redis.hget(chunk_key(job, 1), 'video_chunk_path') == 'b.mp4'
    assert await redis.hget(chunk_key(job, 0), 'queue_state') == 'queued'
    stt_items = [json.loads(row) for row in await redis.lrange(queue_key('stt'), 0, -1)]
    assert [item['item_id'] for item in stt_items] == [f'{job}:chunk:0', f'{job}:chunk:1']
    print('P0: SIGKILL after metadata commit leaves complete chunk and STT queue state', flush=True)


async def main():
    import logging
    logging.basicConfig(level=logging.INFO)
    async with MeasuredRedis(unix_socket_path='/sock/redis.sock', decode_responses=True) as redis:
        version = (await redis.info('server'))['redis_version']
        await replay(redis)
        await crash_audio_metadata(redis)
        await recovery_index(redis)
        await recovery_cycle(redis)
        print(f'Redis {version}')


asyncio.run(main())
