from __future__ import annotations

from datetime import date

import pytest

from task_center.weekutil import (
    days_between,
    detect_period_kind,
    duration_bucket,
    format_period,
    level_key,
    majority_month,
    majority_quarter,
    majority_year,
    parse_date,
    parse_week_label,
    periods_touch_or_overlap,
    quarter_label,
    shift_week,
    week_days,
    week_end,
    week_label,
    week_start,
)


def test_parse_and_format_dates() -> None:
    assert parse_date("2026-12-04") == date(2026, 12, 4)
    with pytest.raises(ValueError):
        parse_date("2026/12/04")
    with pytest.raises(ValueError):
        parse_date("2026-02-30")


def test_iso_week_helpers() -> None:
    value = date(2026, 12, 4)
    assert week_start(value) == date(2026, 11, 30)
    assert week_end(value) == date(2026, 12, 6)
    assert week_label(value) == "2026-W49"
    assert parse_week_label("2026-W49") == date(2026, 11, 30)
    assert shift_week("2026-W49", -1) == "2026-W48"
    assert shift_week("2026-W49", 1) == "2026-W50"
    assert week_days(date(2026, 11, 30))[0] == date(2026, 11, 30)
    assert week_days(date(2026, 11, 30))[-1] == date(2026, 12, 6)
    with pytest.raises(ValueError):
        parse_week_label("2026-49")
    with pytest.raises(ValueError):
        parse_week_label("2026-W60")


def test_cross_year_week_label() -> None:
    assert week_label(date(2027, 1, 1)) == "2026-W53"


def test_period_kind_detection() -> None:
    assert detect_period_kind(date(2026, 11, 30), date(2026, 12, 6)) == "week"
    assert detect_period_kind(date(2026, 12, 1), date(2026, 12, 28)) == "month"
    assert detect_period_kind(date(2026, 10, 1), date(2026, 12, 31)) == "quarter"
    assert detect_period_kind(date(2026, 1, 1), date(2026, 12, 31)) == "year"
    assert detect_period_kind(date(2026, 12, 1), date(2027, 1, 5)) == "custom"
    assert detect_period_kind(date(2026, 10, 1), date(2026, 11, 30)) == "custom"


def test_majority_buckets() -> None:
    assert majority_month(date(2026, 11, 30), date(2026, 12, 6)) == (2026, 12)
    assert majority_month(date(2026, 12, 28), date(2027, 1, 3)) == (2026, 12)
    assert majority_quarter(date(2026, 8, 1), date(2026, 9, 30)) == (2026, 3)
    assert majority_year(date(2026, 11, 1), date(2027, 1, 31)) == (2026, 0)
    assert quarter_label(2026, 4) == "2026年第四季度"


def test_level_key_groups_custom_by_duration() -> None:
    assert level_key("month", date(2026, 12, 1), date(2026, 12, 28)) == ("month", 0)
    assert level_key("custom", date(2026, 12, 1), date(2027, 1, 3)) == ("custom", 1)
    assert duration_bucket(date(2026, 12, 1), date(2027, 1, 3)) == 1
    assert level_key("custom", date(2021, 1, 1), date(2025, 12, 31))[1] > 1


def test_period_helpers() -> None:
    assert days_between(date(2026, 12, 1), date(2026, 12, 7)) == 7
    assert periods_touch_or_overlap(
        date(2026, 12, 1), date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 14)
    )
    assert not periods_touch_or_overlap(
        date(2026, 12, 1), date(2026, 12, 7), date(2026, 12, 9), date(2026, 12, 15)
    )
    assert format_period(date(2026, 12, 1), date(2026, 12, 7)) == "2026-12-01 ~ 2026-12-07"
