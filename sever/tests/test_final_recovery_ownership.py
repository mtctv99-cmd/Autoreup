from unittest.mock import AsyncMock
import json
import pytest
from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import job_key, inflight_key
from sever.core.language_routing import route_missing_language_finals
from sever.recovery.snapshot import RecoverySnapshotBuilder
from sever.tests.test_blackboard import _FakeRedis

@pytest.mark.asyncio
async def test_sweeper_does_not_reset_active_final(monkeypatch):
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'final_concat_state:km': 'running', 'error_code': 'keep'})
    await bb.create_inflight('final_concat', 'j:km', 'worker', 60, {})
    monkeypatch.setattr('sever.core.language_routing.check_stage_readiness', AsyncMock(return_value=type('Ready', (), {'ready': True})()))
    enqueue = AsyncMock()
    result = await route_missing_language_finals(bb, enqueue, 'j', 1, ['km'])
    assert (await bb.get_job_fields('j'))['final_concat_state:km'] == 'running'
    enqueue.assert_not_awaited()
    assert result['final'] == []

@pytest.mark.asyncio
async def test_final_queue_membership_is_language_scoped_including_cache():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.rpush('queue:final_concat', json.dumps({'job_id': 'j', 'item_id': 'j:km', 'language': 'km'}))
    for cache in (None, {'final_concat': {'j:km'}}):
        builder = RecoverySnapshotBuilder(redis, bb, cache)
        assert await builder.queue_contains_item('final_concat:km', 'j')
        assert not await builder.queue_contains_item('final_concat:th', 'j')

@pytest.mark.asyncio
async def test_recovery_schedule_rechecks_claim_at_atomic_commit():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'final_concat_state:km': 'running', 'error_code': 'keep'})
    # Candidate observed stale running; a worker claims before recovery commits.
    assert not await bb.is_inflight_valid('final_concat:km', 'j')
    await bb.create_inflight('final_concat', 'j:km', 'worker', 60, {})
    applied = await bb.schedule_stage_recovery('j', 'final_concat:km', StageState.RUNNING, payload={'job_id': 'j', 'item_id': 'j:km', 'language': 'km'})
    assert not applied
    assert (await bb.get_job_fields('j'))['error_code'] == 'keep'
    assert await redis.lrange('queue:final_concat', 0, -1) == []

@pytest.mark.asyncio
async def test_vi_legacy_claim_protects_recovery_reset():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'final_concat_state': 'running'})
    await bb.create_inflight('final_concat', 'j', 'legacy-worker', 60, {})
    await bb.reset_stage_state_for_recovery('j', 'final_concat:vi')
    assert (await bb.get_job_fields('j'))['final_concat_state'] == 'running'


@pytest.mark.asyncio
@pytest.mark.parametrize('language,lease_id', [('vi', 'j'), ('vi', 'j:vi'), ('km', 'j:km'), ('th', 'job:j:th')])
async def test_executor_late_claim_keeps_worker_state_and_commit(monkeypatch, language, lease_id):
    from sever.recovery.recovery_executor import _execute_recovery
    from sever.recovery.models import RecoveryAction, RecoveryCandidate, QueueState, RuntimeState
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    stage = 'final_concat' if language == 'vi' else f'final_concat:{language}'
    field = 'final_concat_state' if language == 'vi' else f'final_concat_state:{language}'
    await bb.set_job_fields('j', {'status': 'running', field: 'running', 'error_code': 'preserve-owner'})
    monkeypatch.setattr('sever.recovery.recovery_executor.check_stage_readiness', AsyncMock(return_value=type('Ready', (), {'ready': True})()))
    original = bb._recovery_schedule
    async def late_claim(*, keys, args):
        await bb.create_inflight('final_concat', lease_id, 'owner', 60, {})
        return await original(keys=keys, args=args)
    bb._recovery_schedule = late_claim
    candidate = RecoveryCandidate('j', 'j', stage, QueueState.NONE, RuntimeState.PROCESSING, 0, 0, None, None, None, language=language)
    await _execute_recovery(redis, bb, None, RecoveryAction(candidate, 'retry_same_stage', stage, 'stale snapshot'))
    assert (await bb.get_job_fields('j'))[field] == 'running'
    assert (await bb.get_job_fields('j'))['error_code'] == 'preserve-owner'
    assert await redis.lrange('queue:final_concat', 0, -1) == []
    # The original owner remains able to complete its final artifact commit.
    assert await bb.set_job_stage_state_cas('j', stage, StageState.RUNNING, StageState.DONE)

