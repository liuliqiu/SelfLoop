"""5-field cron validation and next-run computation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter


class CronError(ValueError):
    """Invalid cron expression or timezone."""


def normalize_cron(expr: str) -> str:
    """Validate and normalize a 5-field cron expression."""
    text = expr.strip()
    if not text:
        raise CronError("cron 表达式不能为空")
    if text.startswith("@"):
        raise CronError("不支持 @daily 等 cron 宏")
    fields = text.split()
    if len(fields) != 5:
        raise CronError("cron 必须是 5 段：分钟 小时 日 月 星期")
    try:
        valid = croniter.is_valid(text)
    except (KeyError, TypeError, ValueError) as exc:
        raise CronError(f"cron 表达式无效: {text}") from exc
    if not valid:
        raise CronError(f"cron 表达式无效: {text}")
    return " ".join(fields)


def next_run_after(expr: str, after: datetime, timezone: str) -> datetime:
    """Return the first cron occurrence strictly after ``after`` in UTC."""
    text = normalize_cron(expr)
    try:
        zone = ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise CronError(f"未知时区: {timezone}") from exc
    base = after if after.tzinfo is not None else after.replace(tzinfo=UTC)
    local = base.astimezone(zone)
    try:
        raw_next = croniter(text, local).get_next(datetime)
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise CronError(f"无法计算下一次运行时间: {text}") from exc
    if not isinstance(raw_next, datetime):
        raise CronError(f"无法计算下一次运行时间: {text}")
    next_local = raw_next
    if next_local.tzinfo is None:
        next_local = next_local.replace(tzinfo=zone)
    next_utc = next_local.astimezone(UTC)
    if next_utc <= base:
        raise CronError("无法计算下一次运行时间")
    return next_utc


def first_run_in_next_month(expr: str, after: datetime, timezone: str) -> datetime:
    """Return the first cron occurrence in the next local calendar month."""
    text = normalize_cron(expr)
    try:
        zone = ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise CronError(f"未知时区: {timezone}") from exc
    base = after if after.tzinfo is not None else after.replace(tzinfo=UTC)
    local = base.astimezone(zone)
    if local.month == 12:
        month_start = datetime(local.year + 1, 1, 1, tzinfo=zone)
    else:
        month_start = datetime(local.year, local.month + 1, 1, tzinfo=zone)
    return next_run_after(text, month_start - timedelta(seconds=1), timezone)
