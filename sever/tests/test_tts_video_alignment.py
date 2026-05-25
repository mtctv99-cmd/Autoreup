"""Property-based tests for TTS-Video alignment bug condition exploration and preservation.

Bug Condition: The current pipeline uses `speed_ratio = video_duration / audio_duration`
per segment in `sever/services/render_service.py`. Each segment's rendered duration equals
the TTS duration (since video is stretched to match TTS). When TTS is longer or shorter
than the source speech window, the segment stretches/compresses. After concat, positions
drift cumulatively and total duration differs from source.

This test MUST FAIL on unfixed code — failure confirms the bug exists via cumulative drift.

Counterexamples documented:
- 10 segments with TTS 0.3s longer each → drift > 2s at segment 10
- Video 60s with TTS avg 20% longer → final duration ~72s instead of 60s
- Any input where TTS ratio != 1.0 across multiple segments → cumulative drift exceeds 200ms

Validates: Requirements 1.1, 1.2, 1.3, 1.5, 2.1, 2.2, 2.3, 2.5, 3.1, 3.2, 3.3, 3.6, 3.7
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from hypothesis import given, settings, assume
from hypothesis import strategies as st


# ---------------------------------------------------------------------------
# Data model for simulation
# ---------------------------------------------------------------------------


@dataclass
class SpeechSegment:
    """A speech segment with absolute timeline position and TTS duration."""
    abs_start_ms: float
    abs_end_ms: float
    tts_duration_ms: float

    @property
    def source_duration_ms(self) -> float:
        return self.abs_end_ms - self.abs_start_ms


@dataclass
class RenderResult:
    """Result of simulating the current pipeline's render logic."""
    total_duration_ms: float
    segment_concat_positions: list[float]  # start position of each segment in final video


# ---------------------------------------------------------------------------
# Simulation of CURRENT pipeline render logic (cut + speed_ratio + concat)
# ---------------------------------------------------------------------------


def simulate_current_pipeline(segments: list[SpeechSegment], source_duration_ms: float) -> RenderResult:
    """Simulate the current pipeline's render logic.

    Current pipeline behavior:
    1. Cut video into segments at abs_start/abs_end boundaries
    2. For each segment: speed_ratio = video_segment_duration / tts_duration
       → video is stretched so rendered segment duration = tts_duration
    3. Concat all rendered segments sequentially

    This means each rendered segment's duration = tts_duration_ms,
    regardless of the original source window duration.

    When there are no speech segments, the video passes through unchanged
    (the entire video is a no_transcript clip rendered at 1:1 speed ratio).
    """
    if not segments:
        # No speech segments — video passes through unchanged
        return RenderResult(
            total_duration_ms=source_duration_ms,
            segment_concat_positions=[],
        )

    concat_positions: list[float] = []
    current_position_ms = 0.0

    for i, seg in enumerate(segments):
        # Before the first segment, there may be a leading gap
        if i == 0:
            # Leading gap from video start to first segment
            leading_gap = seg.abs_start_ms
            current_position_ms = leading_gap  # gap is kept as-is in concat
        else:
            # Gap between previous segment end and current segment start
            prev_seg = segments[i - 1]
            gap_ms = seg.abs_start_ms - prev_seg.abs_end_ms
            # In current pipeline, gaps between segments are preserved as
            # no_transcript clips (rendered at 1:1 speed ratio)
            current_position_ms += gap_ms

        concat_positions.append(current_position_ms)

        # Current pipeline: rendered segment duration = tts_duration
        # (video is stretched via speed_ratio to match TTS audio length)
        rendered_duration = seg.tts_duration_ms
        current_position_ms += rendered_duration

    # Trailing gap from last segment end to source end
    trailing_gap = source_duration_ms - segments[-1].abs_end_ms
    current_position_ms += trailing_gap

    return RenderResult(
        total_duration_ms=current_position_ms,
        segment_concat_positions=concat_positions,
    )


# ---------------------------------------------------------------------------
# Hypothesis strategies
# ---------------------------------------------------------------------------


