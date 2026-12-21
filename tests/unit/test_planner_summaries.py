from __future__ import annotations

import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from task_center.ai import AiError
from task_center.errors import AppError, ValidationError
from task_center.services import planner, planner_metrics, planner_summaries
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _now() -> datetime:
    return datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


class FakeAI:
    model = "fake-model"

    def __init__(self, content: str | None = None, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.prompts: list[str] = []

    async def summarize(self, *, system: str, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.content or ""


async def _seed_week(database, start: date, *, tag: str = "work/项目A") -> None:
    await planner.create_entry(
        database,
        entry_date=start.isoformat(),
        tag=tag,
        start_time="09:00",
        end_time="10:00",
        content=f"{start.isoformat()} 的任务",
    )


async def _weekly_summaries(database, config, starts: list[date]) -> list[str]:
    ids: list[str] = []
    for start in starts:
        await _seed_week(database, start)
        summary = await planner_summaries.generate_weekly_summary(
            database, config, start, force=True
        )
        ids.append(str(summary["id"]))
    return ids


async def test_weekly_generation_and_auto(database, config) -> None:
    start = date(2026, 11, 23)
    await _seed_week(database, start)
    summary = await planner_summaries.generate_weekly_summary(database, config, start)
    assert summary["period_kind"] == "week"
    assert summary["period_start"] == "2026-11-23"
    assert summary["period_end"] == "2026-11-29"
    assert "## 工作" in summary["content"]
    assert "### 项目A" in summary["content"]
    assert (await planner_summaries.generate_weekly_summary(database, config, start))[
        "id"
    ] == summary["id"]

    ensured = await planner_summaries.ensure_previous_week_summary(database, config, now=_now())
    assert ensured is not None
    assert ensured["id"] == summary["id"]
    assert (
        await planner_summaries.ensure_previous_week_summary(database, config, now=_now()) is None
    )
    assert await planner_summaries._get_meta(database, "auto_week") == "2026-W48"


async def test_weekly_summary_includes_fixed_week_data(database, config) -> None:
    start = date(2026, 11, 30)
    await planner.create_entry(
        database,
        entry_date="2026-11-30",
        tag="work",
        start_time=None,
        end_time=None,
        content="今日工作\n1. AI助理：实现新功能\n2. AI助理：修复一个 bug",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-01",
        tag="work",
        start_time=None,
        end_time=None,
        content="今日工作\n1. AI助理：添加一个需求",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-01",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content="6分配跑3公里，加慢跑一共5.7公里。",
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-03",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content="轻度核心力量锻炼，轻度上肢力量锻炼。",
    )
    await planner_metrics.save_week_metrics(database, "2026-W48", weight_kg=80.71, commute_km=806)
    await planner_metrics.save_week_metrics(database, "2026-W49", weight_kg=80.34, commute_km=860)

    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    content = summary["content"]
    assert "## 本周数据" in content
    assert "- 体重: 80.34 kg" in content
    assert "- 体重较上周: -0.37 kg" in content
    assert "- 跑步里程: 5.7 km" in content
    assert "- 跑步次数: 1 次" in content
    assert "- 力量锻炼次数: 2 次" in content
    assert "- 上班行程: 860 km" in content
    assert "- 工作天数: 2 天" in content
    assert "- 工作项-新需求: 2 项" in content
    assert "- 工作项-缺陷修复: 1 项" in content


async def test_weekly_regeneration_reads_legacy_manual_metrics(database, config) -> None:
    start = date(2026, 11, 30)
    await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content="## 工作\n\n本周工作了 6天\n\n体重 80.34kg\n\n上班行程860公里",
    )
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    assert "- 体重: 80.34 kg" in summary["content"]
    assert "- 上班行程: 860 km" in summary["content"]
    assert "- 工作天数: 6 天" in summary["content"]
    assert "- 体重较上周: 未记录" in summary["content"]


async def test_weekly_regeneration_backfills_legacy_sport_section(database, config) -> None:
    start = date(2026, 11, 2)
    await planner_summaries.create_standalone_summary(
        database,
        title="2026-W45 周总结",
        period_start="2026-11-02",
        period_end="2026-11-08",
        content=("## 运动\n跑步两次、5公里慢跑、9公里慢跑\n腿部力量2次、核心力量1次、上肢力量1次"),
    )
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    assert "- 跑步里程: 14 km" in summary["content"]
    assert "- 跑步次数: 2 次" in summary["content"]
    assert "- 力量锻炼次数: 4 次" in summary["content"]


async def test_run_only_cards_do_not_zero_legacy_strength(database, config) -> None:
    start = date(2026, 11, 2)
    await planner_summaries.create_standalone_summary(
        database,
        title="2026-W45 周总结",
        period_start="2026-11-02",
        period_end="2026-11-08",
        content=("## 运动\n跑步两次、5公里慢跑、9公里慢跑\n腿部力量2次、核心力量1次、上肢力量1次"),
    )
    await planner.create_entry(
        database,
        entry_date="2026-11-04",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content=(
            "<!-- garmin:run -->\n跑步 5.23 km · 配速 7'07\" · 心率 163\n<!-- /garmin:run -->"
        ),
    )
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    assert "- 跑步里程: 5.23 km" in summary["content"]
    assert "- 力量锻炼次数: 4 次" in summary["content"]


async def test_manual_workdays_override_used_in_generation(database, config) -> None:
    start = date(2026, 11, 30)
    await planner.create_entry(
        database,
        entry_date="2026-11-30",
        tag="work",
        start_time=None,
        end_time=None,
        content="今日工作\n1. 完成 A",
    )
    await planner_metrics.save_week_metrics(
        database, "2026-W49", weight_kg=None, commute_km=None, workdays=5
    )
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    assert "- 工作天数: 5 天" in summary["content"]


async def test_metrics_set_cli_backfills_workdays(database, config, monkeypatch) -> None:
    from typer.testing import CliRunner

    import task_center.cli.main as cli

    await planner_metrics.save_week_metrics(database, "2026-W45", weight_kg=80.44, commute_km=704)
    monkeypatch.setattr(cli, "load_config", lambda: config)
    result = await asyncio.to_thread(
        CliRunner().invoke,
        cli.app,
        ["metrics", "set", "--week", "2026-W45", "--workdays", "5"],
    )
    assert result.exit_code == 0, result.output
    assert "workdays=5" in result.output
    metrics = await planner_metrics.get_week_metrics(database, "2026-W45")
    assert metrics["workdays"] == 5
    assert metrics["weight_kg"] == 80.44
    assert metrics["commute_km"] == 704


async def test_weekly_generation_reports_body_conflict(database, config) -> None:
    start = date(2026, 11, 30)
    for entry_date, content in (
        ("2026-12-01", "6分配跑3公里，加慢跑一共5.7公里。"),
        ("2026-12-04", "730慢跑4.6公里，其中430跑400米"),
        ("2026-12-06", "730起，每公里快5秒，跑13公里，630结束，时间91分钟。"),
    ):
        await planner.create_entry(
            database,
            entry_date=entry_date,
            tag="life/运动",
            start_time=None,
            end_time=None,
            content=content,
        )
    await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content="## 运动\n跑步 3 次，约 19.3 公里",
    )
    summary = await planner_summaries.generate_weekly_summary(database, config, start, force=True)
    assert "- 待核对: 跑步里程 正文 19.3 km vs 卡片 23.3 km" in summary["content"]


