"""ISO week and timezone helpers."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WEEK_RE = re.compile(r"^(\d{4})-W(\d{1,2})$", re.IGNORECASE)


class WeekError(ValueError):
    """Raised when an ISO week value cannot be parsed."""


def get_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise WeekError(f"未知时区: {name}") from exc


def week_key(moment: datetime, tz: ZoneInfo) -> str:
    if moment.tzinfo is None:
        raise ValueError("week_key 需要带时区的 datetime")
    local = moment.astimezone(tz)
    iso = local.date().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def parse_week(value: str, *, now: datetime, tz: ZoneInfo) -> str:
    """Resolve current/last/YYYY-Www into a week key."""

    text = value.strip()
    lowered = text.lower()
    current = week_key(now, tz)
    if lowered == "current":
        return current
    if lowered == "last":
        start, _ = week_range(current, tz)
        return week_key(start - timedelta(days=7), tz)
    match = _WEEK_RE.match(text)
    if not match:
        raise WeekError(f"周格式无效: {value}，应为 current、last 或 YYYY-Www")
    year = int(match.group(1))
    week = int(match.group(2))
    try:
        date.fromisocalendar(year, week, 1)
    except ValueError as exc:
        raise WeekError(f"周不存在: {value}") from exc
    return f"{year}-W{week:02d}"


def week_range(key: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    match = _WEEK_RE.match(key)
    if not match:
        raise WeekError(f"周格式无效: {key}")
    year = int(match.group(1))
    week = int(match.group(2))
    try:
        monday = date.fromisocalendar(year, week, 1)
    except ValueError as exc:
        raise WeekError(f"周不存在: {key}") from exc
    start = datetime.combine(monday, time.min, tzinfo=tz)
    return start, start + timedelta(days=7)


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_utc_iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def from_utc_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def local_date(moment: datetime, tz: ZoneInfo) -> date:
    return moment.astimezone(tz).date()
