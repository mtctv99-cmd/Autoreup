#!/usr/bin/env python3
"""Opt-in command adapter for a co-located legacy sever upload queue."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlencode, urlsplit


def gateway(port, api_key, route, fields=None):
    # No proxy, redirects, or automatic retries. Only a co-located gateway can
    # resolve the absolute artifact path sent in this form.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
    headers = {'X-API-Key': api_key}
    body = None
    if fields is not None:
        body = urlencode(fields)
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    try:
        conn.request('POST' if fields is not None else 'GET', '/api/v2/external/' + route,
                     body=body, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError('gateway rejected request')
        data = json.loads(response.read(1024 * 1024))
        if data.get('ok') is not True:
            raise ValueError('invalid gateway response')
        return data
    finally:
        conn.close()


def published_url(platform, url):
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return False
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.username is not None or parts.password is not None:
        return False
    patterns = {
        'youtube': r'https://(?:(?:www[.])?youtube[.]com/(?:watch[?]v=|shorts/)|youtu[.]be/)[a-zA-Z0-9_-]{11}',
        'tiktok': r'https://(?:www[.])?tiktok[.]com/@[a-zA-Z0-9_.-]+/video/[0-9]+',
        'facebook': r'https://(?:www[.])?facebook[.]com/(?:reel/|[a-zA-Z0-9_.-]+/videos/|watch/[?]v=)[0-9]+',
    }
    return bool(re.fullmatch(patterns[platform] + r'/?(?:[?&#].*)?', url, re.ASCII))


def dispatch(request, config, root, api_key, ledger):
    action, item = request['action'], request['item']
    key = item['intent_key']
    channel, platform = item['destination'], item['platform']
    port = config['port']
    if (not key or not channel or channel != item['profile_id'] or
            platform not in ('youtube', 'facebook', 'tiktok') or
            type(port) is not int or not 1 <= port <= 65535):
        raise ValueError('invalid target')
    binding = json.dumps([port, channel, platform, item['final_artifact_key'], item['final_revision']])
    row = ledger.execute('SELECT binding,task FROM dispatch WHERE intent=?', (key,)).fetchone()
    if row:
        previous, task = row
        if previous != binding or not task:
            raise ValueError('manual review required')
        result = gateway(port, api_key, 'upload/' + task)
        url = result.get('uploaded_video_url')
        if (result.get('task_id') == task and result.get('channel_id') == channel and
                result.get('platform') == platform and result.get('status') == 'done' and
                published_url(platform, url)):
            return dict(outcome='confirmed', external_id=url, evidence={'sever_task_id': task})
        return dict(outcome='retry_later' if action == 'reconcile' else 'ambiguous_unknown',
                    reason='awaiting verified publication or manual review')
    if action != 'submit':
        return dict(outcome='retry_later', reason='missing receipt, review legacy queue')

    approval = config['approvals'].get(key)
    if not approval:
        return dict(outcome='retryable', reason='intent not approved', retry_after_ms=60000)
    if (approval['channel_id'] != channel or approval['platform'] != platform or
            approval['final_artifact_key'] != item['final_artifact_key'] or
            not approval['title'].strip() or item['state'] not in ('ready', 'retry_wait') or
            item.get('external_id') is not None):
        raise ValueError('approval mismatch')
    relative = Path(item['final_artifact_key'])
    if relative.anchor or '..' in relative.parts:
        raise ValueError('invalid final key')
    root = root.resolve(strict=True)
    video = (root / relative).resolve(strict=True)
    if (not video.is_relative_to(root) or
            not video.is_file() or video.suffix.lower() != '.mp4' or not video.stat().st_size):
        raise ValueError('invalid final video')
    with video.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != approval['sha256']:
            raise ValueError('unapproved content')
    channels = gateway(port, api_key, 'channels')['channels']
    matches = [c for c in channels if c.get('id') == channel]
    if len(matches) != 1 or matches[0].get('platform') != platform or matches[0].get('session_ready') is not True:
        return dict(outcome='retryable', reason='channel unavailable', retry_after_ms=60000)
    fields = dict(channel_id=channel, title=approval['title'], video_path=str(video), publish_mode='schedule')
    for name in ('series_key', 'episode_number'):
        if item.get(name) is not None:
            fields[name] = item[name]
    # The legacy endpoint allocates its own task ID and offers no idempotency
    # key. Commit the unique reservation BEFORE sending any POST bytes.
    with ledger:
        ledger.execute('INSERT INTO dispatch(intent,binding) VALUES(?,?)', (key, binding))
    result = gateway(port, api_key, 'upload', fields)
    task = result['task_id']
    if (result['channel_id'] != channel or result['platform'] != platform or
            not re.fullmatch(r'ext_[0-9a-f]{12}', task)):
        raise ValueError('unexpected receipt')
    with ledger:
        ledger.execute('UPDATE dispatch SET task=? WHERE intent=?', (task, key))
    return dict(outcome='ambiguous_unknown', reason='queued, awaiting publication')


def run(request, env):
    reconcile = request.get('action') == 'reconcile'
    try:
        if request['action'] not in ('submit', 'reconcile') or env.get('PGRUST_SEVER_WORKER_LIVE') != '1':
            raise ValueError('disabled')
        config = json.loads(Path(env['PGRUST_SEVER_CONFIG']).read_text(encoding='utf-8'))
        api_key = env['SEVER_API_KEY']
        db = Path(config['ledger'])
        if not api_key.strip() or not db.is_absolute() or config.get('enabled') is not True:
            raise ValueError('missing configuration')
        root = Path(env['PGRUST_ARTIFACT_ROOT'])
        if not root.is_absolute():
            raise ValueError('invalid root')
        ledger = sqlite3.connect(db)
        try:
            ledger.execute('PRAGMA synchronous=FULL')
            ledger.execute('CREATE TABLE IF NOT EXISTS dispatch(intent TEXT PRIMARY KEY, binding TEXT NOT NULL, task TEXT UNIQUE)')
            return dispatch(request, config, root, api_key, ledger)
        finally:
            ledger.close()
    except Exception:
        # Never echo gateway headers, response text or credentials to the worker.
        return dict(outcome='retry_later' if reconcile else 'ambiguous_unknown',
                    reason='check bridge configuration, approval and durable receipt')


if __name__ == '__main__':
    print(json.dumps(run(json.load(sys.stdin), os.environ)))
