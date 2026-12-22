from __future__ import annotations

import base64
import stat
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
import pytest_asyncio

from task_center.config import VisualsConfig
from task_center.services import weekly_visuals
from task_center.services.visuals_scenes import WeekMetrics, build_visual_plan
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _weeks() -> list[WeekMetrics]:
    starts = [
        date(2026, 11, 2),
        date(2026, 11, 9),
        date(2026, 11, 16),
        date(2026, 11, 23),
        date(2026, 11, 30),
    ]
    weights = [80.44, 81.47, 81.65, 80.71, 80.34]
    runs = [14.0, 12.0, 20.6, 11.0, 23.3]
    counts = [2, 2, 3, 2, 3]
    strengths = [4, 2, 3, 1, 3]
    return [
        WeekMetrics(
            week=f"2026-W{45 + index:02d}",
            start=start,
            end=date.fromordinal(start.toordinal() + 6),
            weight_kg=weight,
            previous_weight_kg=None,
            weight_delta_kg=None,
            run_km=run,
            run_count=count,
            strength_count=strength,
            commute_km=None,
            work_days=None,
            work_items=None,
        )
        for index, (start, weight, run, count, strength) in enumerate(
            zip(starts, weights, runs, counts, strengths, strict=True)
        )
    ]


def _fake_harness(tmp_path: Path) -> Path:
    script = tmp_path / "fake-imagekit"
    script.write_text(
        f"""#!/usr/bin/env python3
import base64, json, os, sys
from pathlib import Path
args = sys.argv[1:]
scene = Path(args[args.index("render") + 1])
out = Path(args[args.index("--out") + 1])
image_id = json.loads(scene.read_text(encoding="utf-8"))["id"]
(out / f"{{image_id}}.png").write_bytes(base64.b64decode("{base64.b64encode(PNG_1X1).decode()}"))
counter = os.environ.get("FAKE_HARNESS_COUNTER")
if counter:
    import fcntl
    with open(counter, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        fh.write("1\\n")
        fh.flush()
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _harness_config(config, tmp_path: Path, harness: Path):
    imagekit = tmp_path / "imagekit"
    (imagekit / "bin").mkdir(parents=True)
    (imagekit / "bin" / "imagekit.ts").write_text("fake", encoding="utf-8")
    return replace(
        config,
        visuals=VisualsConfig(imagekit_path=imagekit, output_dir=tmp_path / "visuals"),
    )


async def test_collect_week_series_reads_summaries_and_metrics(database, config) -> None:
    from task_center.services import access

    owner = await access.ensure_default_admin(database)
    starts = [
        date(2026, 11, 2),
        date(2026, 11, 9),
        date(2026, 11, 16),
        date(2026, 11, 23),
        date(2026, 11, 30),
    ]
    for index, start in enumerate(starts):
        content = (
            "## 本周数据\n\n"
            f"- 跑步里程: {[14.0, 12.0, 20.6, 11.0, 23.3][index]} km\n"
            f"- 跑步次数: {[2, 2, 3, 2, 3][index]} 次\n"
            f"- 力量锻炼次数: {[4, 2, 3, 1, 3][index]} 次\n"
        )
        async with database.write_lock, database.session() as session:
            session.add(
                PlannerSummary(
                    id=f"ps_{index}",
                    owner_id=owner.id,
                    actor_id=owner.id,
                    title=f"{start.year} 周总结",
                    period_kind="week",
                    period_start=start.isoformat(),
                    period_end=date.fromordinal(start.toordinal() + 6).isoformat(),
                    parent_id=None,
                    content=content,
                    source="cards",
                    meta={},
                    generated_at=now_iso(),
                    edited_at=None,
                    created_at=now_iso(),
                    updated_at=now_iso(),
                )
            )
            await session.commit()

    points = await weekly_visuals.collect_week_series(
        database, config, end=date(2026, 11, 30), weeks=5
    )
    assert [point.week for point in points] == [
        "2026-W45",
        "2026-W46",
        "2026-W47",
        "2026-W48",
        "2026-W49",
    ]
    assert points[-1].run_km == 23.3
    assert points[-1].run_count == 3
    assert points[-1].strength_count == 3
    assert points[-1].weight_kg is None
    assert "体重" in points[-1].missing_labels()


async def test_collect_week_series_reads_manual_weight(database, config) -> None:
    from task_center.services import planner_metrics

    await planner_metrics.save_week_metrics(
        database, "2026-W49", weight_kg=80.34, commute_km=None, workdays=None
    )
    points = await weekly_visuals.collect_week_series(
        database, config, end=date(2026, 11, 30), weeks=3
    )
    assert points[-1].weight_kg == 80.34
    assert points[-1].weight_delta_kg is None


def test_week_display_formats_missing_values() -> None:
    week = _weeks()[-1]
    row = weekly_visuals.week_display(week)
    assert row["weight"] == "80.34 kg"
    assert row["run_km"] == "23.3 km"
    assert row["commute_km"] == "未记录"
    assert row["missing"] == "上班行程、工作天数"


async def test_render_plan_writes_png_caches_and_forces(
    config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _fake_harness(tmp_path)
    counter = tmp_path / "counter.log"
    monkeypatch.setenv("FAKE_HARNESS_COUNTER", str(counter))
    monkeypatch.setattr(weekly_visuals, "find_node", lambda: str(harness))
    harness_config = _harness_config(config, tmp_path, harness)
    plan = build_visual_plan(_weeks())

    first = await weekly_visuals.render_plan(harness_config, plan)
    assert all(result.ok for result in first)
    assert not any(result.cached for result in first)
    assert (tmp_path / "visuals" / "2026-W49" / "window-combo.png").is_file()
    assert (tmp_path / "visuals" / "2026-W49" / "window-counts.png").is_file()
    assert not (tmp_path / "visuals" / "2026-W45").exists()
    assert counter.read_text().count("1") == len(plan.specs)

    second = await weekly_visuals.render_plan(harness_config, plan)
    assert all(result.ok and result.cached for result in second)
    assert counter.read_text().count("1") == len(plan.specs)

    forced = await weekly_visuals.render_plan(harness_config, plan, force=True)
    assert all(result.ok and not result.cached for result in forced)
    assert counter.read_text().count("1") == len(plan.specs) * 2


async def test_render_plan_reports_missing_imagekit(config, tmp_path: Path) -> None:
    missing = replace(
        config,
        visuals=VisualsConfig(
            imagekit_path=tmp_path / "does-not-exist",
            output_dir=tmp_path / "visuals",
        ),
    )
    results = await weekly_visuals.render_plan(missing, build_visual_plan(_weeks()))
    assert results
    assert all(not result.ok for result in results)
    assert "imagekit 目录不存在" in results[0].error


async def test_render_plan_reports_nonzero_exit(
    config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = tmp_path / "fail-imagekit"
    failing.write_text("#!/bin/sh\necho boom >&2\nexit 2\n", encoding="utf-8")
    failing.chmod(failing.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(weekly_visuals, "find_node", lambda: str(failing))
    harness_config = _harness_config(config, tmp_path, failing)
    results = await weekly_visuals.render_plan(harness_config, build_visual_plan(_weeks()))
    assert all(not result.ok for result in results)
    assert "退出码 2" in results[0].error
    assert "boom" in results[0].error


def test_resolve_end_week_defaults_and_falls_back(config) -> None:
    start, warning = weekly_visuals.resolve_end_week(None, config)
    assert warning == ""
    assert start.weekday() == 0
    fallback, warning = weekly_visuals.resolve_end_week("bad-week", config)
    assert fallback.weekday() == 0
    assert "无法识别周" in warning
    explicit, warning = weekly_visuals.resolve_end_week("2026-W49", config)
    assert explicit == date(2026, 11, 30)
    assert warning == ""
