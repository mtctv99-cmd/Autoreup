"""Tests for telemetry module."""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from sever.telemetry.client import track, track_batch, get_user_id


@pytest.mark.asyncio
async def test_track_disabled_when_no_api_key():
    """track() should not send when AMPLITUDE_API_KEY is empty."""
    with patch('sever.telemetry.client.AMPLITUDE_API_KEY', ''):
        with patch('sever.telemetry.client.httpx.AsyncClient') as mock_client:
            await track('test.event', {'prop': 'value'})
            mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_track_disabled_when_disabled():
    """track() should not send when AMPLITUDE_ENABLED is false."""
    with patch('sever.telemetry.client.AMPLITUDE_ENABLED', False):
        with patch('sever.telemetry.client.httpx.AsyncClient') as mock_client:
            await track('test.event', {'prop': 'value'})
            mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_track_sends_event():
    """track() should send event to Amplitude API."""
    with patch('sever.telemetry.client.AMPLITUDE_API_KEY', 'test_key'):
        with patch('sever.telemetry.client.AMPLITUDE_ENABLED', True):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {'code': 200}

            mock_client = AsyncMock()
            mock_client.__aenter__.return_value.post = AsyncMock(return_value=mock_response)

            with patch('sever.telemetry.client.httpx.AsyncClient', return_value=mock_client):
                await track('test.event', {'prop': 'value'})

                # Verify post was called
                mock_client.__aenter__.return_value.post.assert_called_once()
                call_args = mock_client.__aenter__.return_value.post.call_args

                # Verify URL
                assert call_args[0][0] == 'https://api2.amplitude.com/2/httpapi'

                # Verify payload structure
                payload = call_args[1]['json']
                assert 'api_key' in payload
                assert 'events' in payload
                assert len(payload['events']) == 1
                assert payload['events'][0]['event_type'] == 'test.event'
                assert payload['events'][0]['event_properties'] == {'prop': 'value'}


@pytest.mark.asyncio
async def test_track_batch_sends_multiple_events():
    """track_batch() should send multiple events in one request."""
    with patch('sever.telemetry.client.AMPLITUDE_API_KEY', 'test_key'):
        with patch('sever.telemetry.client.AMPLITUDE_ENABLED', True):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {'code': 200}

            mock_client = AsyncMock()
            mock_client.__aenter__.return_value.post = AsyncMock(return_value=mock_response)

            with patch('sever.telemetry.client.httpx.AsyncClient', return_value=mock_client):
                events = [
                    {'event_name': 'event1', 'properties': {'a': 1}},
                    {'event_name': 'event2', 'properties': {'b': 2}},
                ]
                await track_batch(events)

                # Verify post was called
                mock_client.__aenter__.return_value.post.assert_called_once()
                call_args = mock_client.__aenter__.return_value.post.call_args

                # Verify payload has 2 events
                payload = call_args[1]['json']
                assert len(payload['events']) == 2


def test_get_user_id():
    """get_user_id() should return usr_{hostname}."""
    user_id = get_user_id()
    assert user_id.startswith('usr_')
    assert len(user_id) > 4


@pytest.mark.asyncio
async def test_track_handles_http_error():
    """track() should handle HTTP errors gracefully."""
    with patch('sever.telemetry.client.AMPLITUDE_API_KEY', 'test_key'):
        with patch('sever.telemetry.client.AMPLITUDE_ENABLED', True):
            mock_client = AsyncMock()
            mock_client.__aenter__.return_value.post = AsyncMock(side_effect=Exception('Network error'))

            with patch('sever.telemetry.client.httpx.AsyncClient', return_value=mock_client):
                # Should not raise exception
                await track('test.event', {'prop': 'value'})
