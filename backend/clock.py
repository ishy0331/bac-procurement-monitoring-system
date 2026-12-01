"""
backend/clock.py - "today" in the City's own time zone.

The server (an Azure VM) runs on UTC, which is 8 hours behind Santa Rosa. Between 00:00 and 08:00 Manila time
date.today() on the server still returned yesterday, so a date typed correctly was refused as "in the future"
(BUG-004). Every "is this date in the future / past the deadline" check must use today_local() instead.

Set TIMEZONE in config.py to change the zone (default "Asia/Manila"). If the zone database is not installed
(Windows without the tzdata package) a fixed UTC+8 clock is used, so the result is the same.
"""
from datetime import date, datetime, timedelta, timezone

try:
    import config
    _NAME = getattr(config, "TIMEZONE", "Asia/Manila")
except Exception:                                   # tests may stub config
    _NAME = "Asia/Manila"

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo(_NAME)
except Exception:
    _TZ = timezone(timedelta(hours=8))


def now_local():
    """Current local date and time (timezone-aware)."""
    return datetime.now(_TZ)


def today_local():
    """Today's date in the City's time zone."""
    return now_local().date()
