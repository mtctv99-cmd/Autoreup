from __future__ import annotations

import json
import logging
import re
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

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


def extract_episode_from_title(title: str) -> int | None:
    """Extract episode number from title in various languages (vi: Tập/Phần, km: ភាគ, en: Ep/Part, etc.)."""
    if not title:
        return None
    match = re.search(r'(?:Tập|tập|EP|Ep|ep|Part|part|Phần|phần|ភាគ)\s*(\d+)', str(title))
    if match:
        try:
            return int(match.group(1))
        except (ValueError, TypeError):
            pass
    return None


def compact_channel_pending(
    upload_queue_base: Path | str,
    channel_id: str,
    now_utc: datetime | None = None,
    *,
    min_lead_minutes: int = 30,
    search_days: int = 60,
) -> int:
    """Auto-compact and defragment pending schedule slots for a channel.

    Ensures continuous schedule with zero empty days:
    1. Fills all available schedule slots chronologically from tomorrow (or min_lead_minutes) forward.
    2. Respects max_per_day, slot_times, allowed_weekdays from channel's upload_window.
    3. Keeps locked future slots from done/ and uploading/ entries intact.
    4. Preserves series episode ordering (later episodes always scheduled strictly after earlier ones).
    5. Returns count of shifted pending entries.
    """
    base_dir = Path(upload_queue_base)
    channel_dir = base_dir / channel_id
    pending_dir = channel_dir / "pending"
    if not pending_dir.exists():
        return 0

    pending_items: list[tuple[Path, dict[str, Any]]] = []
    for p in sorted(pending_dir.glob("*/manifest.json")):
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if m.get("upload_immediately") is True:
            continue
        next_attempt = _to_utc_instant(m.get("next_attempt_at"))
        pending_items.append((p, m))

    if not pending_items:
        return 0

    # Determine upload_window and platform
    upload_window = None
    platform = ""
    for _, m in pending_items:
        win = m.get("upload_window") or m.get("schedule")
        if win and isinstance(win, dict) and win.get("times"):
            upload_window = win
            platform = str(m.get("platform") or "").lower()
            break

    if not upload_window:
        return 0

    norm_window = normalize_upload_schedule(upload_window)
    slot_times = _slot_times(norm_window)
    if not slot_times:
        return 0

    tz = _schedule_timezone(norm_window)
    allowed_weekdays = _allowed_weekdays(norm_window)
    max_per_day = calculate_daily_quota(norm_window, platform=platform)

    now = now_utc or datetime.now(tz=timezone.utc)
    local_now = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=timezone.utc).astimezone(tz)
    min_slot_time = local_now + timedelta(minutes=min_lead_minutes)

    locked_slots: set[datetime] = set()
    latest_locked_ep: dict[str, dict[int, datetime]] = {}
    day_counts: dict[Any, int] = {}

    def _lock_slot(m: dict[str, Any], *, min_time: datetime | None = None) -> None:
        sched = m.get("scheduled_time")
        if not sched:
            return
        instant = _to_utc_instant(sched)
        if instant is None:
            return
        slot_dt = instant.astimezone(tz)
        if slot_dt < (min_time or min_slot_time):
            return
        locked_slots.add(slot_dt)
        d = slot_dt.date()
        day_counts[d] = day_counts.get(d, 0) + 1

        skey = str(m.get("series_key") or "")
        ep_val = m.get("episode_number")
        try:
            ep_int = int(ep_val) if ep_val is not None and int(ep_val) > 0 else None
        except (TypeError, ValueError):
            ep_int = None
        if ep_int is None:
            ep_int = extract_episode_from_title(m.get("title") or "")
        if skey and ep_int is not None:
            latest_locked_ep.setdefault(skey, {})[ep_int] = slot_dt

    for st in ("done", "uploading", "failed"):
        sdir = channel_dir / st
        if not sdir.exists():
            continue
        for p in sdir.glob("*/manifest.json"):
            try:
                m = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            _lock_slot(m)

    kept_pending: list[tuple[Path, dict[str, Any]]] = []
    for p, m in pending_items:
        next_attempt = _to_utc_instant(m.get("next_attempt_at"))
        sched_dt = _to_utc_instant(m.get("scheduled_time"))
        if next_attempt and next_attempt > now:
            _lock_slot(m)
        elif sched_dt is not None and now <= sched_dt <= min_slot_time:
            # Still-upcoming slot inside the lead window: keep it as-is instead
            # of pushing the whole channel forward every time the clock reaches
            # T-30m before the next slot. Expired slots (sched_dt < now) still
            # fall through and get compacted forward.
            _lock_slot(m, min_time=now)
        else:
            kept_pending.append((p, m))
    pending_items = kept_pending

    def _item_key(item: tuple[Path, dict[str, Any]]):
        _, m = item
        sched_dt = _to_utc_instant(m.get("scheduled_time")) or datetime.max.replace(tzinfo=timezone.utc)
        ep_val = m.get("episode_number")
        try:
            ep_int = int(ep_val) if ep_val is not None and int(ep_val) > 0 else None
        except (TypeError, ValueError):
            ep_int = None
        if ep_int is None:
            ep_int = extract_episode_from_title(m.get("title") or "")
        created_dt = _to_utc_instant(m.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)
        return (sched_dt, ep_int or 0, created_dt)

    pending_items.sort(key=_item_key)

    remaining = []
    for p, m in pending_items:
        skey = str(m.get("series_key") or "")
        ep_val = m.get("episode_number")
        try:
            ep_int = int(ep_val) if ep_val is not None and int(ep_val) > 0 else None
        except (TypeError, ValueError):
            ep_int = None
        if ep_int is None:
            ep_int = extract_episode_from_title(m.get("title") or "")
        remaining.append({
            "path": p,
            "manifest": m,
            "series_key": skey,
            "episode_number": ep_int,
        })

    series_assigned_eps: dict[str, dict[int, datetime]] = {}
    assigned_slots: dict[Path, datetime] = {}

    for day_offset in range(search_days):
        day = local_now.date() + timedelta(days=day_offset)
        if day.weekday() not in allowed_weekdays:
            continue
        if day_counts.get(day, 0) >= max_per_day:
            continue

        for slot in slot_times:
            candidate = datetime.combine(day, slot, tzinfo=tz)
            if candidate <= min_slot_time:
                continue
            if candidate in locked_slots:
                continue
            if day_counts.get(day, 0) >= max_per_day:
                break

            chosen_idx = None
            for idx, item in enumerate(remaining):
                skey = item["series_key"]
                ep_int = item["episode_number"]
                if skey and ep_int is not None:
                    # 1. Must wait if an earlier episode of the same series is still in remaining
                    if any(
                        other["series_key"] == skey
                        and other["episode_number"] is not None
                        and other["episode_number"] < ep_int
                        for other in remaining
                    ):
                        continue

                    # 2. Must be strictly after earlier locked or assigned episodes of this series
                    earlier_slots = []
                    if skey in latest_locked_ep:
                        for prev_ep, prev_dt in latest_locked_ep[skey].items():
                            if prev_ep < ep_int:
                                earlier_slots.append(prev_dt)
                    if skey in series_assigned_eps:
                        for prev_ep, prev_dt in series_assigned_eps[skey].items():
                            if prev_ep < ep_int:
                                earlier_slots.append(prev_dt)
                    if earlier_slots and candidate <= max(earlier_slots):
                        continue

                chosen_idx = idx
                break

            if chosen_idx is not None:
                item = remaining.pop(chosen_idx)
                path = item["path"]
                assigned_slots[path] = candidate
                day_counts[day] = day_counts.get(day, 0) + 1
                skey = item["series_key"]
                ep_int = item["episode_number"]
                if skey and ep_int is not None:
                    series_assigned_eps.setdefault(skey, {})[ep_int] = candidate
                if not remaining:
                    break
        if not remaining:
            break

    shifted = 0
    for path, new_dt in assigned_slots.items():
        new_iso = new_dt.isoformat()
        try:
            m = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if m.get("scheduled_time") != new_iso:
            old_sched = m.get("scheduled_time")
            m["scheduled_time"] = new_iso
            try:
                path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
                shifted += 1
                logger.info(
                    "upload_schedule: auto-compacted chan=%s job=%s: %s -> %s",
                    channel_id, m.get("job_id") or path.parent.name, old_sched, new_iso,
                )
            except OSError:
                pass

    return shifted

