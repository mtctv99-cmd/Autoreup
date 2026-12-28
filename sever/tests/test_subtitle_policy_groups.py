import pytest
from unittest.mock import AsyncMock
from sever.services import subtitle_policy

@pytest.mark.asyncio
@pytest.mark.parametrize('channels', [['yt','fb','tt'], ['fb','tt','yt']])
async def test_policy_groups_follow_destinations(monkeypatch, channels):
    targets = {'yt': {'platform':'youtube'}, 'fb': {'platform':'facebook'}, 'tt': {'platform':'tiktok'}}
    monkeypatch.setattr(subtitle_policy, 'get_upload_target', AsyncMock(side_effect=lambda key: targets[key]))
    groups = dict(await subtitle_policy.resolve_subtitle_policy_groups(None, channels))
    assert groups == {'boxblur':['yt'], 'keep':['fb','tt']}

def test_series_policy_identity():
    assert subtitle_policy.policy_series_key('series','boxblur') != subtitle_policy.policy_series_key('series','keep')
@pytest.mark.asyncio
async def test_api_pair_and_primary(monkeypatch):
    from sever.api.services import jobs
    from sever.tests.test_blackboard import _FakeRedis
    monkeypatch.setattr(subtitle_policy, 'resolve_subtitle_policy_groups', AsyncMock(return_value=[('boxblur',['yt']),('keep',['fb'])]))
    single = AsyncMock(side_effect=[{'job_id':'one'}, {'job_id':'two'}])
    monkeypatch.setattr(jobs, '_create_single_job_payload', single)
    redis = _FakeRedis()
    result = await jobs.create_job_payload(redis, source_url='https://test/video',title='title',target_channels=['yt','fb'])
    assert result == {'job_id':'one', 'job_ids':['one','two']}
    assert [call.kwargs['subtitle_policy'] for call in single.await_args_list] == ['boxblur','keep']

@pytest.mark.asyncio
async def test_legacy_collision_creates_nothing(monkeypatch):
    from sever.api.services import jobs
    monkeypatch.setattr(subtitle_policy, 'resolve_subtitle_policy_groups', AsyncMock(return_value=[('keep',['fb'])]))
    monkeypatch.setattr(jobs.BlackboardClient, 'job_is_active', AsyncMock(return_value=True))
    single = AsyncMock()
    monkeypatch.setattr(jobs, '_create_single_job_payload', single)
    redis = type('Redis', (), {'get': AsyncMock(return_value='legacy'), 'register_script': lambda self, script: None})()
    with pytest.raises(ValueError,match='legacy'):
        await jobs.create_job_payload(redis,source_url='https://test/video', title=None,target_channels=['fb'])
    single.assert_not_called()

@pytest.mark.asyncio
async def test_real_creation_pair_retry_reuses_first_after_partial_failure(monkeypatch):
    from sever.api.services import jobs
    from sever.tests.test_blackboard import _FakeRedis
    targets = {'yt': {'platform':'youtube'}, 'fb': {'platform':'facebook'}}
    monkeypatch.setattr(subtitle_policy,'get_upload_target',AsyncMock(side_effect=lambda cid: targets[cid]))
    redis = _FakeRedis()
    original = jobs._create_single_job_payload
    async def fail_second(*args, **kwargs):
        if kwargs['subtitle_policy'] == 'keep':
            raise RuntimeError('second failed')
        return await original(*args, **kwargs)
    monkeypatch.setattr(jobs,'_create_single_job_payload',fail_second)
    with pytest.raises(RuntimeError):
        await jobs.create_job_payload(redis, source_url='https://test/pair',title=None,target_channels=['yt','fb'])
    monkeypatch.setattr(jobs,'_create_single_job_payload',original)
    result = await jobs.create_job_payload(redis,source_url='https://test/pair',title=None,target_channels=['fb','yt'])
    repeated = await jobs.create_job_payload(redis,source_url='https://test/pair',title=None,target_channels=['yt','fb'])
    assert set(result['job_ids']) == set(repeated['job_ids'])
    assert len(await redis.lrange('queue:job_init',0,-1)) == 2
@pytest.mark.asyncio
async def test_same_policy_different_destinations_conflicts(monkeypatch):
    from sever.api.services import jobs
    from sever.tests.test_blackboard import _FakeRedis
    monkeypatch.setattr(subtitle_policy,'get_upload_target',AsyncMock(return_value={'platform':'facebook'}))
    redis = _FakeRedis()
    await jobs.create_job_payload(redis,source_url='https://test/conflict',title=None,target_channels=['fb1'])
    with pytest.raises(ValueError,match='different destinations'):
        await jobs.create_job_payload(redis,source_url='https://test/conflict',title=None,target_channels=['fb2'])
