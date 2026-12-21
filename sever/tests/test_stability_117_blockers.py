import json
from datetime import datetime, timezone

import pytest
from fakeredis.aioredis import FakeRedis

from sever.core.blackboard import BlackboardClient
from sever.core.keys import active_jobs_key, chunk_key, inflight_key, job_key, pipeline_active_jobs_key


@pytest.mark.asyncio
async def test_audio_metadata_commit_survives_lost_reply():
    from sever.core.revisions import lease_context, revision_context
    from sever.services.audio_chunk_service import AudioChunkService

    class LostReply(FakeRedis):
        lose = False

        async def hset(self, name, *args, **kwargs):
            result = await super().hset(name, *args, **kwargs)
            if self.lose and 'num_chunks' in (kwargs.get('mapping') or {}):
                raise ConnectionError('lost reply after first write')
            return result

        async def eval(self, script, numkeys, *args):
            result = await super().eval(script, numkeys, *args)
            if self.lose and ('AUDIO_CHUNKS_COMMIT_V1' in script or any(
                    isinstance(arg, str) and '"num_chunks"' in arg for arg in args)):
                raise ConnectionError('lost reply after first write')
            return result

    async with LostReply(decode_responses=True) as redis:
        job = 'persist-fixture'
        lease = inflight_key('audio_chunk', job)
        await redis.hset(job_key(job), mapping={'status': 'running', 'audio_chunk_state': 'running'})
        await redis.set(lease, json.dumps({'lease_token': 'owner'}), ex=60)
        ctx = lease_context.set((lease, 'owner'))
        rev = revision_context.set((job, 'audio_chunk', '0'))
        redis.lose = True
        try:
            with pytest.raises(ConnectionError, match='lost reply'):
                await AudioChunkService(BlackboardClient(redis)).persist_chunks(job, 2, ['a.wav', 'b.wav'],
                                                                               [0, 1, 2], ['a.mp4', 'b.mp4'])
        finally:
            lease_context.reset(ctx)
            revision_context.reset(rev)
        assert await redis.hget(job_key(job), 'num_chunks') == '2'
        assert await redis.hget(job_key(job), 'audio_chunk_state') == 'done'
        assert await redis.hget(chunk_key(job, 0), 'audio_segment_path') == 'a.wav'
        assert await redis.hget(chunk_key(job, 1), 'video_chunk_path') == 'b.mp4'


@pytest.mark.asyncio
async def test_stale_normal_audio_delivery_keeps_slot():
    from sever.workers.job_init_worker import JobInitWorker

    async with FakeRedis(decode_responses=True) as redis:
        job = 'ordinary-audio'
        await redis.sadd(pipeline_active_jobs_key(), job)
        await redis.hset(job_key(job), mapping={'status': 'running', 'audio_chunk_state': 'pending',
                                               'updated_at': '2000-01-01T00:00:00+00:00'})
        await redis.rpush('queue:audio_chunk', json.dumps({'job_id': job, 'item_id': job}))
        worker = JobInitWorker.__new__(JobInitWorker)
        worker._blackboard = BlackboardClient(redis)
        assert await worker._count_active_pipeline_jobs() == 1
        claim = await worker._blackboard.claim_audio_queue_item('fixture', 'owner', 60, datetime.now(timezone.utc).isoformat())
        assert claim and claim['job_id'] == job


@pytest.mark.asyncio
async def test_source_replaced_between_audio_and_video_is_rejected(monkeypatch, tmp_path):
    import shutil
    import subprocess
    from pathlib import Path
    from sever.services.audio_chunk_service import AudioChunkService

    ffmpeg = shutil.which('ffmpeg')
    assert ffmpeg and shutil.which('ffprobe')
    monkeypatch.setenv('SEVER_HWACCEL', 'off')
    source = tmp_path / 'fixture.mp4'
    next_source = tmp_path / 'next.mp4'
    for color, path in [('blue', source), ('red', next_source)]:
        subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', f'color={color}:s=64x64:r=25:d=2',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2', '-c:v', 'libx264',
                        '-c:a', 'aac', str(path)], check=True)
    service = AudioChunkService()
    real_split = service._split_audio_chunks
    def swap(*args):
        paths = real_split(*args)
        next_source.replace(source)
        return paths
    monkeypatch.setattr(service, '_split_audio_chunks', swap)
    output = tmp_path / 'out'
    with pytest.raises(RuntimeError, match='source changed'):
        await service.split_into_chunks('fixture', str(source), None, str(output))
    assert not list(Path(output).rglob('*.json'))


