from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sever.workers.overlay_chunk_worker import OverlayChunkInput, OverlayChunkWorker

@pytest.mark.asyncio
@pytest.mark.parametrize('policy', ['keep', 'boxblur'])
async def test_execute_preserves_policy_through_real_dynamic_prepare(tmp_path, policy):
    source = tmp_path / 'original.mp4'
    source.write_bytes(b'original')
    captured = {}
    async def render(src, segments, output, config, duration):
        captured.update(config)
        Path(output).write_bytes(b'rendered')
        return True
    worker = OverlayChunkWorker.__new__(OverlayChunkWorker)
    worker._service = SimpleNamespace(_render_single_pass=render)
    worker._watermark_service = SimpleNamespace(detect_segment_subtitles=AsyncMock(return_value=[{'label': 'subtitle', 'x': 10, 'y': 80, 'w': 100, 'h': 20, 'mode': 'telea'}]))
    logo = {'label': 'logo', 'x': 1, 'y': 1, 'w': 10, 'h': 10, 'mode': 'delogo'}
    config = {'subtitle_policy': policy, 'remove_sub': policy == 'boxblur', 'blur_regions': [logo], 'subtitle': {'enabled': False}}
    inp = OverlayChunkInput(job_id='job', chunk_index=0, source_video=str(source), segments=[{'start': 0, 'end': 1}], output_path=str(tmp_path / 'render.mp4'), render_config=config, duration_ms=1000)
    output = await worker.execute_stage(inp)
    assert Path(output.output_path).read_bytes() == b'rendered'
    assert captured['subtitle']['enabled'] is False
    assert logo in captured['blur_regions']
    if policy == 'boxblur':
        worker._watermark_service.detect_segment_subtitles.assert_awaited_once()
        assert next(r for r in captured['blur_regions'] if r['label'] == 'subtitle')['mode'] == 'boxblur'
    else:
        worker._watermark_service.detect_segment_subtitles.assert_not_awaited()
        assert captured['blur_regions'] == [logo]
