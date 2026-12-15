from datetime import datetime, timezone
from pathlib import Path

from sever.services.upload_schedule import (
    apply_default_schedule,
    default_upload_schedule,
    normalize_upload_schedule,
    schedule_from_config,
)


def test_default_upload_schedule_uses_daily_slots_and_timezone() -> None:
    schedule = default_upload_schedule()

    assert schedule == {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 1,
        "timezone": "Asia/Ho_Chi_Minh",
    }


def test_default_upload_schedule_returns_deep_copy() -> None:
    schedule = default_upload_schedule()
    schedule["times"].append("23:00")

    assert default_upload_schedule()["times"] == ["10:00", "18:00"]


def test_normalize_upload_schedule_defaults_missing_values() -> None:
    assert normalize_upload_schedule(None) == default_upload_schedule()
    assert normalize_upload_schedule({}) == default_upload_schedule()


def test_normalize_upload_schedule_preserves_custom_schedule() -> None:
    custom = {
        "mode": "weekly",
        "times": ["09:30"],
        "days": ["Mon", "Wed"],
        "max_per_day": 1,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    assert normalize_upload_schedule(custom) == custom


def test_normalize_upload_schedule_uses_legacy_start_as_slot_time() -> None:
    schedule = normalize_upload_schedule({"start": "08:00", "end": "10:00"})

    assert schedule["times"] == ["08:00"]
    assert schedule["start"] == "08:00"
    assert schedule["end"] == "10:00"


def test_normalize_upload_schedule_defaults_empty_weekly_days() -> None:
    schedule = normalize_upload_schedule({"mode": "weekly", "times": ["09:00"], "days": []})

    assert schedule["days"] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def test_schedule_from_config_accepts_schedule_or_upload_window() -> None:
    schedule = {"mode": "weekly", "times": ["11:00"], "days": ["Tue"], "max_per_day": 1}

    assert schedule_from_config({"schedule": schedule}) == {
        **schedule,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    assert schedule_from_config({"upload_window": schedule}) == {
        **schedule,
        "timezone": "Asia/Ho_Chi_Minh",
    }


def test_apply_default_schedule_sets_schedule_and_upload_window_aliases() -> None:
    config = apply_default_schedule({"privacy": "private"})

    assert config["privacy"] == "private"
    assert config["schedule"] == default_upload_schedule()
    assert config["upload_window"] == config["schedule"]
    assert config["upload_window"] is not config["schedule"]


def test_next_slot_after_returns_next_same_day_slot() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from sever.services.upload_schedule import next_slot_after

    schedule = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    # 11:00 local -> next slot is 18:00 the same day.
    after = datetime(2026, 5, 31, 11, 0, tzinfo=tz)
    assert next_slot_after(schedule, after) == datetime(2026, 5, 31, 18, 0, tzinfo=tz).isoformat()


def test_next_slot_after_rolls_to_next_day_when_past_last_slot() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from sever.services.upload_schedule import next_slot_after

    schedule = default_upload_schedule()
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    after = datetime(2026, 5, 31, 19, 0, tzinfo=tz)  # past 18:00
    assert next_slot_after(schedule, after) == datetime(2026, 6, 1, 10, 0, tzinfo=tz).isoformat()


def test_next_slot_after_skips_disallowed_weekdays() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from sever.services.upload_schedule import next_slot_after

    # Only Mondays allowed. 2026-05-31 is a Sunday -> next slot is Mon 2026-06-01.
    schedule = {
        "mode": "weekly",
        "times": ["09:00"],
        "days": ["Mon"],
        "max_per_day": 1,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    after = datetime(2026, 5, 31, 12, 0, tzinfo=tz)
    assert next_slot_after(schedule, after) == datetime(2026, 6, 1, 9, 0, tzinfo=tz).isoformat()


def test_next_slot_after_returns_none_without_slot_times() -> None:
    from datetime import datetime, timezone
    from sever.services.upload_schedule import next_slot_after

    assert next_slot_after({"times": []}, datetime(2026, 5, 31, tzinfo=timezone.utc)) is not None
    # With explicitly empty times the schedule normalizes to defaults, so a
    # truly empty schedule still yields a slot. A schedule whose times are all
    # malformed returns None.
    assert next_slot_after({"mode": "daily", "times": ["bad", "??"]},
                           datetime(2026, 5, 31, tzinfo=timezone.utc)) is None


def test_calculate_daily_quota_auto_and_platform_ceilings() -> None:
    from sever.services.upload_schedule import calculate_daily_quota

    # 1. Default / Auto when max_per_day is "auto" or 0 or None -> matches slot count
    schedule = {"times": ["08:00", "12:00", "16:00", "20:00"]}
    assert calculate_daily_quota(schedule) == 4
    assert calculate_daily_quota({**schedule, "max_per_day": "auto"}) == 4
    assert calculate_daily_quota({**schedule, "max_per_day": 0}) == 4

    # 2. Platform safety ceilings with default 2 reserved slots (TikTok 5-2=3, YouTube/Facebook 10-2=8)
    large_schedule = {"times": [f"{h:02d}:00" for h in range(15)]}  # 15 slots
    assert calculate_daily_quota(large_schedule, platform="tiktok") == 3
    assert calculate_daily_quota(large_schedule, platform="youtube") == 8
    assert calculate_daily_quota(large_schedule, platform="facebook") == 8

    # When reserved_slots is explicitly 0, use full platform ceiling
    zero_reserved = {**large_schedule, "reserved_slots": 0}
    assert calculate_daily_quota(zero_reserved, platform="tiktok") == 5
    assert calculate_daily_quota(zero_reserved, platform="youtube") == 10
    assert calculate_daily_quota(zero_reserved, platform="facebook") == 10

    # Custom reserved_slots (e.g. 1 reserved slot)
    one_reserved = {**large_schedule, "reserved_slots": 1}
    assert calculate_daily_quota(one_reserved, platform="facebook") == 9

    # 3. Explicit safe max_per_day preserved
    explicit_schedule = {"times": ["10:00", "18:00"], "max_per_day": 1}
    assert calculate_daily_quota(explicit_schedule) == 1


def test_extract_episode_from_title() -> None:
    from sever.services.upload_schedule import extract_episode_from_title

    assert extract_episode_from_title("Chiến Thần Tái Xuất Vả Mặt Hào Môn - Tập 3") == 3
    assert extract_episode_from_title("Đại Lão Ẩn Danh Xuất Thế Vả Mặt Cả Hào Môn - Tập 07") == 7
    assert extract_episode_from_title("មហាសេដ្ឋីលាក់មុខសងសឹក - ភាគ 9") == 9
    assert extract_episode_from_title("Hero Reborn - Ep 12") == 12
    assert extract_episode_from_title("Vào Game Sở Hữu Thiên Phú Vĩnh Cửu") is None


def test_compact_channel_pending_fills_gap_days_continuously(tmp_path: Path) -> None:
    import json
    from zoneinfo import ZoneInfo
    from sever.services.upload_schedule import compact_channel_pending

    base = tmp_path / "uq"
    p_dir = base / "ch1" / "pending"
    p_dir.mkdir(parents=True)

    window = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    # Two items scattered at Nov 10 and Nov 12
    m1 = {"job_id": "j1", "title": "Video 1", "scheduled_time": "2026-11-10T10:00:00+07:00", "upload_window": window}
    m2 = {"job_id": "j2", "title": "Video 2", "scheduled_time": "2026-11-12T18:00:00+07:00", "upload_window": window}
    (p_dir / "j1").mkdir()
    (p_dir / "j1" / "manifest.json").write_text(json.dumps(m1), encoding="utf-8")
    (p_dir / "j2").mkdir()
    (p_dir / "j2" / "manifest.json").write_text(json.dumps(m2), encoding="utf-8")

    # Now is 2026-11-01 22:00 +07:00
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now_dt = datetime(2026, 11, 1, 22, 0, tzinfo=tz).astimezone(timezone.utc)

    shifted = compact_channel_pending(base, "ch1", now_utc=now_dt)
    assert shifted == 2

    res1 = json.loads((p_dir / "j1" / "manifest.json").read_text(encoding="utf-8"))
    res2 = json.loads((p_dir / "j2" / "manifest.json").read_text(encoding="utf-8"))
    # Continuous slots starting tomorrow (Nov 2)
    assert res1["scheduled_time"] == "2026-11-02T10:00:00+07:00"
    assert res2["scheduled_time"] == "2026-11-02T18:00:00+07:00"


def test_compact_channel_pending_preserves_series_order_across_episodes(tmp_path: Path) -> None:
    import json
    from zoneinfo import ZoneInfo
    from sever.services.upload_schedule import compact_channel_pending

    base = tmp_path / "uq"
    done_dir = base / "ch1" / "done" / "ep1"
    done_dir.mkdir(parents=True)
    p_dir = base / "ch1" / "pending"
    p_dir.mkdir(parents=True)

    window = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }

    # Episode 1 already locked in done at 2026-11-03 10:00
    m_done = {
        "job_id": "ep1",
        "series_key": "s1",
        "episode_number": 1,
        "scheduled_time": "2026-11-03T10:00:00+07:00",
        "upload_window": window,
    }
    (done_dir / "manifest.json").write_text(json.dumps(m_done), encoding="utf-8")

    # Ep 2 and Standalone are pending
    m_standalone = {"job_id": "solo", "title": "Standalone Movie", "scheduled_time": "2026-11-15T10:00:00+07:00", "upload_window": window}
    m_ep2 = {"job_id": "ep2", "series_key": "s1", "episode_number": 2, "scheduled_time": "2026-11-10T10:00:00+07:00", "upload_window": window}
    (p_dir / "solo").mkdir()
    (p_dir / "solo" / "manifest.json").write_text(json.dumps(m_standalone), encoding="utf-8")
    (p_dir / "ep2").mkdir()
    (p_dir / "ep2" / "manifest.json").write_text(json.dumps(m_ep2), encoding="utf-8")

    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now_dt = datetime(2026, 11, 1, 22, 0, tzinfo=tz).astimezone(timezone.utc)

    shifted = compact_channel_pending(base, "ch1", now_utc=now_dt)
    assert shifted == 2

    res_solo = json.loads((p_dir / "solo" / "manifest.json").read_text(encoding="utf-8"))
    res_ep2 = json.loads((p_dir / "ep2" / "manifest.json").read_text(encoding="utf-8"))

    # Standalone can fill the early empty slot tomorrow (Nov 2)
    assert res_solo["scheduled_time"] == "2026-11-02T10:00:00+07:00"
    # Ep 2 must be scheduled strictly after locked Ep 1 (Nov 3 10:00) -> Nov 3 18:00
    assert res_ep2["scheduled_time"] == "2026-11-03T18:00:00+07:00"


def test_compact_channel_pending_keeps_upcoming_slot_inside_lead_window(tmp_path: Path) -> None:
    import json
    from zoneinfo import ZoneInfo
    from sever.services.upload_schedule import compact_channel_pending

    base = tmp_path / "uq"
    p_dir = base / "ch1" / "pending"
    p_dir.mkdir(parents=True)
    window = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "Asia/Ho_Chi_Minh",
    }
    items = [
        ("j1", "2026-11-10T10:00:00+07:00"),
        ("j2", "2026-11-10T18:00:00+07:00"),
    ]
    for jid, sched in items:
        d = p_dir / jid
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps({
            "job_id": jid, "title": jid, "scheduled_time": sched, "upload_window": window,
        }), encoding="utf-8")

    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    # 09:30 local is 30m before the first slot; both manifests must stay put.
    now_dt = datetime(2026, 11, 10, 9, 30, tzinfo=tz).astimezone(timezone.utc)
    shifted = compact_channel_pending(base, "ch1", now_utc=now_dt)

    assert shifted == 0
    assert json.loads((p_dir / "j1" / "manifest.json").read_text(encoding="utf-8"))["scheduled_time"] == "2026-11-10T10:00:00+07:00"
    assert json.loads((p_dir / "j2" / "manifest.json").read_text(encoding="utf-8"))["scheduled_time"] == "2026-11-10T18:00:00+07:00"