@pytest.mark.asyncio
async def test_nvenc_driver_error_survives_busy_failover(monkeypatch):
    from sever.core import ffmpeg as media
    from sever.core.exceptions import FFmpegError

    async with FakeRedis(decode_responses=True) as redis:
        runner = media.FFmpegRunner.__new__(media.FFmpegRunner)
        runner._redis = redis
        await redis.set('ffmpeg_nvenc:slot:gpu1:1', 'other', ex=60)
        monkeypatch.setattr(media, 'get_render_gpu', lambda: 'auto')
        monkeypatch.setattr(media, 'get_allow_ffmpeg_cpu_fallback', lambda: False)
        monkeypatch.setattr(media, 'get_max_nvenc_sessions', lambda: 1)
        monkeypatch.setattr(media, 'get_nvenc_candidate_gpus', lambda exclude=None, **_: [1] if exclude else [0, 1])
        async def noop(*args, **kwargs):
            pass
        async def acquire(*, gpu_index, **kwargs):
            return (1, 'fixture') if gpu_index == 0 else (None, None)
        async def fail(*args, **kwargs):
            raise FFmpegError('OpenEncodeSessionEx: incompatible driver')
        runner._acquire_nvenc_slot = acquire
        runner._wait_nvenc_oom_cooldown = runner._release_nvenc_slot = noop
        runner._execute_subprocess = fail
        with pytest.raises(FFmpegError, match='incompatible driver'):
            await runner._run_command(['ffmpeg', '-i', 'fixture.mp4', '-c:v', 'h264_nvenc', 'out.mp4'])


@pytest.mark.asyncio
@pytest.mark.parametrize('late', [False, True])
async def test_large_lane_gap_readmits_once_even_if_enqueue_races(late):
    from sever.recovery.recovery_worker import RecoveryWorker
    from sever.recovery.recovery_executor import execute_decision
    from sever.recovery.classifier import classify
    from sever.core.keys import all_jobs_key

    async with FakeRedis(decode_responses=True) as redis:
        job = 'gap-fixture'
        await redis.sadd(active_jobs_key(), job)
        await redis.sadd(all_jobs_key(), job)
        await redis.hset(job_key(job), mapping={'status': 'running', 'metadata_state': 'pending', 'queue_state': 'queued',
                                               'video_url': 'https://fixture.invalid/source', 'revision:metadata': '1'})
        await redis.rpush('queue:metadata:priority', *(['unrelated'] * 150))
        bb = BlackboardClient(redis)
        worker = RecoveryWorker(redis, bb, None)
        candidates = await worker.scan_blackboard()
        assert len(candidates) == 1 and candidates[0].stage == 'metadata'
        candidate = candidates[0]
        decision = classify(await worker._build_classifier_input(candidate))
        if late:
            await redis.rpush('queue:metadata:priority', json.dumps({'job_id': job, 'item_id': job,
                                                                     'revision': '1', 'priority': True}))
        await execute_decision(redis, bb, None, decision, candidate)
        await execute_decision(redis, bb, None, decision, candidate)
        rows = [json.loads(row) for queue in ('queue:metadata', 'queue:metadata:priority')
                for row in await redis.lrange(queue, 0, -1) if row.startswith('{')]
        assert len(rows) == 1 and rows[0]['job_id'] == job
        assert bool(rows[0].get('priority')) == late
        assert await redis.hget(job_key(job), 'queue_state') == 'queued'


