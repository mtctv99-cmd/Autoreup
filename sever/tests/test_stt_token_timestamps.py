"""Tests for STT adapter token timestamp preservation, split, and trim logic."""
from __future__ import annotations

import pytest

from sever.adapters_stt import STTAdapter, STTTranscriber


class TestTokenTimestampPreservation:
    """Task 3.1: Verify token_timestamps field is preserved in segment output."""

    def test_create_segment_includes_token_timestamps_field(self):
        transcriber = STTTranscriber.__new__(STTTranscriber)
        seg = transcriber._create_segment("你好世界", 1000.0, 2000.0)
        assert "token_timestamps" in seg
        assert seg["token_timestamps"] == []

    def test_create_segment_with_token_timestamps(self):
        transcriber = STTTranscriber.__new__(STTTranscriber)
        ts = [(1000.0, 1200.0), (1200.0, 1500.0), (1500.0, 1800.0), (1800.0, 2000.0)]
        seg = transcriber._create_segment("你好世界", 1000.0, 2000.0, token_timestamps=ts)
        assert seg["token_timestamps"] == ts

    def test_segments_from_token_timestamps_preserves_timestamps(self):
        transcriber = STTTranscriber.__new__(STTTranscriber)
        text = "你好，世界"
        # "你好世界" are speech chars (4), "，" is punctuation
        timestamps = [
            (1000.0, 1200.0),  # 你
            (1200.0, 1500.0),  # 好
            (1500.0, 1800.0),  # 世
            (1800.0, 2000.0),  # 界
        ]
        segments = transcriber._segments_from_token_timestamps(text, timestamps)
        assert segments is not None
        assert len(segments) == 1
        seg = segments[0]
        assert seg["token_timestamps"] == timestamps
        assert seg["text"] == "你好，世界"

    def test_segments_from_token_timestamps_splits_on_gap(self):
        transcriber = STTTranscriber.__new__(STTTranscriber)
        text = "你好世界"
        # Gap > 250ms between 好 and 世 → splits into two groups
        timestamps = [
            (1000.0, 1200.0),  # 你
            (1200.0, 1400.0),  # 好
            (1700.0, 1900.0),  # 世 (gap of 300ms from 1400 to 1700)
            (2300.0, 2500.0),  # 界
        ]
        segments = transcriber._segments_from_token_timestamps(text, timestamps)
        assert segments is not None
        assert len(segments) == 3
        assert segments[0]["token_timestamps"] == [(1000.0, 1200.0), (1200.0, 1400.0)]
        assert segments[1]["token_timestamps"] == [(1700.0, 1900.0)]
        assert segments[2]["token_timestamps"] == [(2300.0, 2500.0)]

    def test_append_sentence_segments_passes_timestamps(self):
        transcriber = STTTranscriber.__new__(STTTranscriber)
        segments = []
        sentence_info = [{
            "text": "你好",
            "timestamp": [[1000, 1200], [1200, 1500]],
        }]
        transcriber._append_sentence_segments(segments, sentence_info)
        assert len(segments) == 1
        assert segments[0]["token_timestamps"] == [(1000.0, 1200.0), (1200.0, 1500.0)]

    def test_append_sentence_segments_fallback_passes_timestamps(self):
        """When _segments_from_token_timestamps returns None (mismatch), fallback path passes timestamps."""
        transcriber = STTTranscriber.__new__(STTTranscriber)
        segments = []
        # 3 chars but only 2 timestamps → mismatch → fallback
        sentence_info = [{
            "text": "你好世",
            "timestamp": [[1000, 1200], [1200, 1500]],
            "start_ms": 1000,
            "end_ms": 1500,
        }]
        transcriber._append_sentence_segments(segments, sentence_info)
        assert len(segments) == 1
        # Fallback passes the normalized timestamps list
        assert segments[0]["token_timestamps"] == [(1000.0, 1200.0), (1200.0, 1500.0)]

    def test_create_sub_segment_includes_token_timestamps(self):
        adapter = STTAdapter()
        parent = {"text": "test", "start": 0.0, "end": 1.0}
        ts = [(100.0, 200.0), (200.0, 300.0)]
        sub = adapter._create_sub_segment(parent, 0.1, 0.3, "te", token_timestamps=ts)
        assert sub["token_timestamps"] == ts

    def test_create_sub_segment_default_empty_timestamps(self):
        adapter = STTAdapter()
        parent = {"text": "test", "start": 0.0, "end": 1.0}
        sub = adapter._create_sub_segment(parent, 0.1, 0.3, "te")
        assert sub["token_timestamps"] == []


