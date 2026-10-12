from __future__ import annotations

from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_UPLOAD_SCHEDULE: dict[str, Any] = {
    "mode": "weekly",
    "times": ["10:00", "18:00"],
    "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "max_per_day": 1,
    "timezone": "Asia/Ho_Chi_Minh",
}

_WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


PLATFORM_MAX_DAILY_QUOTA: dict[str, int] = {
    "tiktok": 5,
    "youtube": 10,
    "facebook": 10,
}

DEFAULT_RESERVED_DAILY_SLOTS = 2


def calculate_daily_quota(schedule: dict[str, Any] | None, platform: str = "") -> int:
    """Tự động tính toán số video tối đa 1 ngày dựa trên số slot giờ và trần bảo vệ nền tảng (chừa slot dự phòng)."""
    if not isinstance(schedule, dict):
        return 1
    norm = normalize_upload_schedule(schedule)
    slot_count = len(_slot_times(norm)) or 1
    plat = platform.lower().strip()
    platform_ceiling = PLATFORM_MAX_DAILY_QUOTA.get(plat, 10)

    reserved = schedule.get("reserved_slots")
    if reserved is None:
        reserved = DEFAULT_RESERVED_DAILY_SLOTS if plat else 0
    try:
        reserved = max(0, int(reserved))
    except (TypeError, ValueError):
        reserved = DEFAULT_RESERVED_DAILY_SLOTS if plat else 0

    effective_ceiling = max(1, platform_ceiling - reserved)

    raw_max = schedule.get("max_per_day")
    if raw_max in (None, "", "auto", 0) or str(raw_max).lower() == "auto":
        return min(slot_count, effective_ceiling)
    try:
        val = int(raw_max)
        if val <= 0:
            return min(slot_count, effective_ceiling)
        return min(val, effective_ceiling)
    except (TypeError, ValueError):
        return min(slot_count, effective_ceiling)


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
    if "max_per_day" not in schedule or schedule.get("max_per_day") in (None, "", "auto", 0) or str(schedule.get("max_per_day", "")).lower() == "auto":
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


def _schedule_timezone(schedule: dict[str, Any]) -> Any:
    name = str(schedule.get("timezone") or DEFAULT_UPLOAD_SCHEDULE["timezone"])
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _slot_times(schedule: dict[str, Any]) -> list[time]:
    parsed: list[time] = []
    for raw in schedule.get("times") or []:
        try:
            hour, minute = str(raw).split(":", 1)
            parsed.append(time(int(hour), int(minute)))
        except (TypeError, ValueError):
            continue
    return sorted(parsed)


def _allowed_weekdays(schedule: dict[str, Any]) -> set[int]:
    """Return the set of allowed weekday indexes (Mon=0..Sun=6).

    Daily mode and weekly mode with no/invalid days fall back to all 7 days.
    """
    if str(schedule.get("mode") or "").lower() != "weekly":
        return set(range(7))
    days = schedule.get("days")
    if not isinstance(days, list) or not days:
        return set(range(7))
    allowed = {_WEEKDAY_NAMES.index(str(d)) for d in days if str(d) in _WEEKDAY_NAMES}
    return allowed or set(range(7))


def _iter_candidate_slots(
    schedule: dict[str, Any] | None,
    after: datetime,
    *,
    search_days: int = 21,
):
    """Yield valid slot datetimes (in the schedule timezone) strictly after ``after``.

    Honors ``times``, weekly ``days`` and ``timezone``. Shared iterator behind
    :func:`next_slot_after` and :func:`next_free_slot_after` so both agree on
    what a valid slot is.
    """
    schedule = normalize_upload_schedule(schedule)
    slot_times = _slot_times(schedule)
    if not slot_times:
        return
    tz = _schedule_timezone(schedule)
    local_after = after.astimezone(tz) if after.tzinfo else after.replace(tzinfo=timezone.utc).astimezone(tz)
    allowed_weekdays = _allowed_weekdays(schedule)
    for day_offset in range(search_days):
        day = local_after.date() + timedelta(days=day_offset)
        if day.weekday() not in allowed_weekdays:
            continue
        for slot in slot_times:
            candidate = datetime.combine(day, slot, tzinfo=tz)
            if candidate > local_after:
                yield candidate


def _to_utc_instant(value: Any) -> datetime | None:
    """Normalize a datetime or ISO string to a UTC instant for slot comparison."""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def next_free_slot_after(
    schedule: dict[str, Any] | None,
    after: datetime,
    taken: Any = None,
    *,
    search_days: int = 21,
) -> str | None:
    """Return the next valid slot strictly after ``after`` not in ``taken``.

    ``taken`` is a collection of datetimes or ISO strings already reserved
    (e.g. slots held by same-channel pending entries). Used to defer a failed
    upload without double-booking a slot another video already holds.
    Returns an ISO 8601 timestamp (schedule timezone) or ``None``.
    """
    taken_instants = set()
    if taken:
        for item in taken:
            instant = _to_utc_instant(item)
            if instant is not None:
                taken_instants.add(instant)
    for candidate in _iter_candidate_slots(schedule, after, search_days=search_days):
        if candidate.astimezone(timezone.utc) in taken_instants:
            continue
        return candidate.isoformat()
    return None


def next_slot_after(
    schedule: dict[str, Any] | None,
    after: datetime,
    *,
    search_days: int = 21,
) -> str | None:
    """Return the next valid schedule slot strictly after ``after``.

    Honors ``times``, weekly ``days`` and ``timezone``. Returns an ISO 8601
    timestamp (in the schedule timezone) or ``None`` when the schedule has no
    usable slot times. Used to push a failed upload to the next allowed window
    instead of retrying immediately.
    """
    for candidate in _iter_candidate_slots(schedule, after, search_days=search_days):
        return candidate.isoformat()
    return None
