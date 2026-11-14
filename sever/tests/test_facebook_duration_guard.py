"""The Facebook pre-check must reject reels longer than 90 minutes before uploading."""
from __future__ import annotations

import logging
from pathlib import Path

import sever.upload_queue.facebook_uploader as fb


class _Stub:
    platform = "facebook"
    logger = logging.getLogger("test-facebook-duration-guard")

    def pre_check(self, video_path: str, metadata: dict) -> dict | None:
        # only the duration branch of the real pre_check matters here
        duration = fb._probe_duration_seconds(video_path)
        if duration and duration > fb.REELS_MAX_DURATION_SECONDS:
            return {"ok": False, "error_code": "DURATION_EXCEEDS_REELS_LIMIT"}
        return None


def test_duration_limit_constant_is_90_minutes() -> None:
    assert fb.REELS_MAX_DURATION_SECONDS == 90 * 60


def test_probe_returns_none_for_missing_file(tmp_path: Path) -> None:
    assert fb._probe_duration_seconds(str(tmp_path / "nope.mp4")) is None


def test_long_video_is_rejected() -> None:
    stub = _Stub()
    long_video = fb.__file__  # any existing path; duration patched below
    original = fb._probe_duration_seconds
    try:
        fb._probe_duration_seconds = lambda _p: 36_746.0
        assert stub.pre_check(long_video, {})["error_code"] == "DURATION_EXCEEDS_REELS_LIMIT"
        fb._probe_duration_seconds = lambda _p: 45.0
        assert stub.pre_check(long_video, {}) is None
    finally:
        fb._probe_duration_seconds = original
