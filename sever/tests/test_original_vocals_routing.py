from unittest.mock import AsyncMock
import pytest
from sever.config.runtime_settings import resolve_job_workflow_mode, snapshot_workflow_mode
from sever.services.overlay_render_service import OverlayRenderService
from sever.workers.tts_worker import TTSWorker

@pytest.mark.asyncio
async def test_snapshot_strict_and_legacy_stable():
    bb = AsyncMock()
    assert await resolve_job_workflow_mode(bb, 'j', {'workflow_mode': 'tts_dubbed'}) == 'tts_dubbed'
    fields = {}
    snapshot_workflow_mode(fields, {'workflow': {'mode': 'original_vocals'}})
    assert await resolve_job_workflow_mode(bb, 'j', fields) == 'original_vocals'
    with pytest.raises(ValueError):
        snapshot_workflow_mode({}, {'workflow': {'mode': 'typo'}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('legacy_mode', 'expected'),
    [
        ('tts_dubbed', 'tts_dubbed'),
        ('subtitle_only', 'subtitle_only'),
        ('original_vocals', 'tts_dubbed'),
        ('', 'tts_dubbed'),
        (None, 'tts_dubbed'),
    ],
)
async def test_legacy_jobs_keep_safe_effective_legacy_workflow(monkeypatch, legacy_mode, expected):
    import sever.config.runtime_settings as settings

    get_config = AsyncMock(return_value={'workflow': {'mode': legacy_mode}})
    monkeypatch.setattr(settings, 'get_render_config', get_config)
    board = AsyncMock()
    fields = {'render_profile_id': 'profile-7'}
    board.get_job_fields.return_value = fields

    actual = await settings.resolve_job_workflow_mode(board, 'legacy-job')

    assert actual == expected
    board.get_job_fields.assert_awaited_once_with('legacy-job')
    get_config.assert_awaited_once_with('profile-7')
    board.set_job_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_job_workflow_snapshot_wins_over_current_global_mode(monkeypatch):
    import sever.config.runtime_settings as settings

    get_config = AsyncMock(return_value={'workflow': {'mode': 'subtitle_only'}})
    monkeypatch.setattr(settings, 'get_render_config', get_config)
    board = AsyncMock()

    actual = await settings.resolve_job_workflow_mode(
        board, 'new-job', {'workflow_mode': 'original_vocals'}
    )

    assert actual == 'original_vocals'
    board.get_job_fields.assert_not_awaited()
    get_config.assert_not_awaited()

@pytest.mark.asyncio
async def test_stale_tts_does_not_drain_or_generate():
    worker = TTSWorker.__new__(TTSWorker)
    worker._blackboard = AsyncMock()
    worker._blackboard.get_job_fields.return_value = {'workflow_mode': 'original_vocals'}
    worker._drain_batch_items = AsyncMock()
    worker._adapter = AsyncMock()
    await worker._process_item({'job_id': 'j'})
    worker._drain_batch_items.assert_not_awaited()
    worker._adapter.generate.assert_not_awaited()

def test_original_subtitles_keep_exact_source_spans():
    service = OverlayRenderService.__new__(OverlayRenderService)
    segs = [{'abs_start_ms': 100, 'abs_end_ms': 900, 'tts_path': '', 'tts_duration_ms': 800, 'translated_text': 'voice'},
            {'abs_start_ms': 900, 'abs_end_ms': 1200, 'tts_path': '', 'tts_duration_ms': 300, 'translated_text': 'next'}]
    plan = service._build_overlay_plan(segs, 2000, {'_workflow_mode': 'original_vocals'})
    assert [(e.plan_start_ms,e.plan_duration_ms) for e in plan.entries] == [(100,800),(900,300)]
    assert [e.translated_text for e in plan.entries] == ['voice','next']


@pytest.mark.asyncio
async def test_speechless_chunk_still_emits_overlay():
    from sever.workers.translate_worker import TranslateWorker, TranslateOutput
    worker = TranslateWorker.__new__(TranslateWorker)
    worker._blackboard = AsyncMock()
    worker._blackboard.get_job_fields.return_value = {'workflow_mode': 'original_vocals'}
    worker._queue_consumer = AsyncMock()
    await worker.emit_next(TranslateOutput('j', [{'chunk_index': 0, 'segments': [], 'language': 'vi'}]))
    worker._queue_consumer.enqueue.assert_awaited_once()
    assert worker._queue_consumer.enqueue.call_args.args[0] == 'queue:overlay_chunk'


@pytest.mark.asyncio
@pytest.mark.parametrize('language', ['vi', 'th'])
async def test_vocals_ready_without_tts_with_correct_translate_language(tmp_path, language):
    from sever.core.stage_readiness import _check_overlay_chunk_readiness
    video, stem = tmp_path / 'video.mp4', tmp_path / 'stem.wav'
    video.write_bytes(b'video')
    stem.write_bytes(b'vocals')
    bb = AsyncMock()
    bb.get_job_fields.return_value = {'workflow_mode': 'original_vocals', 'watermark_state': 'done'}
    translate_field = 'translate_state' if language == 'vi' else f'translate_state:{language}'
    bb.get_chunk_fields.return_value = {'video_chunk_path': str(video), 'original_vocals_path': str(stem),
                                       translate_field: 'done', 'total_segments': '2'}
    assert (await _check_overlay_chunk_readiness(bb, 'j', 0, language)).ready
    bb.get_segment_fields.assert_not_awaited()
    stem.unlink()
    assert not (await _check_overlay_chunk_readiness(bb, 'j', 0, language)).ready


@pytest.mark.asyncio
async def test_real_media_vocals_only_subtitles_and_publish(tmp_path):
    """Distinct source/stem tones expose accidental mixing or platform switching."""
    import array
    import json
    import math
    import shutil
    import subprocess
    from types import SimpleNamespace
    from sever.core.hwaccel import HWAccelConfig
    from sever.services.publish_service import _copy_or_remux_video_for_platform

    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        pytest.skip('FFmpeg media integration requires ffmpeg and ffprobe')

    def run(args):
        return subprocess.run(args, check=True, capture_output=True)

    source, stem, output = (tmp_path / name for name in ('source.mp4', 'vocals.wav', 'out.mp4'))
    run([ffmpeg, '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=25:d=2',
         '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100:duration=2',
         '-c:v', 'libx264', '-c:a', 'aac', '-shortest', str(source)])
    run([ffmpeg, '-y', '-f', 'lavfi', '-i', 'sine=frequency=880:sample_rate=44100:duration=2',
         '-ac', '2', str(stem)])  # separator contract is 44.1 kHz stereo

    async def dimensions(_):
        return 320, 180

    commands = []
    async def execute(cmd, timeout):
        commands.append(cmd)
        run(cmd)

    service = OverlayRenderService(SimpleNamespace(
        ffmpeg_path=ffmpeg, hwaccel=HWAccelConfig.cpu(),
        get_dimensions=dimensions, _run_command=execute))
    service._build_tts_track = AsyncMock(side_effect=AssertionError('TTS must not be built'))
    config = {'_workflow_mode': 'original_vocals', '_original_vocals_path': str(stem),
              'subtitle': {'enabled': True, 'font_size': 30},
              'background_audio': {'enabled': True, 'volume': '0dB'},
              'encoder': {'fps': 25, 'preset': 'ultrafast'}}
    segments = [{'abs_start_ms': 200, 'abs_end_ms': 1800, 'translated_text': 'Original voice',
                 'tts_path': '', 'tts_duration_ms': 1600}]
    assert await service._render_single_pass(str(source), segments, str(output), config, 2000)
    service._build_tts_track.assert_not_awaited()
    filters = commands[0][commands[0].index('-filter_complex') + 1]
    assert '[1:a]anull[audio_out]' in filters and 'amix' not in filters

    def inspect(path):
        return json.loads(run([ffprobe, '-v', 'error', '-show_streams', '-show_format',
                               '-of', 'json', str(path)]).stdout)

    metadata = inspect(output)
    assert len([s for s in metadata['streams'] if s['codec_type'] == 'audio']) == 1
    assert abs(float(metadata['format']['duration']) - 2) < .06
    # The subtitle occupies a visible part of an otherwise black frame.
    frame = run([ffmpeg, '-v', 'error', '-ss', '1', '-i', str(output), '-frames:v', '1',
                 '-f', 'rawvideo', '-pix_fmt', 'gray', '-']).stdout
    assert max(frame) > 150

    def samples(path):
        raw = run([ffmpeg, '-v', 'error', '-i', str(path), '-map', '0:a:0',
                   '-f', 's16le', '-ac', '1', '-ar', '44100', '-']).stdout
        return array.array('h', raw)[4410:44100]  # avoid AAC edge padding

    audio = samples(output)
    crossings = sum(a <= 0 < b for a, b in zip(audio, audio[1:]))
    assert abs(crossings / (len(audio) / 44100) - 880) < 5
    rms = lambda values: math.sqrt(sum(v*v for v in values) / len(values))
    assert .95 < rms(audio) / rms(samples(stem)) < 1.05
    for platform in ('youtube', 'facebook', 'tiktok'):
        published = tmp_path / f'{platform}.mp4'
        _copy_or_remux_video_for_platform(output, published, platform)
        assert published.read_bytes() == output.read_bytes()
