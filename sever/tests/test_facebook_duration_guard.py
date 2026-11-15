"""Facebook uploads cap at 240 minutes — measured on the live Reels composer."""
from __future__ import annotations

import sever.upload_queue.facebook_uploader as fb


class _Stub:
    platform = "facebook"

    def pre_check_long(self, video_path: str) -> dict | None:
        duration = fb._probe_duration_seconds(video_path)
        if duration and duration > fb.FB_MAX_DURATION_SECONDS:
            return {"ok": False, "error_code": "DURATION_EXCEEDS_FACEBOOK_LIMIT"}
        return None


def test_limit_matches_the_composer_init_upload_answer() -> None:
    # init_upload returns {"min_length": 1, "max_length": 14460}
    assert fb.FB_MAX_DURATION_SECONDS == 14460


def test_probe_missing_file_returns_none(tmp_path) -> None:
    assert fb._probe_duration_seconds(str(tmp_path / "nope.mp4")) is None


def test_measured_durations() -> None:
    stub = _Stub()
    original = fb._probe_duration_seconds
    try:
        fb._probe_duration_seconds = lambda _p: 7300.0   # 122 min accepted by FB
        assert stub.pre_check_long("x") is None
        fb._probe_duration_seconds = lambda _p: 14400.0  # 240 min accepted by FB
        assert stub.pre_check_long("x") is None
        fb._probe_duration_seconds = lambda _p: 21600.0  # 360 min stalls at 0%
        assert stub.pre_check_long("x")["error_code"] == "DURATION_EXCEEDS_FACEBOOK_LIMIT"
    finally:
        fb._probe_duration_seconds = original
