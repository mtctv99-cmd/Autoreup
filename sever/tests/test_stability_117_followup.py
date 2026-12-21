import json

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import active_jobs_key, chunk_key, inflight_key, job_key
from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
from sever.recovery.recovery_executor import execute_decision


@pytest.mark.asyncio
@pytest.mark.parametrize('race', ['revision', 'lease', 'sibling-queue', 'sibling-lease'])
async def test_overlay_defer_fences_target_and_preserves_sibling(race):
    from fakeredis.aioredis import FakeRedis

    async with FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, queue = 'overlay-fixture', 'queue:overlay_chunk'
        scope = chunk_key(job, 0)
        await redis.sadd(active_jobs_key(), job)
        await redis.hset(job_key(job), mapping={'status': 'running', 'revision:overlay_chunk': '1',
                                               'target_languages': '["vi", "en"]'})
        await redis.hset(scope, mapping={'overlay_chunk_state': 'pending', 'overlay_chunk_state:en': 'pending',
                                       'queue_state': 'queued'})
        item = f'{scope}:vi'
        candidate = RecoveryCandidate(job, item, 'overlay_chunk', QueueState.QUEUED, RuntimeState.IDLE,
                                      0, 0, None, 0, None)
        candidate.observed_revision = '1'
        row = json.dumps({'job_id': job, 'item_id': item, 'chunk_index': 0, 'language': 'vi',
                          'revision': '2' if race == 'revision' else '1'})
        await redis.rpush(queue, row)
        sibling = json.dumps({'job_id': job, 'item_id': scope, 'chunk_index': 0, 'language': 'en', 'revision': '1'})
        if race == 'revision':
            await redis.hset(job_key(job), 'revision:overlay_chunk', '2')
        if race in {'lease', 'sibling-lease'}:
            await redis.set(inflight_key('overlay_chunk', item if race == 'lease' else f'{scope}:en'), '{}', ex=60)
        if race == 'sibling-queue':
            await redis.rpush(queue, sibling)
        decision = ClassifierDecision(ClassifierDecisionType.DEFER_WAITING_PREREQUISITE, 'overlay_chunk', 'fixture')
        await execute_decision(redis, bb, None, decision, candidate)
        assert await redis.hget(scope, 'queue_state') == 'queued'
        assert await redis.lrange(queue, 0, -1) == (
            [row] if race in {'revision', 'lease'} else [sibling] if race == 'sibling-queue' else []
        )
        assert await redis.hget(scope, 'recovery_deferred') == (None if race in {'revision', 'lease'} else 'true')


@pytest.mark.asyncio
async def test_terminal_does_not_mutate_new_metadata_revision():
    from fakeredis.aioredis import FakeRedis

    async with FakeRedis(decode_responses=True) as redis:
        job, queue = 'metadata-fixture', 'queue:metadata:priority'
        bb = BlackboardClient(redis)
        await redis.sadd(active_jobs_key(), job)
        await redis.hset(job_key(job), mapping={'status': 'running', 'revision:metadata': '2',
                                               'metadata_state': 'failed', 'queue_state': 'queued'})
        row = json.dumps({'job_id': job, 'item_id': job, 'revision': '2'})
        await redis.rpush(queue, row)
        candidate = RecoveryCandidate(job, job, 'metadata', QueueState.QUEUED, RuntimeState.FAILED,
                                      0, 0, None, None, None)
        candidate.observed_revision = '1'
        await execute_decision(redis, bb, None, ClassifierDecision(ClassifierDecisionType.TERMINAL_FAILURE,
                              'metadata', 'stale observation'), candidate)
        assert await redis.hget(job_key(job), 'status') == 'running'
        assert await redis.lrange(queue, 0, -1) == [row]


@pytest.mark.asyncio
async def test_large_queue_miss_does_not_reread_or_clear_unproved_membership():
    from fakeredis.aioredis import FakeRedis

    class MeasuredRedis(FakeRedis):
        ranges = 0

        async def lrange(self, name, start, end):
            self.ranges += 1
            return await super().lrange(name, start, end)

    async with MeasuredRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job = 'large-fixture'
        await redis.hset(job_key(job), mapping={'status': 'running', 'metadata_state': 'pending', 'queue_state': 'queued'})
        await redis.rpush('queue:metadata:priority', *(['unrelated'] * 5000))
        candidate = RecoveryCandidate(job, job, 'metadata', QueueState.QUEUED, RuntimeState.IDLE,
                                      0, 0, None, None, None)
        decision = ClassifierDecision(ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE, 'metadata', 'cache miss')
        await execute_decision(redis, bb, None, decision, candidate)
        assert redis.ranges == 0
        assert await redis.hget(job_key(job), 'queue_state') == 'queued'


@pytest.mark.asyncio
async def test_recovery_cycle_continues_after_worker_recreation(monkeypatch):
    from fakeredis.aioredis import FakeRedis
    from sever.recovery.recovery_worker import RecoveryWorker
    from types import SimpleNamespace

    async with FakeRedis(decode_responses=True) as redis:
        candidates = [RecoveryCandidate(job, job, 'metadata', QueueState.NONE, RuntimeState.IDLE,
                                        0, 0, None, None, None) for job in ('a', 'b')]
        seen = []
        async def execute(*args):
            seen.append(args[-1].job_id)

        monkeypatch.setattr('sever.recovery.recovery_worker.recovery_executor.execute_decision', execute)
        monkeypatch.setattr('sever.recovery.recovery_worker.classify', lambda _: SimpleNamespace(
            decision_type=ClassifierDecisionType.SKIP))
        for _ in range(2):
            worker = RecoveryWorker.__new__(RecoveryWorker)
            worker._redis, worker._blackboard, worker._event_emitter = redis, BlackboardClient(redis), None
            worker._candidate_timeout, worker._candidate_batch = 1, 1
            async def hold(_):
                return 0
            async def snapshot(_):
                return None
            worker._retry_hold_ttl, worker._build_classifier_input = hold, snapshot
            execute_cycle = getattr(worker, '_execute_candidate_batch', None)
            assert execute_cycle is not None, 'worker has no bounded resumable execution phase'
            await execute_cycle(candidates)
        assert seen == ['a', 'b']


