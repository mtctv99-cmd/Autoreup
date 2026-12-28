import asyncio
from threading import Event
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from sever.api.routes import hunter


@pytest.mark.asyncio
async def test_hunter_accepts_action_before_command_finishes():
    started = Event()
    finish = Event()

    def slow_command(*args):
        started.set()
        assert finish.wait(3)
        return hunter.subprocess.CompletedProcess([], 0, '', '')

    app = FastAPI()
    app.include_router(hunter.router)
    with patch.object(hunter, '_run_python', slow_command), patch.object(
        hunter, '_hunter_status', side_effect=lambda _: 'approved' if finish.is_set() else 'pending',
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            body = {'bvid': 'BV1HunterTest', 'action': 'pl'}
            response = await asyncio.wait_for(client.post('/api/v2/hunter/actions', json=body), 1)
            assert response.status_code == 202
            action = response.json()['data']
            try:
                assert action['state'] == 'running'
                assert await asyncio.to_thread(started.wait, 1)
                duplicate = await client.post('/api/v2/hunter/actions', json=body)
                assert duplicate.json()['data']['id'] == action['id']
                conflict = await client.post('/api/v2/hunter/actions', json={**body, 'action': 'reject'})
                assert conflict.status_code == 409
            finally:
                finish.set()
            for _ in range(50):
                done = await client.get(f"/api/v2/hunter/actions/{action['id']}")
                result = done.json()['data']
                if result['state'] != 'running':
                    break
                await asyncio.sleep(0.02)
            assert result['state'] == 'done'
            assert result['result']['status'] == 'approved'
            repeat = await client.post('/api/v2/hunter/actions', json=body)
            assert repeat.status_code == 409
