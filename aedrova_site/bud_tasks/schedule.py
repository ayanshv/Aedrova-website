"""Timezone-safe schedule math for daily Bud updates, using only ``zoneinfo``.

Rules:
- A local time that does not exist that day (a daylight-saving gap) runs at the first valid
  minute after the gap. If the whole day was skipped (as Samoa skipped 30 December 2011),
  that day has no run.
- A local time that happens twice (a repeated hour) runs once, at the first occurrence.
- ``weekdays`` means Monday to Friday in the monitor's own timezone.
"""

import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = UTC
DAYS = ("daily", "weekdays")
TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
TZ_LIMIT = 64


def zone(tz):
    """The ``ZoneInfo`` for an IANA name, or ValueError."""
    if not isinstance(tz, str) or not tz or len(tz) > TZ_LIMIT:
        raise ValueError("Choose a valid timezone.")
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("Choose a valid timezone.") from None


def parse_time(local_time):
    """``(hour, minute)`` from "HH:MM" (24-hour, zero-padded), or ValueError."""
    match = TIME.fullmatch(local_time) if isinstance(local_time, str) else None
    if match is None:
        raise ValueError("Choose a time as HH:MM.")
    return int(match[1]), int(match[2])


def check_days(days):
    if days not in DAYS:
        raise ValueError("Days must be daily or weekdays.")
    return days


def as_utc(value):
    """An aware UTC datetime from an aware datetime or epoch seconds."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Times must carry a timezone.")
        return value.astimezone(UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, UTC)
    raise ValueError("Times must be datetimes or epoch seconds.")


def _occurrence(day, hour, minute, tzinfo):
    """The UTC instant ``hour:minute`` on local ``day``, or None if that day has no such run."""
    wall = datetime.combine(day, time(hour, minute))
    first = wall.replace(tzinfo=tzinfo).astimezone(UTC)  # fold=0: the first of a repeated hour
    if first.astimezone(tzinfo).replace(tzinfo=None) == wall:
        return first
    # The wall time is in a gap. fold=1 reads it with the offset after the transition, which
    # lands before the transition; fold=0 lands after it. Find the transition instant.
    lo = wall.replace(tzinfo=tzinfo, fold=1).astimezone(UTC)
    hi = first
    if lo > hi:
        lo, hi = hi, lo
    after_offset = hi.astimezone(tzinfo).utcoffset()
    while hi - lo > timedelta(seconds=1):
        mid = lo + (hi - lo) / 2
        mid = mid.replace(microsecond=0)
        if mid <= lo:
            break
        if mid.astimezone(tzinfo).utcoffset() == after_offset:
            hi = mid
        else:
            lo = mid
    # ``hi`` is the first instant past the gap; round up to a whole minute of local time.
    local = hi.astimezone(tzinfo)
    if local.second or local.microsecond:
        local = (local + timedelta(minutes=1)).replace(second=0, microsecond=0)
        hi = local.astimezone(UTC)
    if local.date() != day:
        return None  # the gap swallowed the rest of the day
    return hi


def next_run(local_time, tz, days, after):
    """The first scheduled instant strictly after ``after``, as an aware UTC datetime."""
    tzinfo = zone(tz)
    hour, minute = parse_time(local_time)
    check_days(days)
    after = as_utc(after)
    # Start a day early: a gap at the end of yesterday can push its run into today.
    day = after.astimezone(tzinfo).date() - timedelta(days=1)
    for _ in range(14):
        if days == "daily" or day.weekday() < 5:
            run = _occurrence(day, hour, minute, tzinfo)
            if run is not None and run > after:
                return run
        day += timedelta(days=1)
    raise ValueError("No scheduled run in the next two weeks.")  # unreachable for real zones


def local_date(instant, tz):
    """The ``YYYY-MM-DD`` date of ``instant`` (datetime or epoch seconds) in ``tz``."""
    return as_utc(instant).astimezone(zone(tz)).date().isoformat()


def missed(scheduled, now, window_hours=6):
    """True when ``now`` is more than ``window_hours`` after ``scheduled``."""
    return as_utc(now) - as_utc(scheduled) > timedelta(hours=window_hours)
