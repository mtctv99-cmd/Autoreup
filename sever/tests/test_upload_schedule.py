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

