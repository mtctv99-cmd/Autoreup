import asyncio
import pytest
from pydub import AudioSegment
from pydub.generators import Sine
from sever.adapters_stt import STTAdapter, STTQualityError


def test_silence_retries_then_blocks(monkeypatch, tmp_path):
    path = tmp_path / 'zero.wav'
    AudioSegment.silent(duration=1000).export(path, format='wav')
    class Fake:
        calls = 0
        def transcribe_chunk(self, path):
            self.calls += 1
            return [{'start': 0, 'end': 1, 'text': 'hello'}]
    fake = Fake()
    monkeypatch.setattr('sever.adapters_stt.get_stt_transcriber', lambda: fake)
    with pytest.raises(STTQualityError) as error:
        asyncio.run(STTAdapter().transcribe_chunk(str(path)))
    assert fake.calls == 2
    assert error.value.quality_state == 'needs_review'
    assert error.value.segment_indices == [0]


def test_quiet_short_repeat_preserved(tmp_path):
    path = tmp_path / 'quiet.wav'
    Sine(440).to_audio_segment(duration=500).apply_gain(-65).export(path, format='wav')
    seg = {'start': 0, 'end': .5, 'duration': .5, 'text': 'ha ha'}
    assert STTAdapter._digital_silence_conflicts([seg], str(path)) == []
    assert STTAdapter()._clean_segments_with_audio([seg], str(path))[0]['text'] == 'ha ha'


def test_island_tokens_disjoint_global():
    adapter = STTAdapter()
    seg = {'start': 1, 'end': 7, 'duration': 6, 'text': 'AB', 'token_timestamps': [(1100, 1300), (6100, 6300)]}
    audio = AudioSegment.silent(duration=8000)
    result = adapter._split_short_text_by_audio_islands(seg, audio, -50, lambda *a, **kw: [[100, 400], [2000, 2200], [5000, 5400]])
    assert [s['text'] for s in result] == ['A', 'B']
    assert [t for s in result for t in s['token_timestamps']] == seg['token_timestamps']
    assert [(s['start'], s['end']) for s in result] == [(1.1, 1.4), (6, 6.4)]
