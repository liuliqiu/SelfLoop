from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from scripts.tech_radar.timeutil import (
    WeekError,
    parse_week,
    week_key,
    week_range,
)

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)


def test_week_key_and_current() -> None:
    assert week_key(NOW, TZ) == "2026-W46"
    assert parse_week("current", now=NOW, tz=TZ) == "2026-W46"


def test_week_last_and_explicit() -> None:
    assert parse_week("last", now=NOW, tz=TZ) == "2026-W45"
    assert parse_week("2026-W01", now=NOW, tz=TZ) == "2026-W01"


def test_week_range_cross_year() -> None:
    start, end = week_range("2026-W01", TZ)
    assert start.date().isoformat() == "2025-12-29"
    assert end.date().isoformat() == "2026-01-05"
    assert (end - start).days == 7


@pytest.mark.parametrize("value", ["2026-W54", "next", "2026-46", "2026-W0"])
def test_invalid_week(value: str) -> None:
    with pytest.raises(WeekError):
        parse_week(value, now=NOW, tz=TZ)