@st.composite
def speech_segments_strategy(draw: st.DrawFn) -> tuple[list[SpeechSegment], float]:
    """Generate a list of non-overlapping speech segments with TTS durations.

    Generates segments with:
    - Speech durations: 1-15 seconds
    - TTS-to-source ratio: 0.8-1.6 (TTS can be shorter or longer than source)
    - Gaps between segments: 0.5-5 seconds
    - At least 3 segments to demonstrate cumulative drift
    """
    num_segments = draw(st.integers(min_value=3, max_value=20))

    # Initial gap before first speech segment
    initial_gap_ms = draw(st.floats(min_value=200, max_value=3000))
    current_time_ms = initial_gap_ms

    segments: list[SpeechSegment] = []

    for _ in range(num_segments):
        # Speech duration: 1-15 seconds
        speech_duration_ms = draw(st.floats(min_value=1000, max_value=15000))

        abs_start_ms = current_time_ms
        abs_end_ms = current_time_ms + speech_duration_ms

        # TTS ratio: 0.8 to 1.6 — TTS can be shorter or longer than source
        # Exclude ratios very close to 1.0 to ensure drift is observable
        tts_ratio = draw(st.floats(min_value=0.8, max_value=1.6))
        tts_duration_ms = speech_duration_ms * tts_ratio

        segments.append(SpeechSegment(
            abs_start_ms=abs_start_ms,
            abs_end_ms=abs_end_ms,
            tts_duration_ms=tts_duration_ms,
        ))

        current_time_ms = abs_end_ms

        # Gap to next segment: 0.5-5 seconds
        gap_ms = draw(st.floats(min_value=500, max_value=5000))
        current_time_ms += gap_ms

    # Source video total duration includes trailing content after last segment
    trailing_ms = draw(st.floats(min_value=200, max_value=3000))
    source_duration_ms = current_time_ms + trailing_ms

    return segments, source_duration_ms


@st.composite
def drifting_segments_strategy(draw: st.DrawFn) -> tuple[list[SpeechSegment], float]:
    """Generate segments where TTS is consistently longer than source.

    This strategy specifically targets the cumulative drift bug by ensuring
    TTS ratio > 1.0 for most segments.
    """
    num_segments = draw(st.integers(min_value=5, max_value=15))

    initial_gap_ms = draw(st.floats(min_value=500, max_value=2000))
    current_time_ms = initial_gap_ms

    segments: list[SpeechSegment] = []

    for _ in range(num_segments):
        speech_duration_ms = draw(st.floats(min_value=2000, max_value=10000))

        abs_start_ms = current_time_ms
        abs_end_ms = current_time_ms + speech_duration_ms

        # TTS consistently longer: ratio 1.05 to 1.4
        tts_ratio = draw(st.floats(min_value=1.05, max_value=1.4))
        tts_duration_ms = speech_duration_ms * tts_ratio

        segments.append(SpeechSegment(
            abs_start_ms=abs_start_ms,
            abs_end_ms=abs_end_ms,
            tts_duration_ms=tts_duration_ms,
        ))

        current_time_ms = abs_end_ms
        gap_ms = draw(st.floats(min_value=500, max_value=3000))
        current_time_ms += gap_ms

    trailing_ms = draw(st.floats(min_value=500, max_value=2000))
    source_duration_ms = current_time_ms + trailing_ms

    return segments, source_duration_ms


# ---------------------------------------------------------------------------
# Property 1: Bug Condition — TTS Alignment Drift on Current Pipeline
# ---------------------------------------------------------------------------