async def test_verify_weekly_summary_is_read_only(database, config) -> None:
    start = date(2026, 11, 30)
    created = await planner_summaries.create_standalone_summary(
        database,
        title="2026-W49 周总结",
        period_start="2026-11-30",
        period_end="2026-12-06",
        content="## 工作\n\n体重 80.34 kg",
    )
    await planner_metrics.save_week_metrics(database, "2026-W49", weight_kg=80.71, commute_km=860)
    report = await planner_summaries.verify_weekly_summary(database, start)
    assert report["has_summary"] is True
    assert "- 待核对: 体重 正文 80.34 kg vs 脚本 80.71 kg" in [
        item["line"] for item in report["conflicts"]
    ]
    fresh = await planner_summaries.get_summary(database, str(created["id"]))
    assert fresh.content == "## 工作\n\n体重 80.34 kg"
    assert fresh.edited_at == created["edited_at"]


async def test_auto_does_not_resurrect_deleted_summary(database, config) -> None:
    start = date(2026, 11, 23)
    await _seed_week(database, start)
    summary = await planner_summaries.ensure_previous_week_summary(database, config, now=_now())
    assert summary is not None
    await planner_summaries.delete_summary(database, str(summary["id"]))
    assert (
        await planner_summaries.ensure_previous_week_summary(database, config, now=_now()) is None
    )
    roots = await planner_summaries.list_root_summaries(database)
    assert all(item["id"] != summary["id"] for item in roots)


async def test_auto_skips_empty_week(database, config) -> None:
    assert (
        await planner_summaries.ensure_previous_week_summary(database, config, now=_now()) is None
    )
    assert await planner_summaries._get_meta(database, "auto_week") is None


