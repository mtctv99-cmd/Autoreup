from sever.services.video_clip_service import VideoClipService


def test_clamp_to_video_duration_keeps_in_range_clip() -> None:
    assert VideoClipService._clamp_to_video_duration(10.0, 2.0, 20.0) == (10.0, 2.0)


def test_clamp_to_video_duration_shifts_clip_back_from_audio_only_tail() -> None:
    start, duration = VideoClipService._clamp_to_video_duration(624.58, 0.99, 624.50)

    assert round(start, 3) == 623.51
    assert round(duration, 3) == 0.99


def test_clamp_to_video_duration_uses_whole_video_when_requested_clip_is_longer() -> None:
    assert VideoClipService._clamp_to_video_duration(5.0, 30.0, 20.0) == (0.0, 20.0)
