"""Tests for the ReviewSectionProvider SPI and weekly-summary decoupling."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
import pytest_asyncio

from plugin_helpers import REPO_PLUGINS_DIR
from task_center.plugin_runtime import PluginRuntime
from task_center.review_sections import (
    ReviewContext,
    ReviewSection,
    clear_review_section_providers,
    collect_review_sections,
    get_review_section_providers,
    register_review_section_provider,
    reset_review_section_providers,
)
from task_center.services import planner, planner_summaries
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
def _reset_providers(config):
    reset_review_section_providers()
    runtime = PluginRuntime(config, plugins_dir=REPO_PLUGINS_DIR)
    runtime.load_all()
    try:
        yield runtime
    finally:
        runtime.unload_all()
        reset_review_section_providers()


def _payload() -> dict[str, Any]:
    return {
        "week": "2026-W49",
        "sleep": {
            "avg_total_minutes": 382.4,
            "avg_deep_minutes": 23.6,
            "avg_rem_minutes": 101.2,
        },
        "body_battery": {"avg_max": 71.2, "avg_min": 12.4, "week_min": 7},
        "training_status": {
            "weekly_load_total": 1801,
            "load_tunnel_min": 200,
            "load_tunnel_max": 500,
            "vo2_max_latest": 45.6,
            "fitness_age_latest": 30,
        },
        "missing": ["sleep_score", "hrv"],
        "runs": {
            "count": 3,
            "avg_gct_balance_percent": 50.2,
            "avg_gct_balance_left_percent": 50.2,
            "avg_gct_balance_right_percent": 49.8,
            "avg_gct_time_ms": 262.0,
            "avg_vertical_oscillation_mm": 63.9,
            "avg_step_length_mm": 812.0,
            "avg_vertical_ratio_percent": 8.1,
        },
    }


def _write_health(config, week: str = "2026-W49") -> None:
    config.health.weekly_dir.mkdir(parents=True, exist_ok=True)
    (config.health.weekly_dir / f"{week}.json").write_text(
        json.dumps(_payload(), ensure_ascii=False), encoding="utf-8"
    )


async def _seed_week(database, start: date) -> None:
    await planner.create_entry(
        database,
        entry_date=start.isoformat(),
        tag="work/项目A",
        start_time="09:00",
        end_time="10:00",
        content="完成一件事",
    )


class _CustomProvider:
    async def section(self, ctx: ReviewContext) -> list[ReviewSection]:
        return [
            ReviewSection(id="custom.late", title="later", content="- 自定义: 后", order=200),
            ReviewSection(id="custom.early", title="early", content="- 自定义: 前", order=1),
        ]


async def test_collect_review_sections_orders_and_isolates_failures() -> None:
    clear_review_section_providers()
    register_review_section_provider(_CustomProvider())
    ctx = ReviewContext(week="2026-W49", start=date(2026, 11, 30))
    sections = await collect_review_sections(ctx)
    assert [item.id for item in sections] == ["custom.early", "custom.late"]


async def test_default_provider_registered() -> None:
    providers = get_review_section_providers()
    assert providers
    ctx = ReviewContext(week="2026-W49", payload=_payload())
    sections = await collect_review_sections(ctx)
    assert any(item.id == "garmin.health" for item in sections)


async def test_core_has_no_default_provider_without_plugins() -> None:
    clear_review_section_providers()
    ctx = ReviewContext(week="2026-W49", payload=_payload())
    sections = await collect_review_sections(ctx)
    assert not any(item.id == "garmin.health" for item in sections)


async def test_weekly_summary_without_providers_has_no_health_lines(database, config) -> None:
    start = date(2026, 11, 30)
    await _seed_week(database, start)
    _write_health(config)
    clear_review_section_providers()
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    content = summary["content"]
    assert "## 本周数据" in content
    assert "- 健康数据:" not in content
    assert "- 平均睡眠:" not in content
    assert "- 跑步动态:" not in content
    assert "- 工作天数:" in content


async def test_weekly_summary_with_default_provider_has_health_lines(database, config) -> None:
    start = date(2026, 11, 30)
    await _seed_week(database, start)
    _write_health(config)
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    content = summary["content"]
    assert "- 平均睡眠: 6h22（382 分钟）" in content
    assert "- 健康数据缺失项: 睡眠分、HRV" in content
    assert "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）" in content
    assert content.index("- 工作天数:") < content.index("- 平均睡眠:")
    assert content.index("- 健康数据缺失项:") < content.index("- 跑步动态:")
