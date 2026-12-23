from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from scripts.health import fetch_prev_week
from typer.testing import CliRunner

import task_center.cli.main as cli
from plugin_helpers import REPO_PLUGINS_DIR
from task_center.errors import NotFoundError
from task_center.plugin_runtime import PluginRuntime
from task_center.review_sections import reset_review_section_providers
from task_center.services import (
    health,
    planner,
    planner_metrics,
    planner_summaries,
    schedules,
)
from task_center.services import (
    scripts as scripts_service,
)
from task_center.services import (
    tasks as tasks_service,
)
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
def _health_review_plugin(config):
    """Load the standalone health-review plugin so weekly summaries include health.

    ``garmin`` is disabled here so the health-review plugin is not shadowed by
    its manifest ``conflicts_with = ["garmin"]`` declaration (standalone
    health-review behavior).
    """

    reset_review_section_providers()
    standalone = replace(config, plugins=replace(config.plugins, disabled=("garmin",)))
    runtime = PluginRuntime(standalone, plugins_dir=REPO_PLUGINS_DIR)
    runtime.load_all()
    assert runtime.is_loaded("health-review")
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
            "avg_score": None,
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
    }


def _runs() -> dict[str, Any]:
    return {
        "count": 3,
        "avg_gct_balance_percent": 50.2,
        "avg_gct_balance_left_percent": 50.2,
        "avg_gct_balance_right_percent": 49.8,
        "avg_gct_time_ms": 262.0,
        "avg_vertical_oscillation_mm": 63.9,
        "avg_step_length_mm": 812.0,
        "avg_vertical_ratio_percent": 8.1,
        "average_weighting": "distance",
    }


