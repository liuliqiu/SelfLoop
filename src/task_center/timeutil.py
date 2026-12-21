"""Time, duration, and formatting helpers."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DURATION_PART = re.compile(r"(?P<value>\d+)(?P<unit>ms|s|m|h|d)")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def now_iso() -> str:
    return iso(utcnow()) or ""


def parse_duration(value: str | int | float) -> int:
    """Parse ``30s`` / ``1h30m`` / integer seconds into whole seconds."""
    if isinstance(value, bool):
        raise ValueError("duration must not be a boolean")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("duration must be >= 0")
        return value
    if isinstance(value, float):
        if value < 0:
            raise ValueError("duration must be >= 0")
        return int(value)
    text = value.strip().lower()
    if not text:
        raise ValueError("duration is empty")
    if text.isdigit():
        return int(text)
    pos = 0
    total = 0.0
    for match in _DURATION_PART.finditer(text):
        if match.start() != pos:
            raise ValueError(f"invalid duration: {value!r}")
        total += int(match.group("value")) * _UNIT_SECONDS[match.group("unit")]
        pos = match.end()
    if pos != len(text):
        raise ValueError(f"invalid duration: {value!r}")
    return int(total)


def human_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "—"
    total = max(0, round(seconds))
    if total < 60:
        return f"{total} 秒"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def human_bytes(size: int | None) -> str:
    if size is None:
        return "—"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def display_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"未知时区: {name}") from exc


def local_time(value: datetime | str | None, tz_name: str = "Asia/Shanghai") -> str:
    if value is None:
        return "—"
    dt = parse_iso(value) if isinstance(value, str) else value
    if dt is None:
        return "—"
    try:
        zone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        zone = _DISPLAY_TZ
    return dt.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