class TestSplitByTokenTimestamps:
    """Task 3.2: Verify _split_by_token_timestamps uses token boundaries."""

    def test_split_at_token_boundary(self):
        adapter = STTAdapter()
        # 12 second segment with 6 tokens, each ~2s
        token_ts = [
            (0.0, 2000.0),
            (2000.0, 4000.0),
            (4000.0, 6000.0),
            (6000.0, 8000.0),
            (8000.0, 10000.0),
            (10000.0, 12000.0),
        ]
        seg = {
            "text": "一二三四五六",
            "src_text": "一二三四五六",
            "start": 0.0,
            "end": 12.0,
            "duration": 12.0,
            "start_ms": 0.0,
            "end_ms": 12000.0,
            "duration_ms": 12000.0,
            "t_start": 0.0,
            "t_end": 12.0,
            "token_timestamps": token_ts,
        }
        # max_duration=10s → should split after token 4 (at 10000ms boundary)
        result = adapter._split_by_token_timestamps(seg, 10.0)
        assert len(result) == 2
        # First sub-segment: tokens 0-4 (0-10000ms)
        assert result[0]["text"] == "一二三四五"
        assert result[0]["start_ms"] == 0.0
        assert result[0]["end_ms"] == 10000.0
        assert result[0]["token_timestamps"] == token_ts[:5]
        # Second sub-segment: token 5 (10000-12000ms)
        assert result[1]["text"] == "六"
        assert result[1]["start_ms"] == 10000.0
        assert result[1]["end_ms"] == 12000.0
        assert result[1]["token_timestamps"] == token_ts[5:]

    def test_split_with_punctuation(self):
        adapter = STTAdapter()
        # Text: "你好，世界！再见" - punctuation attaches to preceding speech char
        # Speech chars: 你好世界再见 (6 chars)
        token_ts = [
            (0.0, 1000.0),     # 你
            (1000.0, 2000.0),  # 好
            (2000.0, 3000.0),  # 世
            (3000.0, 4000.0),  # 界
            (4000.0, 5000.0),  # 再
            (5000.0, 6000.0),  # 见
        ]
        seg = {
            "text": "你好，世界！再见",
            "src_text": "你好，世界！再见",
            "start": 0.0,
            "end": 6.0,
            "duration": 6.0,
            "start_ms": 0.0,
            "end_ms": 6000.0,
            "duration_ms": 6000.0,
            "t_start": 0.0,
            "t_end": 6.0,
            "token_timestamps": token_ts,
        }
        # max_duration=3.5s → token 3 end (4000ms) exceeds 3500ms, split at token 3
        # First segment gets tokens 0,1,2: 你好，世
        # Second segment gets tokens 3,4,5: 界！再见
        result = adapter._split_by_token_timestamps(seg, 3.5)
        assert len(result) == 2
        # First: "你好，世" (tokens 0-2, punctuation "，" attaches to token 1)
        assert result[0]["text"] == "你好，世"
        assert result[0]["start_ms"] == 0.0
        assert result[0]["end_ms"] == 3000.0
        assert result[0]["token_timestamps"] == token_ts[:3]
        # Second: "界！再见" (tokens 3-5, punctuation "！" attaches to token 3)
        assert result[1]["text"] == "界！再见"
        assert result[1]["start_ms"] == 3000.0
        assert result[1]["end_ms"] == 6000.0

    def test_split_no_split_needed(self):
        adapter = STTAdapter()
        token_ts = [(0.0, 2000.0), (2000.0, 4000.0)]
        seg = {
            "text": "你好",
            "src_text": "你好",
            "start": 0.0,
            "end": 4.0,
            "duration": 4.0,
            "start_ms": 0.0,
            "end_ms": 4000.0,
            "duration_ms": 4000.0,
            "t_start": 0.0,
            "t_end": 4.0,
            "token_timestamps": token_ts,
        }
        # max_duration=10s → no split needed, returns single segment
        result = adapter._split_by_token_timestamps(seg, 10.0)
        assert len(result) == 1
        assert result[0]["text"] == "你好"

    def test_split_long_segments_uses_token_timestamps(self):
        adapter = STTAdapter()
        token_ts = [
            (0.0, 2000.0),
            (2000.0, 4000.0),
            (4000.0, 6000.0),
            (6000.0, 8000.0),
            (8000.0, 10000.0),
            (10000.0, 12000.0),
        ]
        seg = {
            "text": "一二三四五六",
            "src_text": "一二三四五六",
            "start": 0.0,
            "end": 12.0,
            "duration": 12.0,
            "start_ms": 0.0,
            "end_ms": 12000.0,
            "duration_ms": 12000.0,
            "t_start": 0.0,
            "t_end": 12.0,
            "token_timestamps": token_ts,
        }
        result = adapter._split_long_segments([seg], max_duration=10.0)
        assert len(result) == 2
        # Should use token boundaries, not character-proportional
        assert result[0]["token_timestamps"] == token_ts[:5]
        assert result[1]["token_timestamps"] == token_ts[5:]

    def test_split_long_segments_fallback_without_timestamps(self):
        adapter = STTAdapter()
        seg = {
            "text": "一二三四五六七八九十一二",
            "src_text": "一二三四五六七八九十一二",
            "start": 0.0,
            "end": 12.0,
            "duration": 12.0,
            "start_ms": 0.0,
            "end_ms": 12000.0,
            "duration_ms": 12000.0,
            "t_start": 0.0,
            "t_end": 12.0,
            "token_timestamps": [],
        }
        result = adapter._split_long_segments([seg], max_duration=10.0)
        # Should still split (fallback to even split)
        assert len(result) >= 2

    def test_split_empty_token_timestamps(self):
        adapter = STTAdapter()
        seg = {
            "text": "test",
            "src_text": "test",
            "start": 0.0,
            "end": 12.0,
            "duration": 12.0,
            "start_ms": 0.0,
            "end_ms": 12000.0,
            "duration_ms": 12000.0,
            "t_start": 0.0,
            "t_end": 12.0,
            "token_timestamps": [],
        }
        result = adapter._split_by_token_timestamps(seg, 10.0)
        assert result == []