@pytest.mark.asyncio
async def test_final_lease_does_not_block_another_language():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'final_concat_state:th': 'failed'})
    await bb.create_inflight('final_concat', 'j:km', 'km-owner', 60, {})
    assert await bb.schedule_stage_recovery('j', 'final_concat:th', StageState.FAILED, payload={'job_id': 'j', 'item_id': 'j:th', 'language': 'th'})
    assert (await bb.get_job_fields('j'))['final_concat_state:th'] == 'retry_scheduled'

@pytest.mark.asyncio
async def test_final_completed_after_snapshot_is_never_reopened():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'final_concat_state:km': 'done'})
    assert not await bb.schedule_stage_recovery('j', 'final_concat:km', StageState.RUNNING, payload={'job_id': 'j', 'item_id': 'j:km', 'language': 'km'})
    assert await redis.lrange('queue:final_concat', 0, -1) == []

@pytest.mark.asyncio
async def test_bare_final_rollback_uses_source_language_lease(monkeypatch):
    from sever.recovery.recovery_executor import _execute_recovery
    from sever.recovery.models import RecoveryAction, RecoveryCandidate, QueueState, RuntimeState
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'status': 'running', 'final_concat_state': 'failed', 'final_concat_state:km': 'running'})
    await bb.create_inflight('final_concat', 'j:km', 'owner', 60, {})
    monkeypatch.setattr('sever.recovery.recovery_executor.check_stage_readiness', AsyncMock(return_value=type('Ready', (), {'ready': True})()))
    candidate = RecoveryCandidate('j', 'j', 'publish:km', QueueState.NONE, RuntimeState.FAILED, 0, 0, None, None, None, language='km')
    await _execute_recovery(redis, bb, None, RecoveryAction(candidate, 'rollback', 'final_concat', 'missing final'))
    fields = await bb.get_job_fields('j')
    assert fields['final_concat_state'] == 'failed'
    assert fields['final_concat_state:km'] == 'running'
    assert await redis.lrange('queue:final_concat', 0, -1) == []

@pytest.mark.asyncio
@pytest.mark.parametrize('completed_during_check', [False, True])
async def test_done_missing_final_rollback_respects_new_completion(monkeypatch, tmp_path, completed_during_check):
    from sever.recovery.recovery_executor import _execute_recovery
    from sever.recovery.models import RecoveryAction, RecoveryCandidate, QueueState, RuntimeState
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    path = tmp_path / 'final.mp4'
    await bb.set_job_fields('j', {'status': 'running', 'final_concat_state:km': 'done', 'final_video_path:km': str(path), 'updated_at': 'snapshot'})
    monkeypatch.setattr('sever.recovery.recovery_executor.check_stage_readiness', AsyncMock(return_value=type('Ready', (), {'ready': True})()))
    if completed_during_check:
        original = bb._recovery_schedule
        async def complete_before_commit(*, keys, args):
            path.write_bytes(b'new owner artifact')
            await bb.set_job_fields('j', {'final_concat_state:km': 'running'})
            assert await bb.set_job_stage_state_cas('j', 'final_concat:km', StageState.RUNNING, StageState.DONE)
            return await original(keys=keys, args=args)
        bb._recovery_schedule = complete_before_commit
    candidate = RecoveryCandidate('j', 'j', 'final_concat:km', QueueState.NONE, RuntimeState.FAILED, 0, 0, None, None, None, error_code='ArtifactMissing', language='km')
    await _execute_recovery(redis, bb, None, RecoveryAction(candidate, 'rollback', 'final_concat:km', 'missing final artifact'))
    fields = await bb.get_job_fields('j')
    assert fields['final_concat_state:km'] == ('done' if completed_during_check else 'retry_scheduled')
    assert len(await redis.lrange('queue:final_concat', 0, -1)) == (0 if completed_during_check else 1)

