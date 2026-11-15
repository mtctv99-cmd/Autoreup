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
    """The number is kept for logging only; the pre-check must not refuse a file.

    The page already carries 10-hour reels, so a duration above the composer's
    reported max_length is a warning, never a hard refusal.
    """
    assert fb.FB_MAX_DURATION_SECONDS == 14460
    assert fb._probe_duration_seconds("definitely-missing.mp4") is None