class TestTrimSegmentToAudio:
    """Task 3.3: Verify _trim_segment_to_audio re-aligns text with trimmed window."""

    def test_trim_with_token_timestamps_removes_trimmed_text(self):
        adapter = STTAdapter()
        # Segment with 4 tokens: 你(1000-1500) 好(1500-2000) 世(3000-3500) 界(3500-4000)
        # Audio nonsilent only in [1000-2000] relative to segment start
        # So tokens at 3000-4000 should be trimmed
        token_ts = [
            (1000.0, 1500.0),  # 你
            (1500.0, 2000.0),  # 好
            (3000.0, 3500.0),  # 世
            (3500.0, 4000.0),  # 界
        ]
        seg = {
            "text": "你好世界",
            "src_text": "你好世界",
            "start": 1.0,
            "end": 4.0,
            "duration": 3.0,
            "start_ms": 1000.0,
            "end_ms": 4000.0,
            "duration_ms": 3000.0,
            "t_start": 1.0,
            "t_end": 4.0,
            "token_timestamps": token_ts,
        }

        # Mock audio and detect_nonsilent
        class FakeAudio:
            dBFS = -20.0
            def __len__(self):
                return 5000
            def __getitem__(self, key):
                return self

        def fake_detect_nonsilent(audio_slice, min_silence_len, silence_thresh):
            # Returns nonsilent regions relative to the slice
            # Slice is audio[1000:4000], nonsilent at [0, 1000] (absolute 1000-2000)
            return [(0, 1000)]

        result = adapter._trim_segment_to_audio(seg, FakeAudio(), -36.0, fake_detect_nonsilent)
        assert result is not None
        # Trimmed window is [1000, 2000] absolute
        assert result["start_ms"] == 1000.0
        assert result["end_ms"] == 2000.0
        # Only tokens within [1000, 2000] should remain
        assert result["text"] == "你好"
        assert result["src_text"] == "你好"
        assert result["token_timestamps"] == [(1000.0, 1500.0), (1500.0, 2000.0)]

    def test_trim_without_token_timestamps_keeps_text(self):
        adapter = STTAdapter()
        seg = {
            "text": "你好世界",
            "src_text": "你好世界",
            "start": 1.0,
            "end": 4.0,
            "duration": 3.0,
            "start_ms": 1000.0,
            "end_ms": 4000.0,
            "duration_ms": 3000.0,
            "t_start": 1.0,
            "t_end": 4.0,
            # No token_timestamps field
        }

        class FakeAudio:
            dBFS = -20.0
            def __len__(self):
                return 5000
            def __getitem__(self, key):
                return self

        def fake_detect_nonsilent(audio_slice, min_silence_len, silence_thresh):
            return [(0, 1000)]

        result = adapter._trim_segment_to_audio(seg, FakeAudio(), -36.0, fake_detect_nonsilent)
        assert result is not None
        # Text should be unchanged (no token_timestamps to guide trimming)
        assert result["text"] == "你好世界"

    def test_trim_with_punctuation_keeps_attached(self):
        adapter = STTAdapter()
        # Text: "你好，世界" - punctuation "，" attaches to "好"
        token_ts = [
            (1000.0, 1500.0),  # 你
            (1500.0, 2000.0),  # 好
            (3000.0, 3500.0),  # 世
            (3500.0, 4000.0),  # 界
        ]
        seg = {
            "text": "你好，世界",
            "src_text": "你好，世界",
            "start": 1.0,
            "end": 4.0,
            "duration": 3.0,
            "start_ms": 1000.0,
            "end_ms": 4000.0,
            "duration_ms": 3000.0,
            "t_start": 1.0,
            "t_end": 4.0,
            "token_timestamps": token_ts,
        }

        class FakeAudio:
            dBFS = -20.0
            def __len__(self):
                return 5000
            def __getitem__(self, key):
                return self

        def fake_detect_nonsilent(audio_slice, min_silence_len, silence_thresh):
            return [(0, 1000)]  # Only first 1000ms of slice (absolute 1000-2000)

        result = adapter._trim_segment_to_audio(seg, FakeAudio(), -36.0, fake_detect_nonsilent)
        assert result is not None
        # Tokens 0,1 are within [1000, 2000], punctuation "，" attaches to token 1 (好)
        assert result["text"] == "你好，"
        assert result["token_timestamps"] == [(1000.0, 1500.0), (1500.0, 2000.0)]

    def test_trim_all_tokens_outside_window(self):
        adapter = STTAdapter()
        token_ts = [
            (3000.0, 3500.0),  # 世
            (3500.0, 4000.0),  # 界
        ]
        seg = {
            "text": "世界",
            "src_text": "世界",
            "start": 1.0,
            "end": 4.0,
            "duration": 3.0,
            "start_ms": 1000.0,
            "end_ms": 4000.0,
            "duration_ms": 3000.0,
            "t_start": 1.0,
            "t_end": 4.0,
            "token_timestamps": token_ts,
        }

        class FakeAudio:
            dBFS = -20.0
            def __len__(self):
                return 5000
            def __getitem__(self, key):
                return self

        def fake_detect_nonsilent(audio_slice, min_silence_len, silence_thresh):
            # Nonsilent at [0, 500] relative to slice → absolute [1000, 1500]
            return [(0, 500)]

        result = adapter._trim_segment_to_audio(seg, FakeAudio(), -36.0, fake_detect_nonsilent)
        assert result is not None
        # No tokens overlap with [1000, 1500] → token_timestamps empty, text empty
        assert result["token_timestamps"] == []
        assert result["text"] == ""