@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['terminal', 'deferred'])
async def test_final_metadata_writers_recheck_late_claim(operation):
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure, _mark_candidate_deferred
    from sever.recovery.models import RecoveryCandidate, QueueState, RuntimeState
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'status': 'running', 'final_concat_state:km': 'running', 'runtime_state': 'processing', 'error_code': 'owner'})
    original = bb._recovery_schedule
    async def late_claim(*, keys, args):
        await bb.create_inflight('final_concat', 'j:km', 'owner', 60, {})
        return await original(keys=keys, args=args)
    bb._recovery_schedule = late_claim
    candidate = RecoveryCandidate('j', 'j', 'final_concat:km', QueueState.NONE, RuntimeState.PROCESSING, 0, 0, None, None, None, language='km')
    if operation == 'terminal':
        await _mark_candidate_terminal_failure(redis, bb, candidate, 'stale terminal decision')
    else:
        await _mark_candidate_deferred(bb, candidate, 'final_concat:km', 'stale prerequisites')
    assert await bb.get_job_fields('j') == {'status': 'running', 'final_concat_state:km': 'running', 'runtime_state': 'processing', 'error_code': 'owner'}

@pytest.mark.asyncio
async def test_legacy_final_payload_language_is_not_mistaken_for_vi():
    from sever.recovery.candidate_builder import queue_contains_item
    from sever.recovery.recovery_worker import RecoveryWorker
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await redis.rpush('queue:final_concat', json.dumps({'job_id': 'j', 'item_id': 'j', 'language': 'km'}))
    worker = RecoveryWorker.__new__(RecoveryWorker)
    worker._redis = redis
    await worker._refresh_queue_cache()
    for lookup in (RecoverySnapshotBuilder(redis, bb).queue_contains_item, lambda stage, item: queue_contains_item(redis, stage, item), worker._cached_queue_contains):
        assert await lookup('final_concat:km', 'j')
        assert not await lookup('final_concat', 'j')
        assert not await lookup('final_concat:th', 'j')


@pytest.mark.asyncio
async def test_bare_stage_with_canonical_item_infers_lease_language():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.create_inflight("final_concat", "j:km", "owner", 60, {})
    assert await bb.is_inflight_valid("final_concat", "j:km")
    assert await bb.is_inflight_valid("final_concat", "job:j:km")
    assert not await bb.is_inflight_valid("final_concat:th", "j")


@pytest.mark.asyncio
async def test_scheduling_other_final_lane_preserves_processing_metadata():
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields("j", {"final_concat_state:th": "failed", "runtime_state": "processing", "queue_state": "dequeued", "error_code": "owner", "current_stage": "final_concat:km"})
    await bb.create_inflight("final_concat", "j:km", "owner", 60, {})
    assert await bb.schedule_stage_recovery("j", "final_concat:th", StageState.FAILED, payload={"job_id": "j", "item_id": "j:th", "language": "th"})
    fields = await bb.get_job_fields("j")
    assert fields["runtime_state"] == "processing"
    assert fields["queue_state"] == "dequeued"
    assert fields["error_code"] == "owner"
    assert fields["current_stage"] == "final_concat:km"

@pytest.mark.asyncio
async def test_terminal_cleanup_does_not_remove_newly_enqueued_final():
    from sever.recovery.recovery_executor import _mark_candidate_terminal_failure
    from sever.recovery.models import RecoveryCandidate, QueueState, RuntimeState
    redis = _FakeRedis()
    bb = BlackboardClient(redis)
    await bb.set_job_fields('j', {'status': 'running', 'final_concat_state:km': 'failed', 'recovery_deferred': 'true', 'recovery_deferred_stage': 'final_concat:km', 'recovery_deferred_reason': 'old'})
    payload = json.dumps({'job_id': 'j', 'item_id': 'j:km', 'language': 'km'}, sort_keys=True)
    await redis.rpush('queue:final_concat', payload)
    original = bb._recovery_schedule
    async def fresh_recovery_after_commit(*, keys, args):
        result = await original(keys=keys, args=args)
        await redis.rpush('queue:final_concat', payload)
        return result
    bb._recovery_schedule = fresh_recovery_after_commit
    candidate = RecoveryCandidate('j', 'j', 'final_concat:km', QueueState.NONE, RuntimeState.FAILED, 0, 0, None, None, None, language='km')
    await _mark_candidate_terminal_failure(redis, bb, candidate, 'terminal')
    assert len(await redis.lrange('queue:final_concat', 0, -1)) == 1
    fields = await bb.get_job_fields('j')
    assert 'recovery_deferred' not in fields
    assert 'recovery_deferred_stage' not in fields
    assert 'recovery_deferred_reason' not in fields