def _write_health(config, week: str = "2026-W49", payload: dict[str, Any] | None = None) -> None:
    config.health.weekly_dir.mkdir(parents=True, exist_ok=True)
    (config.health.weekly_dir / f"{week}.json").write_text(
        json.dumps(payload or _payload(), ensure_ascii=False),
        encoding="utf-8",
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


def test_render_week_data_health_lines_example() -> None:
    assert health.render_week_data_health_lines(_payload()) == [
        "- 平均睡眠: 6h22（382 分钟）",
        "- 睡眠分段: 深睡 24 分 / REM 101 分（周均）",
        "- 体电量: 日均最高 71 / 日均最低 12，周内最低 7",
        "- 训练负荷: 1801（合适区间 200-500）",
        "- VO2max: 45.6（体能年龄 30）",
        "- 健康数据缺失项: 睡眠分、HRV",
    ]


def test_render_week_data_run_lines_example() -> None:
    payload = {**_payload(), "runs": _runs()}
    assert health.render_week_data_run_lines(payload) == [
        "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）· 触地时间 262 ms · 垂直振幅 63.9 mm",
        "- 跑步步幅/垂直比率: 步幅 812 mm · 垂直比率 8.1%（周均）",
    ]


def test_render_week_data_run_lines_missing_or_empty() -> None:
    assert health.render_week_data_run_lines(None) == ["- 跑步动态: 未记录"]
    assert health.render_week_data_run_lines({}) == ["- 跑步动态: 未记录"]
    assert health.render_week_data_run_lines({"runs": {"count": 0}}) == ["- 跑步动态: 未记录"]
    assert health.render_week_data_run_lines({"runs": {"count": 1, "avg_gct_time_ms": None}}) == [
        "- 跑步动态: 未记录"
    ]


def test_render_week_data_run_lines_partial_values() -> None:
    payload = {
        "runs": {
            "count": 2,
            "avg_gct_balance_percent": None,
            "avg_gct_balance_left_percent": 50.2,
            "avg_gct_balance_right_percent": 49.8,
            "avg_gct_time_ms": None,
            "avg_vertical_oscillation_mm": 63.9,
            "avg_step_length_mm": None,
            "avg_vertical_ratio_percent": 8.1,
        }
    }
    assert health.render_week_data_run_lines(payload) == [
        "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）· 触地时间 未记录 ms · 垂直振幅 63.9 mm",
        "- 跑步步幅/垂直比率: 步幅 未记录 mm · 垂直比率 8.1%（周均）",
    ]


def test_week_data_section_puts_run_lines_after_health_lines() -> None:
    health_data = {**_payload(), "runs": _runs()}
    lines = planner_metrics.render_week_data_section({}, health_data=health_data)
    assert "- 健康数据缺失项: 睡眠分、HRV" in lines
    assert "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）" in "\n".join(lines)
    assert lines.index("- 健康数据缺失项: 睡眠分、HRV") < lines.index(
        "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）· 触地时间 262 ms · 垂直振幅 63.9 mm"
    )


def test_verify_metrics_ignores_run_dynamics_lines() -> None:
    content = (
        "## 本周数据\n\n"
        "- 跑步里程: 23.46 km\n"
        "- 跑步次数: 3 次\n"
        "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）"
        "· 触地时间 262 ms · 垂直振幅 63.9 mm\n"
        "- 跑步步幅/垂直比率: 步幅 812 mm · 垂直比率 8.1%（周均）\n"
    )
    conflicts = planner_metrics.verify_metrics({"run_km": 23.46, "run_count": 3}, content)
    assert conflicts == []

    assert health.render_append_section(_payload()) == (
        "## 本周健康（Garmin）\n"
        "\n"
        "- 平均睡眠: 6h22（382 分钟，深睡 24 分 / REM 101 分）\n"
        "- 体电量: 日均最高 71 / 最低 12，周内最低 7\n"
        "- 训练负荷: 1801（区间 200-500）\n"
        "- VO2max: 45.6，体能年龄 30\n"
        "- 未记录: 睡眠分、HRV\n"
        "- 跑步动态: 未记录\n"
    )
    assert health.render_append_section({**_payload(), "runs": _runs()}) == (
        "## 本周健康（Garmin）\n"
        "\n"
        "- 平均睡眠: 6h22（382 分钟，深睡 24 分 / REM 101 分）\n"
        "- 体电量: 日均最高 71 / 最低 12，周内最低 7\n"
        "- 训练负荷: 1801（区间 200-500）\n"
        "- VO2max: 45.6，体能年龄 30\n"
        "- 未记录: 睡眠分、HRV\n"
        "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）"
        "· 触地时间 262 ms · 垂直振幅 63.9 mm\n"
        "- 跑步步幅/垂直比率: 步幅 812 mm · 垂直比率 8.1%（周均）\n"
    )


def test_missing_health_file_renders_unrecorded() -> None:
    assert health.render_week_data_health_lines(None) == ["- 健康数据: 未记录"]
    assert health.render_week_data_run_lines(None) == ["- 跑步动态: 未记录"]
    lines = planner_metrics.render_week_data_section({}, health_data=None)
    assert "- 健康数据: 未记录" in lines
    assert "- 跑步动态: 未记录" in lines
    assert health.render_append_section(None) == (
        "## 本周健康（Garmin）\n\n- 未记录: 全部\n- 跑步动态: 未记录\n"
    )


def test_load_week_health_missing_and_invalid(tmp_path: Path) -> None:
    weekly = tmp_path / "weekly"
    assert health.load_week_health(weekly, "2026-W49") is None
    weekly.mkdir()
    (weekly / "2026-W49.json").write_text("{bad json", encoding="utf-8")
    assert health.load_week_health(weekly, "2026-W49") is None
    _write_payload = {"week": "2026-W49"}
    (weekly / "2026-W49.json").write_text(json.dumps(_write_payload), encoding="utf-8")
    assert health.load_week_health(weekly, "2026-W49") == _write_payload


def test_strip_health_sections_removes_week_data_lines_and_append_section() -> None:
    content = (
        "# 2026-W49 周总结\n"
        "\n"
        "## 本周数据\n"
        "\n"
        "- 体重: 80 kg\n"
        "- 平均睡眠: 6h22（382 分钟）\n"
        "- 健康数据缺失项: 睡眠分、HRV\n"
        "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）"
        "· 触地时间 262 ms · 垂直振幅 63.9 mm\n"
        "- 跑步步幅/垂直比率: 步幅 812 mm · 垂直比率 8.1%（周均）\n"
        "\n"
        "## 工作\n"
        "\n"
        "完成\n"
        "\n"
        "## 本周健康（Garmin）\n"
        "\n"
        "- 平均睡眠: 6h22（382 分钟）\n"
    )
    cleaned = health.strip_health_sections(content)
    assert "平均睡眠" not in cleaned
    assert "跑步动态" not in cleaned
    assert "跑步步幅/垂直比率" not in cleaned
    assert "本周健康" not in cleaned
    assert "- 体重: 80 kg" in cleaned
    assert "## 工作" in cleaned
    assert "完成" in cleaned


async def test_weekly_summary_includes_health_lines(database, config) -> None:
    start = date(2026, 11, 30)
    await _seed_week(database, start)
    _write_health(config, payload={**_payload(), "runs": _runs()})
    summary = await planner_summaries.generate_weekly_summary(database, config, start)
    content = summary["content"]
    assert "- 平均睡眠: 6h22（382 分钟）" in content
    assert "- 睡眠分段: 深睡 24 分 / REM 101 分（周均）" in content
    assert "- 体电量: 日均最高 71 / 日均最低 12，周内最低 7" in content
    assert "- 训练负荷: 1801（合适区间 200-500）" in content
    assert "- VO2max: 45.6（体能年龄 30）" in content
    assert "- 健康数据缺失项: 睡眠分、HRV" in content
    assert "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）" in content
    assert "- 跑步步幅/垂直比率: 步幅 812 mm · 垂直比率 8.1%（周均）" in content
    assert "## 本周健康（Garmin）" not in content
    assert content.index("- 工作天数:") < content.index("- 平均睡眠:")
    assert content.index("- 健康数据缺失项:") < content.index("- 跑步动态:")


async def test_weekly_summary_without_health_file_uses_unrecorded(database, config) -> None:
    start = date(2026, 11, 30)
    await _seed_week(database, start)
    summary = await planner_summaries.generate_weekly_summary(database, config, start)
    content = summary["content"]
    assert "- 健康数据: 未记录" in content
    assert "- 平均睡眠:" not in content


async def test_weekly_summary_partial_health_values_use_unrecorded(database, config) -> None:
    start = date(2026, 11, 30)
    await _seed_week(database, start)
    _write_health(
        config,
        payload={
            "week": "2026-W49",
            "sleep": {"avg_total_minutes": None},
            "body_battery": {"avg_max": None, "avg_min": 10, "week_min": None},
            "training_status": {"weekly_load_total": None},
            "missing": ["sleep_score", "hrv"],
        },
    )
    summary = await planner_summaries.generate_weekly_summary(database, config, start)
    content = summary["content"]
    assert "- 平均睡眠: 未记录" in content
    assert "- 体电量: 日均最高 未记录 / 日均最低 10，周内最低 未记录" in content
    assert "- 训练负荷: 未记录" in content
    assert "- VO2max: 未记录" in content
    assert "- 跑步动态: 未记录" in content


def test_parent_content_does_not_copy_health() -> None:
    child = {
        "id": "ps_child",
        "title": "2026-W49 周总结",
        "period_start": "2026-11-30",
        "period_end": "2026-12-06",
        "content": (
            "# 2026-W49 周总结\n\n"
            "## 本周数据\n\n"
            "- 体重: 80 kg\n"
            "- 平均睡眠: 6h22（382 分钟）\n"
            "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）"
            "· 触地时间 262 ms · 垂直振幅 63.9 mm\n\n"
            "## 工作\n\n"
            "完成一件事\n\n"
            "## 本周健康（Garmin）\n\n"
            "- 平均睡眠: 6h22（382 分钟）\n"
        ),
    }
    content = planner_summaries.build_parent_content(
        "2026 年 12 月父总结", date(2026, 11, 30), date(2026, 12, 6), [child]
    )
    assert "本周健康" not in content
    assert "平均睡眠" not in content
    assert "跑步动态" not in content
    assert "完成一件事" in content
    prompt = planner_summaries._parent_prompt(
        "2026 年 12 月父总结", date(2026, 11, 30), date(2026, 12, 6), [child]
    )
    assert "本周健康" not in prompt
    assert "平均睡眠" not in prompt
    assert "跑步动态" not in prompt
    assert "完成一件事" in prompt


async def test_append_health_section_dry_run_and_idempotent(database, config) -> None:
    created = await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content="## 工作\n\n完成一件事",
    )
    _write_health(config)

    dry = await planner_summaries.append_health_section(database, config, "2026-W49", dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["section"].startswith("## 本周健康（Garmin）")
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content == "## 工作\n\n完成一件事"

    appended = await planner_summaries.append_health_section(database, config, "2026-W49")
    assert appended["status"] == "appended"
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content.startswith("## 工作\n\n完成一件事\n\n## 本周健康（Garmin）")
    assert fresh.content.count("## 本周健康（Garmin）") == 1

    again = await planner_summaries.append_health_section(database, config, "2026-W49")
    assert again["status"] == "exists"
    unchanged = await planner_summaries.get_summary(database, str(created["id"]))
    assert unchanged.content == fresh.content


async def test_append_health_section_update_replaces_only_health_section(database, config) -> None:
    content = (
        "# 2026-W49 周总结\n\n"
        "前面保留\n\n"
        "## 本周健康（Garmin）\n\n"
        "- 旧内容: 旧值\n\n"
        "## 工作\n\n"
        "完成一件事\n"
    )
    created = await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content=content,
    )
    _write_health(config, payload={**_payload(), "runs": _runs()})

    dry = await planner_summaries.append_health_section(
        database, config, "2026-W49", dry_run=True, update=True
    )
    assert dry["status"] == "dry_run"
    assert dry["replaced"] is True
    assert "- 旧内容: 旧值" not in str(dry["section"])
    assert "- 跑步动态: 触地平衡 50.2%" in str(dry["section"])
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content == content.rstrip()

    updated = await planner_summaries.append_health_section(
        database, config, "2026-W49", update=True
    )
    assert updated["status"] == "updated"
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content.startswith("# 2026-W49 周总结\n\n前面保留\n\n## 本周健康（Garmin）\n\n")
    assert "- 旧内容: 旧值" not in fresh.content
    assert "- 平均睡眠: 6h22（382 分钟，深睡 24 分 / REM 101 分）" in fresh.content
    assert "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）" in fresh.content
    assert fresh.content.endswith("\n\n## 工作\n\n完成一件事")
    assert fresh.content.count("## 本周健康（Garmin）") == 1

    again = await planner_summaries.append_health_section(database, config, "2026-W49")
    assert again["status"] == "exists"


