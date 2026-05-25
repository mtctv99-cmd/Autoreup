from sever.services.upload_schedule import (
    apply_default_schedule,
    default_upload_schedule,
    normalize_upload_schedule,
    schedule_from_config,
)


def test_default_upload_schedule_uses_two_daily_slots_and_timezone() -> None:
    schedule = default_upload_schedule()

    assert schedule == {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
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
