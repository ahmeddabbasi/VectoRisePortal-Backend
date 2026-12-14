"""Pakistan time. Stored instants are UTC. Calendar dates are PKT."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
PKT = ZoneInfo("Asia/Karachi")
PKT_OFFSET = timedelta(hours=5)


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_pkt(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(PKT)


def today_pkt() -> date:
    return to_pkt(now_utc()).date()


def pkt_wall(value: datetime) -> datetime:
    """Pakistan clock with the timezone removed, for schedule comparisons."""
    return to_pkt(value).replace(tzinfo=None)


def schedule_wall(value: datetime) -> datetime:
    """Schedule columns are Pakistan clock times. A UTC label from storage is the same clock."""
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def pkt_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=PKT).astimezone(UTC)
    return start, start + timedelta(days=1)


def pkt_datetime(day: date, clock: time) -> datetime:
    """UTC instant for a Pakistan wall-clock time on a Pakistan date."""
    return datetime.combine(day, clock.replace(tzinfo=None), tzinfo=PKT).astimezone(UTC)


def week_start_pkt(day: date) -> date:
    """Monday of the Pakistan week that contains this date."""
    return day - timedelta(days=day.weekday())


def next_week_range(day: date) -> tuple[date, date]:
    """Monday and Sunday of the next complete Pakistan week."""
    start = week_start_pkt(day) + timedelta(days=7)
    return start, start + timedelta(days=6)


def format_clock(clock: time) -> str:
    hour = clock.hour % 12 or 12
    suffix = "AM" if clock.hour < 12 else "PM"
    return f"{hour}:{clock.minute:02d} {suffix}"


def format_duration(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    hours, mins = divmod(max(int(minutes), 0), 60)
    return f"{hours}h {mins}m"


def days_due(now: datetime, last: date | None, hour: int, minute: int) -> list[date]:
    """PKT dates whose end-of-day cutoff has passed and have not been processed."""
    local = to_pkt(now)
    today = local.date()
    cutoff = datetime.combine(today, time(hour=hour, minute=minute), tzinfo=PKT)
    latest = today if local >= cutoff else today - timedelta(days=1)
    if last is None:
        return [latest]
    if last >= latest:
        return []
    days: list[date] = []
    cursor = last + timedelta(days=1)
    while cursor <= latest:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def as_utc_iso(value: datetime | None) -> str | None:
    instant = as_utc(value)
    if instant is None:
        return None
    return instant.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return as_utc(parsed)


def format_pkt(value: datetime | None) -> str:
    if value is None:
        return ""
    local = to_pkt(value)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[local.month - 1]
    return f"{local.day} {month} {local.year}, {hour}:{local.minute:02d} {suffix} PKT"


def shift_bounds(work_date: date, start: time, end: time) -> tuple[datetime, datetime, int, bool]:
    """Naive Pakistan wall clocks. An end at or before the start finishes the next calendar day."""
    start_at = datetime.combine(work_date, start)
    overnight = (end.hour, end.minute) <= (start.hour, start.minute)
    end_at = datetime.combine(work_date + timedelta(days=1 if overnight else 0), end)
    minutes = max(0, int((end_at - start_at).total_seconds() // 60))
    return start_at, end_at, minutes, overnight


def missed_daily_run(now: datetime, last_pkt_date: date | None, hour: int, minute: int) -> date | None:
    """PKT date to record after a due run, or None when today's slot is not due yet."""
    local = to_pkt(now)
    today = local.date()
    slot = datetime.combine(today, time(hour=hour, minute=minute), tzinfo=PKT)
    if last_pkt_date == today:
        return None
    if local >= slot:
        return today
    yesterday = today - timedelta(days=1)
    if last_pkt_date is None or last_pkt_date < yesterday:
        return yesterday
    return None