@pytest.mark.asyncio
async def test_video_checkpoint_resume_is_byte_identical_and_source_bound(monkeypatch, tmp_path):
    import os
    import shutil
    import subprocess
    from sever.core.ffmpeg import FFmpegRunner
    from sever.services.audio_chunk_service import AudioChunkService

    ffmpeg = shutil.which('ffmpeg')
    assert ffmpeg and shutil.which('ffprobe'), 'fixture needs FFmpeg/ffprobe'
    monkeypatch.setenv('SEVER_HWACCEL', 'off')
    source = tmp_path / 'source.mp4'
    output_dir = tmp_path / 'output'
    output_dir.mkdir()
    legacy = output_dir / 'video_chunk_0.mp4'
    legacy.write_bytes(b'preserve legacy output')

    def build(color):
        subprocess.run([ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i',
                        f'color={color}:s=64x64:r=25:d=2', '-c:v', 'libx264', str(source)], check=True)

    build('blue')
    original = FFmpegRunner.extract_segment
    calls = []

    async def extract(self, input_path, output_path, start, duration):
        calls.append(start)
        if start == 1 and calls == [0, 1]:
            raise RuntimeError('fixture interruption after first commit')
        return await original(self, input_path, output_path, start, duration)

    monkeypatch.setattr(FFmpegRunner, 'extract_segment', extract)
    with pytest.raises(RuntimeError, match='fixture interruption'):
        await AudioChunkService()._split_video_chunks(str(source), [0, 1, 2], str(output_dir))
    assert legacy.read_bytes() == b'preserve legacy output'
    paths = await AudioChunkService()._split_video_chunks(str(source), [0, 1, 2], str(output_dir))
    from pathlib import Path
    first = Path(paths[0]).read_bytes()
    assert calls == [0, 1, 1]
    assert await AudioChunkService()._split_video_chunks(str(source), [0, 1, 2], str(output_dir)) == paths
    assert Path(paths[0]).read_bytes() == first
    assert calls == [0, 1, 1]
    changed_trim = await AudioChunkService()._split_video_chunks(str(source), [0, 0.75, 2], str(output_dir))
    assert changed_trim != paths and Path(paths[0]).read_bytes() == first
    stat = source.stat()
    build('red')
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    changed = await AudioChunkService()._split_video_chunks(str(source), [0, 1, 2], str(output_dir))
    assert changed != paths and Path(paths[0]).read_bytes() == first
    assert Path(changed[0]).read_bytes() != first


@pytest.mark.asyncio
async def test_audio_nvenc_capacity_parks_without_business_retry():
    from sever.core.exceptions import FFmpegError
    from sever.workers.audio_chunk_worker import AudioChunkWorker
    from sever.core.inflight import InflightService
    from sever.core.metrics import MetricsAdapter
    from fakeredis.aioredis import FakeRedis

    async with FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        job, queue = 'nvenc-fixture', 'queue:audio_chunk'
        await redis.hset(job_key(job), mapping={'status': 'running', 'audio_chunk_state': 'running', 'retry_count': '500'})
        worker = AudioChunkWorker(redis, bb, None, None, InflightService(bb), MetricsAdapter(redis),
                                  'audio_chunk', queue, 'fixture')
        from sever.core import exceptions
        capacity = getattr(exceptions, 'NVENCCapacityError', FFmpegError)
        assert worker._transient_retry_delay({}, FFmpegError('incompatible driver'), 0) == 0
        assert worker._transient_retry_delay({}, FFmpegError('invalid data found'), 0) == 0
        await worker.handle_controlled_error({'job_id': job, 'item_id': job}, capacity('fixture capacity busy'))
        fields = await bb.get_job_fields(job)
        assert fields['audio_chunk_state'] == 'retry_scheduled'
        assert float(fields['stage_retry_at:audio_chunk']) > 0
        assert fields['retry_count'] == '500'
        assert await redis.llen(queue) == 0
        await redis.hset(job_key(job), 'stage_retry_at:audio_chunk', '1')
        candidate = RecoveryCandidate(job, job, 'audio_chunk', QueueState.NONE, RuntimeState.IDLE,
                                      500, 0, None, None, None, error_code='NVENCCapacityError')
        decision = ClassifierDecision(ClassifierDecisionType.REQUEUE_SAME_STAGE, 'audio_chunk', 'cooldown due')
        await execute_decision(redis, bb, None, decision, candidate)
        assert await redis.llen(queue) == 1
        assert await redis.hget(job_key(job), 'retry_count') == '500'


def test_gate_unapproved_valid_digest_stops_before_lookup(monkeypatch, capsys):
    import runpy
    import sys
    from pathlib import Path

    gate = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/verify_stability_117.py'))
    monkeypatch.setattr(sys, 'argv', ['gate', '--redis-image', 'sha256:' + 'b' * 64,
                                      '--suite-image', 'sha256:' + 'c' * 64])
    monkeypatch.setattr(gate['shutil'], 'which', lambda _: pytest.fail('unapproved digest reached executable lookup'))
    assert gate['main']() == 2
    assert 'duyệt' in capsys.readouterr().out
