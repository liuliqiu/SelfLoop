"""Local-date range helpers and per-turn date context for the AI assistant.

All date filters are inclusive local calendar dates (``YYYY-MM-DD``) interpreted
in the configured display timezone (``config.timezone``).  Stored UTC timestamps
are converted to the local date before comparing.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from task_center.errors import ValidationError
from task_center.weekutil import DATE_RE, WEEKDAY_LABELS, week_end, week_label, week_start


def timezone_zone(tz_name: str | None) -> ZoneInfo:
    name = (tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def parse_date_arg(raw: Any, field: str) -> date | None:
    """Parse an optional ``YYYY-MM-DD`` tool argument into a date."""

    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if not DATE_RE.match(text):
        raise ValidationError(
            f"无效参数 {field}: {raw!r}，应为 YYYY-MM-DD（invalid_date）",
            code="invalid_date",
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(
            f"无效参数 {field}: {raw!r}，应为有效日期（invalid_date）",
            code="invalid_date",
        ) from exc


def parse_date_range(
    start_date: Any = None, end_date: Any = None
) -> tuple[date | None, date | None]:
    """Parse an optional inclusive local date range; validate ordering."""

    start = parse_date_arg(start_date, "start_date")
    end = parse_date_arg(end_date, "end_date")
    if start is not None and end is not None and start > end:
        raise ValidationError(
            f"无效日期范围: start_date={start.isoformat()} 晚于 end_date={end.isoformat()}"
            "（invalid_date_range）",
            code="invalid_date_range",
        )
    return start, end


def local_date_of_timestamp(value: datetime | str | None, tz_name: str | None) -> date | None:
    """Convert a stored (UTC) timestamp to its local calendar date."""

    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return None
        candidate = text
        if candidate.endswith("Z"):
            candidate = candidate[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(candidate)
        except ValueError:
            try:
                # Date-only strings (e.g. from legacy data) are treated as local dates.
                parsed = date.fromisoformat(text)
            except ValueError:
                return None
            return parsed
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(timezone_zone(tz_name)).date()


def in_date_range(
    value: datetime | str | None,
    start: date | None,
    end: date | None,
    tz_name: str | None,
) -> bool:
    if start is None and end is None:
        return True
    local_date = local_date_of_timestamp(value, tz_name)
    if local_date is None:
        return False
    if start is not None and local_date < start:
        return False
    return not (end is not None and local_date > end)


def build_date_context(tz_name: str, now: datetime | None = None) -> dict[str, Any]:
    """Compute the fixed per-turn local date context."""

    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    zone = timezone_zone(tz_name)
    local = moment.astimezone(zone)
    local_date = local.date()
    utc = moment.astimezone(UTC)
    week_begin = week_start(local_date)
    week_finish = week_end(local_date)
    recent_start = local_date - timedelta(days=6)
    iso = local_date.isocalendar()
    return {
        "timezone": str(tz_name or "Asia/Shanghai"),
        "now_local": local.isoformat(timespec="seconds"),
        "now_utc": utc.isoformat(timespec="seconds"),
        "local_date": local_date.isoformat(),
        "utc_date": utc.date().isoformat(),
        "weekday": WEEKDAY_LABELS[local_date.weekday()],
        "weekday_index": local_date.weekday(),
        "iso_week": week_label(local_date),
        "iso_year": iso.year,
        "iso_week_number": iso.week,
        "week_start": week_begin.isoformat(),
        "week_end": week_finish.isoformat(),
        "recent7_start": recent_start.isoformat(),
        "recent7_end": local_date.isoformat(),
    }


def format_date_context(context: dict[str, Any]) -> str:
    """Render the date context for the assistant prompt."""

    utc_note = (
        "（与本地日期相同）"
        if context.get("utc_date") == context.get("local_date")
        else f"（UTC 日期: {context.get('utc_date')}）"
    )
    lines = [
        f"当前本地时间: {context.get('now_local')}（时区 {context.get('timezone')}）",
        f"当前 UTC 时间: {context.get('now_utc')} {utc_note}",
        f"今天: {context.get('local_date')} {context.get('weekday')}",
        f"ISO 周: {context.get('iso_week')}（周一到周日）",
        f"本周起止: {context.get('week_start')} ~ {context.get('week_end')}",
        f"过去 7 个自然日（含今天）: {context.get('recent7_start')} ~ {context.get('recent7_end')}",
        "时间解释规则：本周/上周按本地 ISO 周；最近一周/过去一周默认按上述过去 7 个"
        "自然日（含今天），回答开头写明实际起止日期；用户明确日期或周次时以用户为准。",
    ]
    return "\n".join(lines)


__all__ = [
    "build_date_context",
    "format_date_context",
    "in_date_range",
    "local_date_of_timestamp",
    "parse_date_arg",
    "parse_date_range",
    "timezone_zone",
]
