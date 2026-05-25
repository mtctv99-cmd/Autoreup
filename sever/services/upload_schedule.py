from __future__ import annotations

from copy import deepcopy
from typing import Any

DEFAULT_UPLOAD_SCHEDULE: dict[str, Any] = {
    "mode": "weekly",
    "times": ["10:00", "18:00"],
    "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "max_per_day": 2,
    "timezone": "Asia/Ho_Chi_Minh",
}


def default_upload_schedule() -> dict[str, Any]:
    return deepcopy(DEFAULT_UPLOAD_SCHEDULE)


def normalize_upload_schedule(value: Any | None) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        return default_upload_schedule()

    schedule = deepcopy(value)
    default = default_upload_schedule()
    if not schedule.get("mode"):
        schedule["mode"] = default["mode"]
    if not isinstance(schedule.get("times"), list) or not schedule["times"]:
        legacy_start = schedule.get("start")
        schedule["times"] = [legacy_start] if isinstance(legacy_start, str) and legacy_start else default["times"]
    if schedule.get("mode") == "weekly" and (not isinstance(schedule.get("days"), list) or not schedule["days"]):
        schedule["days"] = default["days"]
    if not schedule.get("timezone"):
        schedule["timezone"] = default["timezone"]
    if "max_per_day" not in schedule:
        schedule["max_per_day"] = len(schedule.get("times", [])) or 1
    return schedule


def schedule_from_config(config: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(config, dict):
        return default_upload_schedule()
    return normalize_upload_schedule(config.get("schedule") or config.get("upload_window"))


def apply_default_schedule(config: dict[str, Any] | None) -> dict[str, Any]:
    next_config = deepcopy(config) if isinstance(config, dict) else {}
    schedule = schedule_from_config(next_config)
    next_config["schedule"] = deepcopy(schedule)
    next_config["upload_window"] = deepcopy(schedule)
    return next_config