async def test_append_health_section_requires_weekly_summary(database, config) -> None:
    _write_health(config, week="2026-W49")
    with pytest.raises(NotFoundError):
        await planner_summaries.append_health_section(database, config, "2026-W49")


async def test_health_append_cli_dry_run(database, config, monkeypatch) -> None:
    created = await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content="## 工作\n\n完成一件事",
    )
    _write_health(config)
    monkeypatch.setattr(cli, "load_config", lambda: config)
    result = await asyncio.to_thread(
        CliRunner().invoke,
        cli.app,
        ["health", "append", "2026-W49", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "## 本周健康（Garmin）" in result.output
    assert "- 平均睡眠: 6h22（382 分钟，深睡 24 分 / REM 101 分）" in result.output
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content == "## 工作\n\n完成一件事"


async def test_health_append_cli_update_dry_run(database, config, monkeypatch) -> None:
    content = "## 本周健康（Garmin）\n\n- 旧内容: 旧值\n\n## 工作\n\n完成"
    created = await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content=content,
    )
    _write_health(config, payload={**_payload(), "runs": _runs()})
    monkeypatch.setattr(cli, "load_config", lambda: config)
    result = await asyncio.to_thread(
        CliRunner().invoke,
        cli.app,
        ["health", "append", "2026-W49", "--dry-run", "--update"],
    )
    assert result.exit_code == 0, result.output
    assert "将替换为：" in result.output
    assert "- 跑步动态: 触地平衡 50.2%" in result.output
    assert "- 旧内容: 旧值" not in result.output
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content == content


async def test_clean_run_markers_dry_run_and_idempotent(database, config, monkeypatch) -> None:
    content = (
        "# 2026-W50 周总结\n\n"
        "## 运动\n\n"
        "#### 12-10 周四\n\n"
        "540跑5公里\n\n"
        "<!-- garmin:run -->\n"
        "跑步 5.37 km · 配速 6'15\" · 心率 171\n"
        "触地平衡 50.5%（左 50.5 / 右 49.5）\n"
        "<!-- /garmin:run -->\n\n"
        "<!-- keep me -->\n"
        "主人自己的注释保留\n"
    )
    created = await planner_summaries.create_standalone_summary(
        database,
        title="2026-W50 周总结",
        period_start="2026-12-07",
        period_end="2026-12-13",
        content=content,
    )
    dry = await planner_summaries.clean_run_markers(database, "2026-W50", dry_run=True)
    assert dry["status"] == "dry_run"
    assert dry["removed"] == 2
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content == content.rstrip()

    monkeypatch.setattr(cli, "load_config", lambda: config)
    cli_result = await asyncio.to_thread(
        CliRunner().invoke,
        cli.app,
        ["health", "clean-markers", "2026-W50", "--dry-run"],
    )
    assert cli_result.exit_code == 0, cli_result.output
    assert "将删除 2 行" in cli_result.output

    cleaned = await planner_summaries.clean_run_markers(database, "2026-W50")
    assert cleaned["status"] == "cleaned"
    assert cleaned["removed"] == 2
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert "<!-- garmin:run -->" not in fresh.content
    assert "<!-- /garmin:run -->" not in fresh.content
    assert "<!-- keep me -->" in fresh.content
    assert "主人自己的注释保留" in fresh.content
    assert "跑步 5.37 km · 配速 6'15\" · 心率 171" in fresh.content
    assert "触地平衡 50.5%（左 50.5 / 右 49.5）" in fresh.content
    assert fresh.content.startswith("# 2026-W50 周总结\n\n## 运动\n\n#### 12-10 周四")

    again = await planner_summaries.clean_run_markers(database, "2026-W50")
    assert again["status"] == "noop"
    assert again["removed"] == 0
    unchanged = await planner_summaries.get_summary(database, str(created["id"]))
    assert unchanged.content == fresh.content


def test_previous_week_uses_last_complete_iso_week() -> None:
    assert fetch_prev_week.previous_week(date(2026, 12, 13)) == (
        date(2026, 11, 30),
        date(2026, 12, 6),
    )
    assert fetch_prev_week.previous_week(date(2026, 12, 14)) == (
        date(2026, 12, 7),
        date(2026, 12, 13),
    )


def test_fetch_prev_week_writes_log(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        calls.append(list(argv))
        return 0

    monkeypatch.setattr(fetch_prev_week.fetch_garmin, "main", fake_main)
    out = tmp_path / "health"
    code = fetch_prev_week.main(["--out", str(out), "--today", "2026-12-13"])
    assert code == 0
    assert calls == [
        [
            "--cn",
            "--from",
            "2026-11-30",
            "--to",
            "2026-12-06",
            "--out",
            str(out),
        ]
    ]
    log = (out / "fetch-prev-week.log").read_text(encoding="utf-8")
    assert "2026-11-30 ~ 2026-12-06" in log
    assert "退出码: 0" in log


async def test_health_register_fetch_task_cli(database, config, monkeypatch) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: config)
    runner = CliRunner()
    first = await asyncio.to_thread(runner.invoke, cli.app, ["health", "register-fetch-task"])
    assert first.exit_code == 0, first.output
    assert "0 22 * * 0" in first.output
    assert "Asia/Shanghai" in first.output

    scripts_list = await scripts_service.list_scripts(database, include_archived=True)
    tasks_list = await tasks_service.list_tasks(database, include_archived=True)
    assert [item["name"] for item in scripts_list] == ["Garmin 上周健康取数"]
    assert [item["name"] for item in tasks_list] == ["Garmin 上周健康取数"]
    task_id = str(tasks_list[0]["id"])
    schedule = await schedules.get_schedule(database, task_id, config.timezone)
    assert schedule is not None
    assert schedule["cron"] == "0 22 * * 0"
    assert schedule["enabled"] is True
    assert schedule["next_run_at"] is not None

    second = await asyncio.to_thread(runner.invoke, cli.app, ["health", "register-fetch-task"])
    assert second.exit_code == 0, second.output
    scripts_again = await scripts_service.list_scripts(database, include_archived=True)
    tasks_again = await tasks_service.list_tasks(database, include_archived=True)
    assert len(scripts_again) == 1
    assert len(tasks_again) == 1
    assert tasks_again[0]["id"] == task_id


async def test_health_register_fetch_task_requires_shanghai_timezone(
    database, config, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: replace(config, timezone="UTC"))
    result = await asyncio.to_thread(CliRunner().invoke, cli.app, ["health", "register-fetch-task"])
    assert result.exit_code == 2
    assert "Asia/Shanghai" in result.output
