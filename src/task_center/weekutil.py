"""ISO week, period, and majority-bucket helpers for the weekly planner."""

from __future__ import annotations

import re
from datetime import date, timedelta

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_WEEK_RE = re.compile(r"^(?P<year>\d{4})-W(?P<week>\d{2})$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_date(value: str) -> date:
    text = value.strip()
    if not DATE_RE.match(text):
        raise ValueError(f"无效日期: {value!r}，应为 YYYY-MM-DD")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无效日期: {value!r}") from exc


def week_start(value: date) -> date:
    return value - timedelta(days=value.weekday())


def week_end(value: date) -> date:
    return week_start(value) + timedelta(days=6)


def week_label(value: date) -> str:
    iso = value.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def parse_week_label(label: str) -> date:
    match = _WEEK_RE.match(label.strip())
    if not match:
        raise ValueError(f"无效周: {label!r}，应为 YYYY-Www")
    year = int(match.group("year"))
    week = int(match.group("week"))
    try:
        return date.fromisocalendar(year, week, 1)
    except ValueError as exc:
        raise ValueError(f"无效周: {label!r}") from exc


def shift_week(label: str, delta: int) -> str:
    return week_label(parse_week_label(label) + timedelta(weeks=delta))


def week_days(start: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range(7)]


def days_between(start: date, end: date) -> int:
    return (end - start).days + 1


def detect_period_kind(start: date, end: date) -> str:
    days = days_between(start, end)
    if days == 7 and start.weekday() == 0:
        return "week"
    if 28 <= days <= 35:
        return "month"
    if 84 <= days <= 100:
        return "quarter"
    if 365 <= days <= 366:
        return "year"
    return "custom"


def duration_bucket(start: date, end: date) -> int:
    return max(1, days_between(start, end) // 30)


def level_key(kind: str, start: date, end: date) -> tuple[str, int]:
    bucket = duration_bucket(start, end) if kind == "custom" else 0
    return kind, bucket


def majority_month(start: date, end: date) -> tuple[int, int]:
    counts: dict[tuple[int, int], int] = {}
    current = start
    while current <= end:
        key = (current.year, current.month)
        counts[key] = counts.get(key, 0) + 1
        current += timedelta(days=1)
    return max(counts.items(), key=lambda item: (item[1], item[0]))[0]


def majority_quarter(start: date, end: date) -> tuple[int, int]:
    counts: dict[tuple[int, int], int] = {}
    current = start
    while current <= end:
        key = (current.year, (current.month - 1) // 3 + 1)
        counts[key] = counts.get(key, 0) + 1
        current += timedelta(days=1)
    return max(counts.items(), key=lambda item: (item[1], item[0]))[0]


def majority_year(start: date, end: date) -> tuple[int, int]:
    counts: dict[tuple[int, int], int] = {}
    current = start
    while current <= end:
        key = (current.year, 0)
        counts[key] = counts.get(key, 0) + 1
        current += timedelta(days=1)
    return max(counts.items(), key=lambda item: (item[1], item[0]))[0]


def periods_touch_or_overlap(
    left_start: date, left_end: date, right_start: date, right_end: date
) -> bool:
    return left_start <= right_end + timedelta(days=1) and right_start <= left_end + timedelta(
        days=1
    )


def quarter_label(year: int, quarter: int) -> str:
    names = {1: "一", 2: "二", 3: "三", 4: "四"}
    return f"{year}年第{names.get(quarter, quarter)}季度"


def format_date(value: date) -> str:
    return value.isoformat()


def format_period(start: date, end: date) -> str:
    return f"{start.isoformat()} ~ {end.isoformat()}"