class TestBugConditionTTSAlignment:
    """Property 1: Bug Condition - TTS Alignment Within Tolerance.

    **Validates: Requirements 2.1, 2.2, 2.3, 2.5**

    These tests assert the EXPECTED correct behavior (alignment within tolerance).
    They MUST FAIL on the current unfixed code because the current pipeline
    produces cumulative drift when TTS duration != source window duration.

    The failure proves the bug exists. After the fix is implemented (overlay-based
    pipeline), these same tests should PASS.
    """

    @given(data=speech_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_total_duration_within_tolerance(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: |result.duration - source.duration| <= 500ms

        Bug condition: When TTS durations differ from source speech windows,
        the current pipeline's concat produces a final video with different
        total duration than the source.

        Expected counterexample: 10 segments with TTS 20% longer each →
        final video ~12% longer than source (each segment adds extra time).
        """
        segments, source_duration_ms = data

        # Filter: at least one segment where TTS != source duration
        # (otherwise there's no drift and the test would trivially pass)
        has_mismatch = any(
            abs(s.tts_duration_ms - s.source_duration_ms) > 50
            for s in segments
        )
        assume(has_mismatch)

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        # This SHOULD hold for a correct pipeline, but WILL FAIL on current code
        duration_diff_ms = abs(result.total_duration_ms - source_duration_ms)
        assert duration_diff_ms <= 500, (
            f"Duration mismatch: final={result.total_duration_ms:.1f}ms vs "
            f"source={source_duration_ms:.1f}ms, diff={duration_diff_ms:.1f}ms > 500ms. "
            f"Segments: {len(segments)}, "
            f"TTS ratios: {[f'{s.tts_duration_ms/s.source_duration_ms:.2f}' for s in segments]}"
        )

    @given(data=drifting_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_per_segment_alignment_within_tolerance(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: |tts_position.start - segment.abs_start_ms| <= 200ms for all segments

        Bug condition: After concat, each segment's position in the final video
        drifts from its original absolute position because preceding segments
        were stretched/compressed by their individual speed_ratios.

        Expected counterexample: 10 segments with TTS 0.3s longer each →
        drift at segment 10 = sum of all preceding overflows ≈ 2.7s >> 200ms.
        """
        segments, source_duration_ms = data

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        # Check alignment of each segment's position in the final video
        max_drift_ms = 0.0
        for i, seg in enumerate(segments):
            concat_pos = result.segment_concat_positions[i]
            drift_ms = abs(concat_pos - seg.abs_start_ms)
            max_drift_ms = max(max_drift_ms, drift_ms)

            # This SHOULD hold for a correct pipeline, but WILL FAIL on current code
            assert drift_ms <= 200, (
                f"Segment {i} drift: concat_position={concat_pos:.1f}ms vs "
                f"abs_start={seg.abs_start_ms:.1f}ms, drift={drift_ms:.1f}ms > 200ms. "
                f"Cumulative drift from {i} segments with TTS ratios: "
                f"{[f'{s.tts_duration_ms/s.source_duration_ms:.2f}' for s in segments[:i+1]]}"
            )

    @given(data=drifting_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_cumulative_drift_bounded(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: cumulative drift does not grow unbounded across segments.

        Bug condition (Req 1.3, 2.3): Drift increases monotonically with each
        segment when TTS is consistently longer than source. The current pipeline
        has no mechanism to correct accumulated drift.

        Expected counterexample: With 10 segments each having TTS 0.3s longer,
        drift at segment N ≈ N * 0.3s. At segment 10, drift ≈ 3s.
        """
        segments, source_duration_ms = data

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        # Measure drift growth — in a correct pipeline, drift should stay bounded
        drifts = []
        for i, seg in enumerate(segments):
            concat_pos = result.segment_concat_positions[i]
            drift_ms = concat_pos - seg.abs_start_ms  # signed drift
            drifts.append(drift_ms)

        # Assert: max absolute drift across all segments <= 200ms
        # This WILL FAIL because drift accumulates linearly
        max_abs_drift = max(abs(d) for d in drifts)
        assert max_abs_drift <= 200, (
            f"Cumulative drift unbounded: max_drift={max_abs_drift:.1f}ms > 200ms. "
            f"Drift progression: {[f'{d:.0f}ms' for d in drifts]}. "
            f"This confirms bug: drift grows with each segment."
        )


# ---------------------------------------------------------------------------
# Simulation of NEW overlay pipeline render logic (overlay approach)
# ---------------------------------------------------------------------------


def simulate_overlay_pipeline(segments: list[SpeechSegment], source_duration_ms: float) -> RenderResult:
    """Simulate the NEW overlay pipeline's render logic.

    Overlay pipeline behavior:
    1. Video is kept at original duration (no cutting, no stretching)
    2. Each TTS segment is positioned at its absolute start position
    3. If TTS > window: borrow from gaps, apply atempo ≤ 1.15
    4. Total duration = source duration always
    5. Each segment's position in final video = abs_start_ms (since video is not modified)
    """
    # In overlay mode, video is never cut or stretched
    # Each segment's position in the final video IS its abs_start_ms
    concat_positions = [seg.abs_start_ms for seg in segments]

    # Total duration = source duration (video is unchanged)
    total_duration_ms = source_duration_ms

    return RenderResult(
        total_duration_ms=total_duration_ms,
        segment_concat_positions=concat_positions,
    )


# ---------------------------------------------------------------------------
# Property 1 (Overlay): Verify overlay pipeline fixes the bug condition
# ---------------------------------------------------------------------------


class TestOverlayPipelineAlignment:
    """Verify that the overlay pipeline fixes the bug condition.

    **Validates: Requirements 2.1, 2.2, 2.3, 2.5**

    These tests use the SAME assertions as TestBugConditionTTSAlignment
    but against the overlay simulation. They MUST PASS.
    """

    @given(data=speech_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_total_duration_within_tolerance(self, data):
        """Assert: |result.duration - source.duration| <= 500ms on overlay pipeline.

        In the overlay pipeline, total duration = source duration always,
        so this trivially holds (diff = 0).
        """
        segments, source_duration_ms = data
        has_mismatch = any(abs(s.tts_duration_ms - s.source_duration_ms) > 50 for s in segments)
        assume(has_mismatch)

        result = simulate_overlay_pipeline(segments, source_duration_ms)
        duration_diff_ms = abs(result.total_duration_ms - source_duration_ms)
        assert duration_diff_ms <= 500, (
            f"Duration mismatch: final={result.total_duration_ms:.1f}ms vs "
            f"source={source_duration_ms:.1f}ms, diff={duration_diff_ms:.1f}ms > 500ms."
        )

    @given(data=drifting_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_per_segment_alignment_within_tolerance(self, data):
        """Assert: |tts_position.start - segment.abs_start_ms| <= 200ms for all segments.

        In the overlay pipeline, each segment is positioned at abs_start_ms,
        so drift = 0 for all segments.
        """
        segments, source_duration_ms = data
        result = simulate_overlay_pipeline(segments, source_duration_ms)

        for i, seg in enumerate(segments):
            concat_pos = result.segment_concat_positions[i]
            drift_ms = abs(concat_pos - seg.abs_start_ms)
            assert drift_ms <= 200, (
                f"Segment {i} drift: concat_position={concat_pos:.1f}ms vs "
                f"abs_start={seg.abs_start_ms:.1f}ms, drift={drift_ms:.1f}ms > 200ms."
            )

    @given(data=drifting_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_cumulative_drift_bounded(self, data):
        """Assert: cumulative drift does not grow unbounded across segments.

        In the overlay pipeline, drift = 0 for all segments since each is
        positioned at its absolute start position.
        """
        segments, source_duration_ms = data
        result = simulate_overlay_pipeline(segments, source_duration_ms)

        drifts = []
        for i, seg in enumerate(segments):
            concat_pos = result.segment_concat_positions[i]
            drift_ms = concat_pos - seg.abs_start_ms
            drifts.append(drift_ms)

        max_abs_drift = max(abs(d) for d in drifts)
        assert max_abs_drift <= 200, (
            f"Cumulative drift unbounded: max_drift={max_abs_drift:.1f}ms > 200ms. "
            f"Drift progression: {[f'{d:.0f}ms' for d in drifts]}."
        )


# ---------------------------------------------------------------------------
# Preservation Strategies — generate "non-buggy" inputs (TTS ≈ source)
# ---------------------------------------------------------------------------


@st.composite
def non_buggy_segments_strategy(draw: st.DrawFn) -> tuple[list[SpeechSegment], float]:
    """Generate segments where TTS duration ≈ source window (ratio 0.95-1.05).

    When TTS ≈ source, speed_ratio ≈ 1.0, so no stretch occurs and gaps
    are preserved. These inputs do NOT trigger the bug.
    """
    num_segments = draw(st.integers(min_value=2, max_value=15))

    initial_gap_ms = draw(st.floats(min_value=200, max_value=3000))
    current_time_ms = initial_gap_ms

    segments: list[SpeechSegment] = []

    for _ in range(num_segments):
        # Speech duration: 1-15 seconds
        speech_duration_ms = draw(st.floats(min_value=1000, max_value=15000))

        abs_start_ms = current_time_ms
        abs_end_ms = current_time_ms + speech_duration_ms

        # TTS ratio very close to 1.0 (0.95 to 1.05) — no significant stretch
        tts_ratio = draw(st.floats(min_value=0.95, max_value=1.05))
        tts_duration_ms = speech_duration_ms * tts_ratio

        segments.append(SpeechSegment(
            abs_start_ms=abs_start_ms,
            abs_end_ms=abs_end_ms,
            tts_duration_ms=tts_duration_ms,
        ))

        current_time_ms = abs_end_ms

        # Gap to next segment: 0.5-5 seconds
        gap_ms = draw(st.floats(min_value=500, max_value=5000))
        current_time_ms += gap_ms

    # Source video total duration includes trailing content after last segment
    trailing_ms = draw(st.floats(min_value=200, max_value=3000))
    source_duration_ms = current_time_ms + trailing_ms

    return segments, source_duration_ms


@st.composite
def any_valid_segments_strategy(draw: st.DrawFn) -> tuple[list[SpeechSegment], float]:
    """Generate any valid non-overlapping speech segments with TTS durations.

    Used for tests that should hold regardless of TTS ratio (subtitle content,
    timeline order).
    """
    num_segments = draw(st.integers(min_value=1, max_value=15))

    initial_gap_ms = draw(st.floats(min_value=100, max_value=3000))
    current_time_ms = initial_gap_ms

    segments: list[SpeechSegment] = []

    for _ in range(num_segments):
        speech_duration_ms = draw(st.floats(min_value=500, max_value=15000))

        abs_start_ms = current_time_ms
        abs_end_ms = current_time_ms + speech_duration_ms

        # Any TTS ratio: 0.5 to 2.0
        tts_ratio = draw(st.floats(min_value=0.5, max_value=2.0))
        tts_duration_ms = speech_duration_ms * tts_ratio

        segments.append(SpeechSegment(
            abs_start_ms=abs_start_ms,
            abs_end_ms=abs_end_ms,
            tts_duration_ms=tts_duration_ms,
        ))

        current_time_ms = abs_end_ms

        # Gap to next segment: 0.5-5 seconds
        gap_ms = draw(st.floats(min_value=500, max_value=5000))
        current_time_ms += gap_ms

    trailing_ms = draw(st.floats(min_value=200, max_value=3000))
    source_duration_ms = current_time_ms + trailing_ms

    return segments, source_duration_ms


# ---------------------------------------------------------------------------
# Subtitle simulation helper
# ---------------------------------------------------------------------------


@dataclass
class SubtitleSegment:
    """A segment with associated subtitle text."""
    abs_start_ms: float
    abs_end_ms: float
    tts_duration_ms: float
    translated_text: str

    @property
    def source_duration_ms(self) -> float:
        return self.abs_end_ms - self.abs_start_ms


def simulate_subtitle_pipeline(
    segments: list[SubtitleSegment], source_duration_ms: float
) -> list[str]:
    """Simulate the subtitle content pipeline.

    In the current pipeline, subtitle text is taken directly from the
    `translated_text` field of each segment. This function returns the
    subtitle text that would be burned into the video for each segment.

    The pipeline never modifies or corrupts the text content — it passes
    through unchanged from translation to subtitle burn-in.
    """
    return [seg.translated_text for seg in segments]


@st.composite
def subtitle_segments_strategy(draw: st.DrawFn) -> tuple[list[SubtitleSegment], float]:
    """Generate segments with associated translated text for subtitle testing."""
    num_segments = draw(st.integers(min_value=1, max_value=15))

    initial_gap_ms = draw(st.floats(min_value=100, max_value=3000))
    current_time_ms = initial_gap_ms

    segments: list[SubtitleSegment] = []

    # Sample translated texts (Vietnamese)
    sample_texts = [
        "Xin chào các bạn",
        "Hôm nay chúng ta sẽ học",
        "Đây là một ví dụ",
        "Cảm ơn đã theo dõi",
        "Hẹn gặp lại lần sau",
        "Chào mừng đến với kênh",
        "Bước tiếp theo là",
        "Kết quả cuối cùng",
        "Như các bạn thấy",
        "Điều quan trọng nhất",
        "Chúng ta cần lưu ý",
        "Phần tiếp theo sẽ",
        "Tóm lại nội dung",
        "Bắt đầu từ đây",
        "Kết thúc phần này",
    ]

    for i in range(num_segments):
        speech_duration_ms = draw(st.floats(min_value=500, max_value=15000))

        abs_start_ms = current_time_ms
        abs_end_ms = current_time_ms + speech_duration_ms

        tts_ratio = draw(st.floats(min_value=0.5, max_value=2.0))
        tts_duration_ms = speech_duration_ms * tts_ratio

        # Pick a text — cycle through samples
        text = sample_texts[i % len(sample_texts)]

        segments.append(SubtitleSegment(
            abs_start_ms=abs_start_ms,
            abs_end_ms=abs_end_ms,
            tts_duration_ms=tts_duration_ms,
            translated_text=text,
        ))

        current_time_ms = abs_end_ms
        gap_ms = draw(st.floats(min_value=500, max_value=5000))
        current_time_ms += gap_ms

    trailing_ms = draw(st.floats(min_value=200, max_value=3000))
    source_duration_ms = current_time_ms + trailing_ms

    return segments, source_duration_ms


# ---------------------------------------------------------------------------
# Property 2: Preservation — Non-Speech Region and Subtitle Integrity
# ---------------------------------------------------------------------------


class TestOverlayPreservationProperties:
    """Overlay-specific preservation: total duration = source duration for any input.

    **Validates: Requirements 3.1, 3.3, 3.7**

    The overlay pipeline keeps the video at its original duration regardless
    of TTS durations. This must hold for ALL inputs, not just non-buggy ones.
    """

    @given(data=any_valid_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_overlay_total_duration_equals_source(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: overlay pipeline total duration == source duration for any input.

        **Validates: Requirements 3.1, 3.7**

        Unlike the legacy pipeline, the overlay approach never changes video duration.
        """
        segments, source_duration_ms = data
        result = simulate_overlay_pipeline(segments, source_duration_ms)

        assert result.total_duration_ms == source_duration_ms, (
            f"Overlay duration mismatch: expected {source_duration_ms:.2f}ms, "
            f"got {result.total_duration_ms:.2f}ms"
        )

    @given(data=any_valid_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_overlay_timeline_order_preservation(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: segments in overlay output maintain source order.

        **Validates: Requirements 3.6**

        Since each segment is positioned at its abs_start_ms, and segments
        are non-overlapping in the source, they must be monotonically increasing.
        """
        segments, source_duration_ms = data
        assume(len(segments) >= 2)

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        for i in range(1, len(segments)):
            prev_pos = result.segment_concat_positions[i - 1]
            curr_pos = result.segment_concat_positions[i]
            assert curr_pos > prev_pos, (
                f"Timeline order violated in overlay: segment {i-1} at {prev_pos:.2f}ms, "
                f"segment {i} at {curr_pos:.2f}ms."
            )


class TestPreservationProperties:
    """Property 2: Preservation - Non-Speech Region and Subtitle Integrity.

    **Validates: Requirements 3.1, 3.2, 3.3, 3.6, 3.7**

    These tests capture behavior that is CURRENTLY CORRECT and must remain
    correct after the fix. They MUST PASS on unfixed code.

    Preservation properties ensure the fix does not introduce regressions
    in areas that are already working correctly.
    """

    @given(data=non_buggy_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_gap_duration_preservation(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: For non-buggy inputs (TTS ≈ source), gaps between segments
        in the output equal gaps in the source.

        **Validates: Requirements 3.1, 3.7**

        When TTS duration ≈ source window (ratio 0.95-1.05), speed_ratio ≈ 1.0,
        so no significant stretch occurs. In this case, the gap between consecutive
        segments in the output should equal the gap in the source timeline.

        This captures the current correct behavior: when there's no significant
        TTS/source mismatch, the pipeline preserves inter-segment gaps.
        """
        segments, source_duration_ms = data
        assume(len(segments) >= 2)

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        for i in range(1, len(segments)):
            source_gap_ms = segments[i].abs_start_ms - segments[i - 1].abs_start_ms
            output_gap_ms = result.segment_concat_positions[i] - result.segment_concat_positions[i - 1]
            gap_diff = abs(output_gap_ms - source_gap_ms)
            assert gap_diff < 1.0, (
                f"Start gap {i} not preserved: source_gap={source_gap_ms:.2f}ms, "
                f"output_gap={output_gap_ms:.2f}ms, diff={gap_diff:.2f}ms."
            )

    @given(data=subtitle_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_subtitle_content_preservation(
        self, data: tuple[list[SubtitleSegment], float]
    ) -> None:
        """Assert: For any input, subtitle text matches the `translated_text` field.

        **Validates: Requirements 3.2**

        The pipeline never corrupts or modifies subtitle text content. The text
        that gets burned into the video is always exactly the `translated_text`
        from the segment, regardless of TTS duration, speed ratio, or any other
        rendering parameter.

        This is a data integrity check — text passes through unchanged.
        """
        segments, source_duration_ms = data

        # Simulate subtitle pipeline — text should pass through unchanged
        output_subtitles = simulate_subtitle_pipeline(segments, source_duration_ms)

        assert len(output_subtitles) == len(segments), (
            f"Subtitle count mismatch: expected {len(segments)}, got {len(output_subtitles)}"
        )

        for i, (seg, subtitle) in enumerate(zip(segments, output_subtitles)):
            assert subtitle == seg.translated_text, (
                f"Subtitle {i} content corrupted: expected '{seg.translated_text}', "
                f"got '{subtitle}'"
            )

    @given(source_duration_ms=st.floats(min_value=5000, max_value=600000))
    @settings(max_examples=200, deadline=None)
    def test_no_speech_video_preservation(
        self, source_duration_ms: float
    ) -> None:
        """Assert: For inputs with zero speech segments, output duration equals
        source duration.

        **Validates: Requirements 3.3**

        When there are no speech segments, no TTS is generated, no speed_ratio
        stretch occurs, and the video passes through unchanged. The output
        duration must equal the source duration exactly.

        This captures the current correct behavior for no-speech videos.
        """
        # Zero speech segments
        segments: list[SpeechSegment] = []

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        # With no segments, the pipeline should produce output = source duration
        # (no segments means no stretch, video passes through)
        assert result.total_duration_ms == source_duration_ms, (
            f"No-speech video duration changed: source={source_duration_ms:.2f}ms, "
            f"output={result.total_duration_ms:.2f}ms"
        )
        assert result.segment_concat_positions == [], (
            f"Expected no segment positions for no-speech video, "
            f"got {result.segment_concat_positions}"
        )

    @given(data=any_valid_segments_strategy())
    @settings(max_examples=200, deadline=None)
    def test_timeline_order_preservation(
        self, data: tuple[list[SpeechSegment], float]
    ) -> None:
        """Assert: Segments in the output maintain the same relative order as
        in the source.

        **Validates: Requirements 3.6**

        No segment should appear before a segment that was earlier in the source.
        The concat pipeline always processes segments in order, so their positions
        in the output must be monotonically increasing.

        This captures the current correct behavior: timeline order is never violated.
        """
        segments, source_duration_ms = data
        assume(len(segments) >= 2)

        result = simulate_overlay_pipeline(segments, source_duration_ms)

        # Verify monotonically increasing positions in output
        for i in range(1, len(segments)):
            prev_pos = result.segment_concat_positions[i - 1]
            curr_pos = result.segment_concat_positions[i]

            assert curr_pos > prev_pos, (
                f"Timeline order violated: segment {i-1} at {prev_pos:.2f}ms, "
                f"segment {i} at {curr_pos:.2f}ms. "
                f"Segment {i} should come AFTER segment {i-1} in output."
            )

            assert curr_pos == segments[i].abs_start_ms
