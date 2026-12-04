from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from sever.core.exceptions import FFmpegTimeoutError
from sever.core.ffmpeg import FFmpegRunner, _FFmpegProgressTracker


def runner():
    return FFmpegRunner.__new__(FFmpegRunner)


def test_progress_parser_handles_split_records_cr_and_monotonic_counters():
    progress = _FFmpegProgressTracker()
    assert not progress.feed(b'warning: decode failed\rframe= 1 time=00:00:')
    assert progress.feed(b'01.00 size=1kB\r')
    assert not progress.feed(b'frame= 1 time=00:00:01.00 size=1kB\r')
    assert not progress.feed(b'frame= 0 time=00:00:00.50 size=0kB\n')
    assert progress.feed(b'out_time_us=2000000\nprogress=continue\r\n')
    assert not progress.feed(b'out_time_ms=2000000\nout_time=00:00:02.00\n')
    assert progress.feed(b'total_size=2048\n')
    assert not progress.feed(b'total_size=2048\nprogress=continue\n')
    assert progress.feed(b'out_time=00:00:03.25\n')
    assert not progress.feed(b'warning ' * 10_000)
    assert len(progress.pending) <= 8192


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['warning: retrying filter', 'frame=    1 fps=0.0 time=00:00:00.00 size=0kB'])
async def test_stderr_chatter_without_advancement_stalls_and_reaps(monkeypatch, tmp_path: Path, status):
    processes = []
    original = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    script = "import sys,time\nfor i in range(100):\n sys.stderr.write(" + repr(status + '\r') + ");sys.stderr.flush();time.sleep(.05)"
    with pytest.raises(FFmpegTimeoutError, match='stalled'):
        await runner()._execute_subprocess([sys.executable, '-u', '-c', script, str(tmp_path / 'buffered.mp4')], timeout=2.5, stall_timeout=.4)
    assert processes[0].returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['stats', 'progress', 'progress_stdout', 'file', 'pipe'])
async def test_real_advancement_keeps_buffered_render_alive(tmp_path: Path, mode):
    output = str(tmp_path / 'output.mp4')
    bodies = {
        'stats': "sys.stderr.write('fra');sys.stderr.flush();time.sleep(.01);sys.stderr.write('me= %d fps=1 time=00:00:%05.2f size=0kB\\r' % (i+1,(i+1)/10));sys.stderr.flush()",
        'progress': "sys.stderr.write('out_time_');sys.stderr.flush();time.sleep(.01);sys.stderr.write('us=%d\\nprogress=continue\\n' % ((i+1)*10000));sys.stderr.flush()",
        'progress_stdout': "sys.stdout.write('out_time_');sys.stdout.flush();time.sleep(.01);sys.stdout.write('us=%d\\nprogress=continue\\n' % ((i+1)*10000));sys.stdout.flush()",
        'file': "open(sys.argv[1],'ab').write(b'x')",
        'pipe': "sys.stdout.buffer.write(b'encoded-media');sys.stdout.buffer.flush()",
    }
    script = 'import sys,time\nfor i in range(16):\n ' + bodies[mode] + ';time.sleep(.1)'
    cmd = [sys.executable, '-u', '-c', script, '-' if mode == 'pipe' else output]
    if mode == 'progress_stdout':
        cmd.extend(['-progress', 'pipe:1'])
    stdout, stderr = await runner()._execute_subprocess(cmd, timeout=4, stall_timeout=.5)
    if mode == 'pipe':
        assert stdout == b'encoded-media' * 16
    elif mode == 'progress_stdout':
        assert b'out_time_us=160000' in stdout
    elif mode != 'file':
        assert stderr


@pytest.mark.asyncio
async def test_cancellation_kills_and_reaps_child(monkeypatch):
    spawned = asyncio.Event()
    processes = []
    original = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        spawned.set()
        return process

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    task = asyncio.create_task(runner()._execute_subprocess([sys.executable, '-u', '-c', 'import time;time.sleep(30)'], timeout=40))
    await spawned.wait()
    await asyncio.sleep(.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None


@pytest.mark.asyncio
async def test_advancing_progress_does_not_bypass_total_timeout(tmp_path: Path):
    script = "import sys,time\nfor i in range(100):\n sys.stderr.write('frame=%d\\r' % (i+1));sys.stderr.flush();time.sleep(.05)"
    with pytest.raises(FFmpegTimeoutError, match='timed out'):
        await runner()._execute_subprocess([sys.executable, '-u', '-c', script, str(tmp_path / 'buffered.mp4')], timeout=.8, stall_timeout=.5)


@pytest.mark.asyncio
async def test_stdout_progress_chatter_is_not_media_progress():
    script = "import sys,time\nfor i in range(100):\n sys.stdout.write('progress=continue\\n');sys.stdout.flush();time.sleep(.05)"
    with pytest.raises(FFmpegTimeoutError, match='stalled'):
        await runner()._execute_subprocess([sys.executable, '-u', '-c', script, '-progress', 'pipe:1'], timeout=2.5, stall_timeout=.4)


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['cancel', 'stall'])
async def test_flooded_pipes_are_drained_on_termination(monkeypatch, tmp_path: Path, stop):
    original = asyncio.create_subprocess_exec
    processes = []
    started = asyncio.Event()

    async def spawn(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    script = "import os,time\nwhile True:\n os.write(1,b'x'*65536);os.write(2,b'warning '*8192);time.sleep(.001)"
    task = asyncio.create_task(runner()._execute_subprocess(
        [sys.executable, '-u', '-c', script, str(tmp_path / 'no-progress.mp4')], timeout=5, stall_timeout=.3))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        if stop == 'cancel':
            await asyncio.sleep(.1)
            task.cancel()
        error = asyncio.CancelledError if stop == 'cancel' else FFmpegTimeoutError
        with pytest.raises(error):
            await asyncio.wait_for(asyncio.shield(task), timeout=3)
        assert processes[0].returncode is not None
    finally:
        # Owned-child cleanup must also run if this regression catches a hang.
        for process in processes:
            if process.returncode is None:
                process.kill()
            for reader in (process.stdout, process.stderr):
                if reader is not None:
                    reader._transport.close()
            await asyncio.wait_for(process.wait(), timeout=2)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
