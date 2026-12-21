from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from task_center.scheduler.cron import CronError, next_run_after, normalize_cron


def test_normalize_cron() -> None:
    assert normalize_cron(" 0  7 * * * ") == "0 7 * * *"


@pytest.mark.parametrize(
    "expr",
    ["", "@daily", "0 7 * *", "0 7 * * * *", "0 25 * * *", "not a cron"],
)
def test_reject_invalid_cron(expr: str) -> None:
    with pytest.raises(CronError):
        normalize_cron(expr)


def test_next_daily_in_timezone() -> None:
    after = datetime(2026, 11, 15, 6, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    nxt = next_run_after("0 7 * * *", after, "Asia/Shanghai")
    assert nxt == datetime(2026, 11, 14, 23, 0, tzinfo=UTC)
    assert nxt > after


def test_next_every_15_minutes() -> None:
    after = datetime(2026, 11, 15, 6, 31, tzinfo=ZoneInfo("Asia/Shanghai"))
    nxt = next_run_after("*/15 * * * *", after, "Asia/Shanghai")
    assert nxt == datetime(2026, 11, 14, 22, 45, tzinfo=UTC)


def test_next_month_end() -> None:
    after = datetime(2026, 11, 15, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    nxt = next_run_after("0 0 31 * *", after, "Asia/Shanghai")
    assert nxt == datetime(2026, 12, 30, 16, 0, tzinfo=UTC)


def test_next_weekday() -> None:
    after = datetime(2026, 11, 15, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))  # Sunday
    nxt = next_run_after("0 9 * * 1-5", after, "Asia/Shanghai")
    assert nxt == datetime(2026, 11, 16, 1, 0, tzinfo=UTC)  # Monday 09:00 +08:00


def test_invalid_timezone() -> None:
    after = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    with pytest.raises(CronError):
        next_run_after("0 7 * * *", after, "Not/AZone")


def test_first_run_in_next_month() -> None:
    from task_center.scheduler.cron import first_run_in_next_month

    after = datetime(2026, 11, 8, 0, 5, tzinfo=UTC)
    nxt = first_run_in_next_month("0 7 7-31 * *", after, "Asia/Shanghai")
    assert nxt == datetime(2026, 12, 6, 23, 0, tzinfo=UTC)


def test_first_run_in_next_month_rolls_over_year() -> None:
    from task_center.scheduler.cron import first_run_in_next_month

    after = datetime(2026, 12, 31, 15, 30, tzinfo=UTC)
    nxt = first_run_in_next_month("0 7 7-31 * *", after, "Asia/Shanghai")
    assert nxt == datetime(2027, 1, 6, 23, 0, tzinfo=UTC)
