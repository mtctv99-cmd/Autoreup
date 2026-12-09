from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sever.upload_queue import tiktok_uploader
from sever.upload_queue.tiktok_uploader import (
    TikTokManifestUploader,
    _calendar_matches_month_year,
    _normalize_date,
    _schedule_values_match,
)


def test_normalize_date_and_schedule_values_match() -> None:
    assert _normalize_date("2026-12-09") == "2026-12-09"
    assert _normalize_date("2026/12/9") == "2026-12-09"
    assert _normalize_date("09/12/2026", "2026-12-09") == "2026-12-09"
    assert _normalize_date("12/09/2026", "2026-12-09") == "2026-12-09"
    assert _normalize_date("Dec 9, 2026") == "2026-12-09"
    assert _normalize_date("December 09, 2026") == "2026-12-09"
    assert _normalize_date("9 Dec 2026") == "2026-12-09"
    assert _schedule_values_match("Dec 9, 2026", "20:00", "2026-12-09", "20:00")
    assert _schedule_values_match("09/12/2026", "9:05", "2026-12-09", "09:05")
    assert _schedule_values_match("2026-12-09", "10:00", "2026-12-09", "10:00")
    assert not _schedule_values_match("", "", "2026-12-09", "10:00")


def test_calendar_matches_month_year_avoids_thang_1_substring_bug() -> None:
    # Bug cũ: "tháng 1" in "tháng 12 2026" trả về True sai
    assert not _calendar_matches_month_year("Tháng 12 2026", 1, 2026)
    assert not _calendar_matches_month_year("Tháng 11 2026", 1, 2026)
    assert not _calendar_matches_month_year("Tháng 10 2026", 1, 2026)
    assert _calendar_matches_month_year("Tháng 1 2026", 1, 2026)
    assert _calendar_matches_month_year("Tháng 12 2026", 12, 2026)
    assert _calendar_matches_month_year("December 2026", 12, 2026)
    assert _calendar_matches_month_year("Dec 2026", 12, 2026)
    assert _calendar_matches_month_year("2026-12", 12, 2026)
    assert not _calendar_matches_month_year("December 2025", 12, 2026)


def test_set_schedule_once_succeeds_with_dom_property_values(monkeypatch) -> None:
    monkeypatch.setattr(tiktok_uploader.time, "sleep", lambda *_: None)

    target_dt = (datetime.now(timezone.utc) + timedelta(hours=4)).replace(minute=10, second=0, microsecond=0)
    target_date = target_dt.strftime("%Y-%m-%d")
    target_time = target_dt.strftime("%H:%M")

    state = {"date": "2026-01-01", "time": "08:00"}

    class FakePage:
        def run_js(self, script: str, *args):
            if "scheduled-picker" in script and "snapshot" in script:
                return {"found": True, "date": state["date"], "time": state["time"], "snapshot": "input[TUX]=ok"}
            if "const kind = arguments[0];" in script:
                return True
            if "const targetDay = String(arguments[0]);" in script:
                state["date"] = target_date
                return True
            if "const strHour = arguments[0];" in script:
                state["time"] = f"{args[0]}:{args[1]}"
                return True
            if "const hdr = cal.querySelector" in script:
                return f"Tháng {target_dt.month} {target_dt.year}"
            return True

        def ele(self, *args, **kwargs):
            return None

    uploader = TikTokManifestUploader(profile_path="/tmp/fake-profile")
    uploader.page = FakePage()  # type: ignore[assignment]
    monkeypatch.setattr(uploader, "_target", lambda: uploader.page)

    assert uploader._set_schedule_once(target_dt.isoformat()) is True


def test_set_schedule_once_logs_picker_snapshot_on_failure(monkeypatch, caplog) -> None:
    monkeypatch.setattr(tiktok_uploader.time, "sleep", lambda *_: None)
    target_dt = (datetime.now(timezone.utc) + timedelta(hours=4)).replace(minute=0, second=0, microsecond=0)

    class EmptyPickerPage:
        def run_js(self, script: str, *args):
            if "scheduled-picker" in script and "snapshot" in script:
                return {"found": True, "date": "", "time": "", "snapshot": "div[TUXInput]=empty"}
            return False

        def ele(self, *args, **kwargs):
            return None

    uploader = TikTokManifestUploader(profile_path="/tmp/fake-profile")
    uploader.page = EmptyPickerPage()  # type: ignore[assignment]
    monkeypatch.setattr(uploader, "_target", lambda: uploader.page)

    with caplog.at_level(logging.ERROR):
        assert uploader._set_schedule_once(target_dt.isoformat()) is False
    assert "picker_snapshot=div[TUXInput]=empty" in caplog.text
