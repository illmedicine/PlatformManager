"""When the next sync is due: every `refreshMinutes`, and once a day at a fixed wall-clock time (default 01:00 US Eastern).

The daily run guarantees a fresh snapshot is loaded before people start their day, whatever restarts or builds happened since.
Pure functions, so the schedule can be tested without waiting.
"""
import logging
import re
from datetime import datetime, time as dtime, timedelta, timezone

log = logging.getLogger("ppm.schedule")

DEFAULT_TIME = "01:00"
DEFAULT_ZONE = "America/New_York"


def _parse_time(text):
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(text or ""))
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return int(m.group(1)), int(m.group(2))
    log.warning("dailySync.time %r is not HH:MM; using %s", text, DEFAULT_TIME)
    return 1, 0


def _zone(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # no tz database: fall back to the server's own clock
        log.warning("Time zone %r is not available; the daily sync uses the server's local time.", name)
        return None


def next_daily(after, hhmm=DEFAULT_TIME, zone=DEFAULT_ZONE):
    """The first moment (UTC) after `after` when the wall clock in `zone` reads hh:mm. Follows daylight saving."""
    h, m = _parse_time(hhmm)
    tz = _zone(zone)
    if tz is None:
        local = after.astimezone().replace(tzinfo=None)
        cand = datetime.combine(local.date(), dtime(h, m))
        if cand <= local:
            cand += timedelta(days=1)
        return cand.astimezone(timezone.utc)  # a naive time is read as local
    local = after.astimezone(tz)
    cand = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if cand <= local:
        cand = (local + timedelta(days=1)).replace(hour=h, minute=m, second=0, microsecond=0)
    return cand.astimezone(timezone.utc)


def next_due(interval_due, daily_due):
    """(timestamp, reason) of whichever sync comes first. Either may be None when it is switched off."""
    options = [(t, why) for t, why in ((interval_due, "interval"), (daily_due, "daily")) if t is not None]
    return min(options, key=lambda o: o[0]) if options else (None, None)