async def test_parent_creation_falls_back_to_rules(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    plan = await planner_summaries.parent_plan(database, config, ids[0], now=_now())
    assert plan["errors"] == []
    assert plan["preview"] is not None
    assert plan["preview"]["period_kind"] == "month"
    assert plan["preview"]["period_start"] == "2026-11-02"
    assert plan["preview"]["period_end"] == "2026-11-29"
    assert len(plan["selected"]) == 4
    assert plan["ai_enabled"] is False

    parent = await planner_summaries.create_parent_summary(
        database,
        config,
        ids[0],
        start_id=ids[0],
        end_id=ids[-1],
        ai=None,
        now=_now(),
    )
    assert parent["period_kind"] == "month"
    assert parent["meta"]["generation"] == "rules"
    assert parent["meta"]["ai_status"] == "disabled"
    assert "## 工作" in parent["content"]
    roots = await planner_summaries.list_root_summaries(database)
    assert [item["title"] for item in roots].count(parent["title"]) == 1
    children = await planner_summaries.list_children(database, parent["id"])
    assert len(children) == 4


async def test_parent_creation_uses_ai(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    ai = FakeAI("## 工作\n\n### 项目A\n\nAI 汇总内容。")
    parent = await planner_summaries.create_parent_summary(
        database,
        config,
        ids[0],
        start_id=ids[0],
        end_id=ids[-1],
        ai=ai,
        now=_now(),
    )
    assert parent["meta"]["generation"] == "ai"
    assert parent["meta"]["ai_status"] == "ok"
    assert parent["meta"]["ai_model"] == "fake-model"
    assert "AI 汇总内容" in parent["content"]
    assert ai.prompts and "2026-W45 周总结" in ai.prompts[0]


async def test_parent_creation_ai_failure_falls_back(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    ai = FakeAI(error=AiError("boom"))
    parent = await planner_summaries.create_parent_summary(
        database,
        config,
        ids[0],
        start_id=ids[0],
        end_id=ids[-1],
        ai=ai,
        now=_now(),
    )
    assert parent["meta"]["generation"] == "rules"
    assert parent["meta"]["ai_status"] == "failed"
    assert "boom" in parent["meta"]["ai_error"]
    assert "## 工作" in parent["content"]


async def test_parent_creation_rejects_gap_and_unended(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    await planner_summaries.create_parent_summary(
        database, config, ids[0], start_id=ids[0], end_id=ids[1], ai=None, now=_now()
    )
    with pytest.raises(ValidationError):
        await planner_summaries.create_parent_summary(
            database, config, ids[2], start_id=ids[0], end_id=ids[3], ai=None, now=_now()
        )

    current = date(2026, 11, 30)
    await _seed_week(database, current)
    current_summary = await planner_summaries.generate_weekly_summary(
        database, config, current, force=True
    )
    plan = await planner_summaries.parent_plan(
        database, config, str(current_summary["id"]), now=_now()
    )
    assert any("尚未结束" in item for item in plan["errors"])


async def test_parent_creation_requires_contiguous_range(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    with pytest.raises(ValidationError):
        await planner_summaries.create_parent_summary(
            database, config, ids[1], start_id=ids[1], end_id=ids[1], ai=None, now=_now()
        )
    with pytest.raises(ValidationError):
        await planner_summaries.create_parent_summary(
            database, config, ids[1], start_id=ids[2], end_id=ids[3], ai=None, now=_now()
        )


async def test_append_requires_ai_and_updates(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    parent = await planner_summaries.create_parent_summary(
        database, config, ids[0], start_id=ids[0], end_id=ids[-1], ai=None, now=_now()
    )
    child_start = date(2026, 10, 26)
    await _seed_week(database, child_start)
    child = await planner_summaries.generate_weekly_summary(database, config, child_start)
    plan = await planner_summaries.append_plan(database, config, str(child["id"]))
    assert plan["has_candidates"] is True
    assert any(item["id"] == parent["id"] for item in plan["candidates"])
    with pytest.raises(AppError) as excinfo:
        await planner_summaries.append_summary(
            database, config, str(child["id"]), parent_id=str(parent["id"]), ai=None
        )
    assert excinfo.value.code == "ai_unavailable"
    unchanged = await planner_summaries.get_summary(database, str(child["id"]))
    assert unchanged.parent_id is None

    ai = FakeAI("## 工作\n\n### 项目A\n\n合并后的内容。")
    merged = await planner_summaries.append_summary(
        database,
        config,
        str(child["id"]),
        parent_id=str(parent["id"]),
        ai=ai,
    )
    assert merged["period_start"] == "2026-10-26"
    assert merged["period_end"] == "2026-11-29"
    assert merged["period_kind"] == "month"
    assert "合并后的内容" in merged["content"]
    child_after = await planner_summaries.get_summary(database, str(child["id"]))
    assert child_after.parent_id == parent["id"]


async def test_append_ai_failure_does_not_change_data(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    parent = await planner_summaries.create_parent_summary(
        database, config, ids[0], start_id=ids[0], end_id=ids[-1], ai=None, now=_now()
    )
    child_start = date(2026, 10, 26)
    await _seed_week(database, child_start)
    child = await planner_summaries.generate_weekly_summary(database, config, child_start)
    before_parent = await planner_summaries.get_summary(database, str(parent["id"]))
    before_content = before_parent.content
    ai = FakeAI(error=AiError("boom"))
    with pytest.raises(AppError) as excinfo:
        await planner_summaries.append_summary(
            database,
            config,
            str(child["id"]),
            parent_id=str(parent["id"]),
            ai=ai,
        )
    assert excinfo.value.code == "ai_failed"
    after_parent = await planner_summaries.get_summary(database, str(parent["id"]))
    after_child = await planner_summaries.get_summary(database, str(child["id"]))
    assert after_parent.content == before_content
    assert after_parent.period_start == "2026-11-02"
    assert after_child.parent_id is None


async def test_delete_parent_unbinds_children(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    parent = await planner_summaries.create_parent_summary(
        database, config, ids[0], start_id=ids[0], end_id=ids[-1], ai=None, now=_now()
    )
    await planner_summaries.delete_summary(database, str(parent["id"]))
    roots = await planner_summaries.list_root_summaries(database)
    assert {item["id"] for item in roots} >= set(ids)


async def test_suggestions(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    suggestions = await planner_summaries.build_suggestions(database, config)
    assert len(suggestions) == 1
    assert suggestions[0]["level"] == "month"
    assert suggestions[0]["count"] == 4
    assert suggestions[0]["target_id"] == ids[0]
    await planner_summaries.create_parent_summary(
        database, config, ids[0], start_id=ids[0], end_id=ids[-1], ai=None, now=_now()
    )
    assert await planner_summaries.build_suggestions(database, config) == []


def test_clean_ai_body() -> None:
    assert planner_summaries.clean_ai_body("```markdown\n# H1\n\n## 工作\n\nok\n```") == (
        "## 工作\n\nok"
    )
    with pytest.raises(AiError):
        planner_summaries.clean_ai_body("没有标题")
    with pytest.raises(AiError):
        planner_summaries.clean_ai_body("")


def test_build_parent_content_groups_by_tag() -> None:
    children = [
        {
            "id": "a",
            "title": "2026-W45 周总结",
            "period_start": "2026-11-02",
            "period_end": "2026-11-08",
            "content": "# 标题\n\n## 工作\n\n### 项目A\n\n工作内容\n\n## 生活\n\n生活内容",
        },
        {
            "id": "b",
            "title": "2026-W46 周总结",
            "period_start": "2026-11-09",
            "period_end": "2026-11-15",
            "content": "# 标题\n\n## 工作\n\n更多工作",
        },
    ]
    content = planner_summaries.build_parent_content(
        "2026年11月总结", date(2026, 11, 2), date(2026, 11, 15), children
    )
    assert content.startswith("# 2026年11月总结")
    assert "## 工作" in content
    assert "## 生活" in content
    assert "### 2026-W45 周总结" in content
    assert "工作内容" in content


def test_build_parent_content_does_not_copy_week_data_section() -> None:
    children = [
        {
            "id": "a",
            "title": "2026-W45 周总结",
            "period_start": "2026-11-02",
            "period_end": "2026-11-08",
            "content": ("# 标题\n\n## 本周数据\n\n- 体重: 80.34 kg\n\n## 工作\n\n工作内容"),
        },
    ]
    content = planner_summaries.build_parent_content(
        "2026年11月总结", date(2026, 11, 2), date(2026, 11, 8), children
    )
    assert "本周数据" not in content
    assert "80.34 kg" not in content
    assert "工作内容" in content


async def test_append_skips_parent_with_overlapping_child(database, config) -> None:
    starts = [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)]
    ids = await _weekly_summaries(database, config, starts)
    parent = await planner_summaries.create_parent_summary(
        database, config, ids[0], start_id=ids[0], end_id=ids[-1], ai=None, now=_now()
    )
    overlapping = await planner_summaries.create_standalone_summary(
        database,
        title="重叠总结",
        period_start="2026-11-10",
        period_end="2026-11-17",
        content="## 工作\n\n重叠内容",
    )
    plan = await planner_summaries.append_plan(database, config, str(overlapping["id"]))
    assert all(item["id"] != parent["id"] for item in plan["candidates"])
    with pytest.raises(ValidationError):
        await planner_summaries.append_summary(
            database,
            config,
            str(overlapping["id"]),
            parent_id=str(parent["id"]),
            ai=FakeAI("## 工作\n\n不应写入"),
        )
    after = await planner_summaries.get_summary(database, str(overlapping["id"]))
    assert after.parent_id is None
