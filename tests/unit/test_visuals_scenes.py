from __future__ import annotations

from datetime import date, timedelta

import pytest

from task_center.services.visuals_scenes import (
    WeekMetrics,
    build_combo_scene,
    build_counts_scene,
    build_visual_plan,
    metrics_hash,
)
from task_center.services.weekly_visuals import normalize_weeks


def _week(
    start: str,
    *,
    weight: float | None = 80.0,
    run_km: float | None = 10.0,
    run_count: int | None = 2,
    strength_count: int | None = 2,
) -> WeekMetrics:
    day = date.fromisoformat(start)
    iso = day.isocalendar()
    return WeekMetrics(
        week=f"{iso.year}-W{iso.week:02d}",
        start=day,
        end=day + timedelta(days=6),
        weight_kg=weight,
        previous_weight_kg=None,
        weight_delta_kg=None,
        run_km=run_km,
        run_count=run_count,
        strength_count=strength_count,
        commute_km=None,
        work_days=None,
        work_items=None,
    )


def _weeks() -> list[WeekMetrics]:
    starts = ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30"]
    weights = [80.44, 81.47, 81.65, 80.71, 80.34]
    runs = [14.0, 12.0, 20.6, 11.0, 23.3]
    counts = [2, 2, 3, 2, 3]
    strengths = [4, 2, 3, 1, 3]
    return [
        _week(
            start,
            weight=weight,
            run_km=run,
            run_count=count,
            strength_count=strength,
        )
        for start, weight, run, count, strength in zip(
            starts, weights, runs, counts, strengths, strict=True
        )
    ]


def test_combo_scene_uses_null_for_missing_values() -> None:
    weeks = _weeks()
    weeks[2] = _week("2026-11-16", weight=None, run_km=None)
    scene = build_combo_scene(tuple(weeks))
    props = scene["composition"]["props"]
    assert scene["id"] == "window-combo"
    assert props["line"]["values"] == [80.44, 81.47, None, 80.71, 80.34]
    assert props["bars"]["values"] == [14.0, 12.0, None, 11.0, 23.3]
    assert props["weeks"][2] == {"label": "W47", "note": "11-16"}
    assert props["stat"]["value"] == "80.34"


def test_combo_scene_requires_three_to_twelve_weeks() -> None:
    with pytest.raises(ValueError):
        build_combo_scene(tuple(_weeks()[:2]))


def test_counts_scene_groups_by_week_and_uses_two_series_colors() -> None:
    scene = build_counts_scene(tuple(_weeks()))
    props = scene["composition"]["props"]
    assert "rows" not in props
    assert props["group"]["series"] == [
        {"label": "跑步"},
        {"label": "力量", "tone": "accent"},
    ]
    assert props["group"]["weeks"] == [
        {"label": "W45", "note": "11-02", "values": [2, 4]},
        {"label": "W46", "note": "11-09", "values": [2, 2]},
        {"label": "W47", "note": "11-16", "values": [3, 3]},
        {"label": "W48", "note": "11-23", "values": [2, 1]},
        {"label": "W49", "note": "11-30", "values": [3, 3]},
    ]
    assert props["group"]["maxWeeks"] == 12
    assert props["stat"] == {"label": "W45–W49 合计", "value": "25", "unit": "次"}


def test_counts_scene_keeps_missing_weeks_null() -> None:
    weeks = [_week("2026-11-02", run_count=None, strength_count=None)] * 3
    scene = build_counts_scene(tuple(weeks))
    props = scene["composition"]["props"]
    assert props["group"]["weeks"][0]["values"] == [None, None]
    assert props["stat"]["value"] == "未记录"
    assert "未记录" in scene["meta"]["alt"]


def test_visual_plan_has_only_combo_and_grouped_counts() -> None:
    plan = build_visual_plan(_weeks())
    assert plan.window == "2026-W49"
    assert [spec.image_relpath for spec in plan.window_specs] == [
        "2026-W49/window-combo.png",
        "2026-W49/window-counts.png",
    ]
    assert plan.window_specs[0].cache_key == plan.window_specs[1].cache_key
    assert all(spec.scene["composition"]["use"] in {"combo", "counts"} for spec in plan.specs)

    changed = build_visual_plan([*_weeks()[:-1], _week("2026-11-30", weight=79.0)])
    assert changed.window_specs[0].cache_key != plan.window_specs[0].cache_key


def test_metrics_hash_is_order_sensitive_and_canonical() -> None:
    assert metrics_hash({"b": 2, "a": 1}) == metrics_hash({"a": 1, "b": 2})
    assert metrics_hash({"a": 1}) != metrics_hash({"a": 2})


def test_normalize_weeks_clamps_and_falls_back() -> None:
    assert normalize_weeks(None) == (5, "")
    assert normalize_weeks("8") == (8, "")
    assert normalize_weeks("1")[0] == 3
    assert normalize_weeks("99")[0] == 12
    assert normalize_weeks("abc")[0] == 5
    assert "整数" in normalize_weeks("abc")[1]