@pytest.mark.asyncio
async def test_segment_scan_and_execution_do_not_drop_slice_tails(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from sever.core.keys import all_jobs_key, segment_key
    from sever.recovery.classifier import ClassifierDecisionType
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.recovery_worker import RecoveryWorker

    async with FakeRedis(decode_responses=True) as redis:
        job = 'fairness-fixture'
        await redis.sadd(active_jobs_key(), job)
        await redis.sadd(all_jobs_key(), job)
        await redis.hset(job_key(job), 'status', 'running')
        targets = [segment_key(job, 0, i) for i in range(28)]
        slow = {targets[0], targets[19]}
        for key in targets:
            await redis.hset(key, 'tts_state', 'failed')
        seen = set()
        monkeypatch.setattr('sever.recovery.recovery_worker.classify', lambda _: SimpleNamespace(
            decision_type=ClassifierDecisionType.SKIP))
        async def execute(*args):
            seen.add(args[-1].item_id)
        monkeypatch.setattr('sever.recovery.recovery_worker.recovery_executor.execute_decision', execute)
        for _ in range(len(targets) + 4):
            worker = RecoveryWorker(redis, BlackboardClient(redis), None)
            worker._candidate_batch = 2
            worker._segment_scan_timeout = 0.04
            async def build(key, *, stages):
                if key not in targets:
                    return None
                if key in slow:
                    await asyncio.sleep(0.2)
                return RecoveryCandidate(job, key, 'tts', QueueState.NONE, RuntimeState.FAILED,
                                         0, 0, None, 0, int(key.rpartition(':')[2]))
            async def value(_):
                return 0
            worker._builder.build_candidate = build
            worker._retry_hold_ttl = worker._build_classifier_input = value
            await worker._execute_candidate_batch(await worker.scan_blackboard())
        assert seen == set(targets) - slow


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', ['chunk', 'segment'])
async def test_startup_defer_leaves_concurrent_revision_and_legacy_sibling(monkeypatch, scope):
    from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType
    from sever.startup import resume
    from sever.core.keys import segment_key

    async with FakeRedis(decode_responses=True) as redis:
        job = 'startup-fixture'
        key = chunk_key(job, 0) if scope == 'chunk' else segment_key(job, 0, 0)
        stage = 'overlay_chunk' if scope == 'chunk' else 'tts'
        queue = f'queue:{stage}'
        await redis.hset(job_key(job), mapping={'status': 'running', 'target_languages': '["vi", "en"]'})
        fields = {f'{stage}_state': 'retry_scheduled', 'queue_state': 'queued'}
        await redis.hset(key, mapping=fields)
        sibling = json.dumps({'job_id': job, 'item_id': key, 'language': 'en', 'revision': '2'})
        fresh = json.dumps({'job_id': job, 'item_id': key, 'language': 'vi', 'revision': '2'})
        async def snapshot(*args, **kwargs):
            await redis.hset(job_key(job), f'revision:{stage}', '2')
            await redis.rpush(queue, sibling, fresh)
        monkeypatch.setattr(resume, '_build_startup_classifier_input', snapshot)
        monkeypatch.setattr(resume, 'classify', lambda _: ClassifierDecision(
            ClassifierDecisionType.DEFER_WAITING_PREREQUISITE, stage, 'fixture'))
        if scope == 'chunk':
            await resume._resume_chunk(redis, key, stage, job, 0, key, None, fields=fields)
        else:
            await resume._resume_segment(redis, key, stage, job, 0, 0, key, None, fields=fields)
        assert await redis.lrange(queue, 0, -1) == [sibling, fresh]
        assert await redis.hget(key, 'queue_state') == 'queued'


def test_gate_rejects_hardlinked_source_snapshot(tmp_path):
    import os
    import runpy
    from pathlib import Path

    gate = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/verify_stability_117.py'))
    source, alias = tmp_path / 'source.py', tmp_path / 'alias.py'
    source.write_bytes(b'fixture = 1\n')
    os.link(source, alias)
    snapshot = gate.get('snapshot_bytes')
    assert snapshot is not None, 'gate copies by filename without stable provenance'
    with pytest.raises(ValueError, match='single-link'):
        snapshot(tmp_path, 'alias.py')
    alias.unlink()
    frozen = snapshot(tmp_path, 'source.py')
    source.write_bytes(b'fixture = 2\n')
    assert frozen == b'fixture = 1\n'


@pytest.mark.asyncio
async def test_audio_cutover_drains_before_legacy_rollback(tmp_path):
    from sever.core.queue_consumer import QueueConsumerBase
    from sever.core.revisions import lease_context
    from sever.services.audio_chunk_service import AudioChunkService

    async with FakeRedis(decode_responses=True) as redis:
        bb = BlackboardClient(redis)
        queue = 'queue:audio_chunk'
        now = datetime.now(timezone.utc).isoformat()
        media = tmp_path / 'kept.mp4'
        media.write_bytes(b'fixture media preserved')
        async def seed(job):
            row = {'job_id': job, 'item_id': job}
            await redis.hset(job_key(job), mapping={'status': 'running', 'audio_chunk_state': 'pending'})
            await redis.rpush(queue, json.dumps(row))
            return row
        async def assert_drained():
            assert await redis.llen(queue) == 0
            assert [key async for key in redis.scan_iter(match='inflight:audio_chunk:*')] == []
            assert [key async for key in redis.scan_iter(match='inflight:job_init:*')] == []

        old = await seed('old-fixture')
        assert (await QueueConsumerBase(redis).dequeue(queue))['job_id'] == old['job_id']
        assert await bb.create_inflight('audio_chunk', old['job_id'], 'old', 60, {'job_id': old['job_id']})
        await redis.hset(job_key(old['job_id']), 'audio_chunk_state', 'done')
        await bb.delete_inflight('audio_chunk', old['job_id'])
        await assert_drained()  # stop old consumer here; no overlap

        new = await seed('new-fixture')
        item = await bb.claim_audio_queue_item('new', 'new-owner', 60, now)
        assert item['job_id'] == new['job_id'] and await redis.llen(queue) == 1
        ctx = lease_context.set((inflight_key('audio_chunk', new['job_id']), 'new-owner'))
        try:
            assert await bb.start_claimed_audio_item(item)
            await AudioChunkService(bb).persist_chunks(new['job_id'], 1, ['fixture.wav'], [0, 1], [str(media)])
            await bb.delete_inflight('audio_chunk', new['job_id'])
        finally:
            lease_context.reset(ctx)
        await assert_drained()  # stop new consumer here before rollback
        before = await redis.hgetall(job_key(new['job_id']))
        legacy = await seed('rollback-fixture')
        assert (await QueueConsumerBase(redis).dequeue(queue))['job_id'] == legacy['job_id']
        assert await redis.hgetall(job_key(new['job_id'])) == before
        assert await redis.hget(chunk_key(new['job_id'], 0), 'video_chunk_path') == str(media)
        assert media.read_bytes() == b'fixture media preserved'


@pytest.mark.asyncio
async def test_audio_commit_enqueues_stt_atomically_for_non_vi_job():
    from sever.core.keys import queue_key
    from sever.core.revisions import lease_context, revision_context
    from sever.services.audio_chunk_service import AudioChunkService
    from sever.recovery.candidate_builder import CandidateBuilder

    async with FakeRedis(decode_responses=True) as redis:
        job = 'th-only-job'
        lease = inflight_key('audio_chunk', job)
        await redis.hset(job_key(job), mapping={
            'status': 'running', 'audio_chunk_state': 'running',
            'target_languages': '["th"]', 'revision:stt': '3',
        })
        await redis.set(lease, json.dumps({'lease_token': 'owner'}), ex=60)
        bb = BlackboardClient(redis)
        ctx = lease_context.set((lease, 'owner'))
        rev = revision_context.set((job, 'audio_chunk', '0'))
        try:
            await AudioChunkService(bb).persist_chunks(
                job, 1, ['a.wav'], [0, 1], ['a.mp4'], enqueue_stt=True,
            )
        finally:
            lease_context.reset(ctx)
            revision_context.reset(rev)
        stt_items = [json.loads(r) for r in await redis.lrange(queue_key('stt'), 0, -1)]
        assert stt_items == [{'chunk_index': 0, 'item_id': f'{job}:chunk:0', 'job_id': job, 'revision': '3'}]
        assert await redis.hget(chunk_key(job, 0), 'queue_state') == 'queued'

        # Even if STT delivery is later lost, _queue_gap_stage still finds shared stt_state for ["th"] jobs.
        await redis.delete(queue_key('stt'))
        await redis.hset(chunk_key(job, 0), mapping={'audio_segment_path': __file__, 'video_chunk_path': __file__})
        builder = CandidateBuilder(redis, bb, {})
        gap = await builder._queue_gap_stage(
            job,
            {'target_languages': '["th"]', 'stt_state': 'pending', 'audio_segment_path': __file__, 'video_chunk_path': __file__},
            ('stt',),
            chunk_index=0,
            segment_index=None,
        )
        assert gap == 'stt'


@pytest.mark.asyncio
async def test_parked_normal_audio_reclaims_slot_on_claim_after_cooldown():
    from sever.core.keys import queue_key

    async with FakeRedis(decode_responses=True) as redis:
        job = 'parked-normal-audio'
        await redis.set('pipeline:max_active_jobs', '1')
        await redis.hset(job_key(job), mapping={
            'status': 'running', 'audio_chunk_state': 'retry_scheduled',
            'pipeline_slot_released': 'true', 'stage_retry_at:audio_chunk': '0',
        })
        await redis.rpush(queue_key('audio_chunk'), json.dumps({'job_id': job, 'item_id': job}))
        bb = BlackboardClient(redis)

        # Occupied slot keeps the item in queue without claiming.
        await redis.sadd(pipeline_active_jobs_key(), 'other-job')
        assert await bb.claim_audio_queue_item('w1', 't1', 60, datetime.now(timezone.utc).isoformat()) is None
        assert await redis.llen(queue_key('audio_chunk')) == 1

        # Once a slot frees, claim atomically reclaims the slot and clears pipeline_slot_released.
        await redis.srem(pipeline_active_jobs_key(), 'other-job')
        claim = await bb.claim_audio_queue_item('w1', 't1', 60, datetime.now(timezone.utc).isoformat())
        assert claim and claim['job_id'] == job
        assert await redis.sismember(pipeline_active_jobs_key(), job)
        assert await redis.hget(job_key(job), 'pipeline_slot_released') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', ['chunk', 'segment'])
async def test_startup_resume_does_not_overwrite_concurrent_new_owner(monkeypatch, scope):
    from sever.core.keys import queue_key, segment_key
    from sever.recovery.classifier import ClassifierDecision, ClassifierDecisionType
    from sever.startup import resume

    async with FakeRedis(decode_responses=True) as redis:
        job = 'startup-race'
        stage = 'overlay_chunk' if scope == 'chunk' else 'tts'
        key = chunk_key(job, 0) if scope == 'chunk' else segment_key(job, 0, 0)
        await redis.hset(job_key(job), mapping={'status': 'running', 'target_languages': '["vi"]', f'revision:{stage}': '1'})
        fields = {f'{stage}_state': 'failed', 'queue_state': 'none'}
        await redis.hset(key, mapping=fields)

        async def bump_revision(*args, **kwargs):
            await redis.hset(job_key(job), f'revision:{stage}', '2')
            await redis.hset(key, f'{stage}_state', 'running')

        from types import SimpleNamespace
        async def same_stage(*args, **kwargs):
            return SimpleNamespace(stage=stage, scope=scope)
        monkeypatch.setattr(resume, 'choose_artifact_resume_target', same_stage)
        monkeypatch.setattr(resume, '_build_startup_classifier_input', bump_revision)
        monkeypatch.setattr(resume, 'classify', lambda _: ClassifierDecision(
            ClassifierDecisionType.REQUEUE_SAME_STAGE, stage, 'fixture'))
        if scope == 'chunk':
            resumed = await resume._resume_chunk(redis, key, stage, job, 0, key, None, fields=fields)
        else:
            resumed = await resume._resume_segment(redis, key, stage, job, 0, 0, key, None, fields=fields)
        assert resumed is False
        assert await redis.hget(key, f'{stage}_state') == 'running'
        assert await redis.llen(queue_key(stage)) == 0


@pytest.mark.asyncio
async def test_large_lane_gap_covers_due_retry_scheduled():
    from sever.core.keys import all_jobs_key
    from sever.recovery.classifier import classify
    from sever.recovery.recovery_executor import execute_decision
    from sever.recovery.recovery_worker import RecoveryWorker

    async with FakeRedis(decode_responses=True) as redis:
        job = 'gap-retry-due'
        await redis.sadd(active_jobs_key(), job)
        await redis.sadd(all_jobs_key(), job)
        await redis.hset(job_key(job), mapping={
            'status': 'running', 'metadata_state': 'retry_scheduled', 'queue_state': 'queued',
            'video_url': 'https://fixture.invalid/source', 'revision:metadata': '1',
            'stage_retry_at:metadata': '0',
        })
        await redis.rpush('queue:metadata:priority', *(['unrelated'] * 150))
        bb = BlackboardClient(redis)
        worker = RecoveryWorker(redis, bb, None)
        candidates = await worker.scan_blackboard()
        assert len(candidates) == 1 and candidates[0].stage == 'metadata'
        candidate = candidates[0]
        decision = classify(await worker._build_classifier_input(candidate))
        await execute_decision(redis, bb, None, decision, candidate)
        rows = [json.loads(r) for r in await redis.lrange('queue:metadata', 0, -1) if r.startswith('{')]
        assert len(rows) == 1 and rows[0]['job_id'] == job


@pytest.mark.asyncio
async def test_retry_preserves_observed_revision_and_rejects_revision_bump():
    from sever.core.keys import queue_key
    from sever.core.revisions import ObsoleteRevision
    from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
    from sever.recovery.recovery_executor import _mark_candidate_retry_scheduled, _target_candidate

    async with FakeRedis(decode_responses=True) as redis:
        job = 'rev-fence'
        await redis.hset(job_key(job), mapping={
            'status': 'running', 'download_state': 'failed', 'revision:download': '2',
        })
        candidate = RecoveryCandidate(
            job, job, 'download', QueueState.NONE, RuntimeState.FAILED, 0, 0, None, None, None,
            observed_revision='1',
        )
        targeted = _target_candidate(candidate, 'download')
        assert targeted.observed_revision == '1'
        applied = await _mark_candidate_retry_scheduled(
            BlackboardClient(redis), targeted,
            payload={'job_id': job, 'item_id': job},
        )
        assert applied is False
        assert await redis.llen(queue_key('download')) == 0


@pytest.mark.asyncio
async def test_audio_wav_split_is_isolated_by_lease_token(monkeypatch, tmp_path):
    import numpy as np
    from pathlib import Path
    from sever.core.revisions import lease_context
    from sever.services.audio_chunk_service import AudioChunkService

    out = tmp_path / 'out'
    out.mkdir()
    src = tmp_path / 'src.wav'
    src.write_bytes(b'wav')
    service = AudioChunkService()

    async def fake_resolve(*args, **kwargs):
        return str(src)

    async def fake_video(*args, **kwargs):
        return ['v.mp4']

    monkeypatch.setattr(service, '_resolve_audio_source', fake_resolve)
    monkeypatch.setattr(service, '_split_video_chunks', fake_video)
    monkeypatch.setattr(service, '_probe_duration', lambda _: 2.0)
    monkeypatch.setattr('sever.services.audio_chunk_service.decode_audio', lambda _: (np.zeros((2000, 1), dtype=np.float32), 1000))
    monkeypatch.setattr(service, '_detect_silence_points', lambda *_: [])
    monkeypatch.setattr(service, '_find_best_split_points', lambda *_: [0.0, 2.0])

    job = 'lease-wav-job'
    lease = inflight_key('audio_chunk', job)
    tok1 = lease_context.set((lease, 'owner-a'))
    try:
        r1 = await service.split_into_chunks(job, str(src), None, str(out))
    finally:
        lease_context.reset(tok1)
    tok2 = lease_context.set((lease, 'owner-b'))
    try:
        r2 = await service.split_into_chunks(job, str(src), None, str(out))
    finally:
        lease_context.reset(tok2)
    assert r1['chunk_paths'][0] != r2['chunk_paths'][0]
    assert Path(r1['chunk_paths'][0]).is_file() and Path(r2['chunk_paths'][0]).is_file()
    assert 'audio-run-owner-a' in r1['chunk_paths'][0]
    assert 'audio-run-owner-b' in r2['chunk_paths'][0]

