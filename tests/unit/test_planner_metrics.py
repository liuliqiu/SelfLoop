from __future__ import annotations

from datetime import date

from task_center.services import planner_metrics
from task_center.storage.models import PlannerEntry
from task_center.weekutil import week_label


def _entry(entry_date: str, tag: str, content: str) -> PlannerEntry:
    return PlannerEntry(
        id=f"pe_{entry_date}_{tag}",
        owner_id="u_test",
        actor_id="u_test",
        entry_date=entry_date,
        tag=tag,
        start_time=None,
        end_time=None,
        content=content,
        created_at="x",
        updated_at="x",
    )


def _w49_entries() -> list[PlannerEntry]:
    return [
        _entry(
            "2026-11-30",
            "work",
            "今日工作\r\n"
            "1. AI助理：跨会话用户画像记忆\r\n"
            "2. AI助理：修复读写分离导致的 卡片不显示的bug。\r\n"
            "3. AI助理：修复团队日程查询识别的bug\r\n"
            "\r\n明日计划\r\n"
            "1. AI助理：卡片消息增加「做了些啥、为什么做」说明",
        ),
        _entry(
            "2026-12-01",
            "work",
            "今日工作\r\n"
            "1. AI助理：卡片消息增加「做了些啥、为什么做」说明\r\n"
            "2. AI助理：修复部分情况下切换任务和修改字段失败的bug",
        ),
        _entry("2026-12-01", "life/运动", "6分配跑3公里，加慢跑一共5.7公里。"),
        _entry(
            "2026-12-02",
            "work",
            "今日工作\r\n"
            "1. AI助理：添加workspace，管理会话中的任务指代，提高任务指代的准确性。\r\n"
            "2. 知识库：测试环境部署准备\r\n"
            "3. 知识库：聊天记录预处理和导入",
        ),
        _entry(
            "2026-12-03",
            "work",
            "今日工作\r\n"
            "1. AI助理：测试AI助理的任务指代和用户画像\r\n"
            "2. AI助理：开发多任务并发处理和自动保存\r\n"
            "3. 知识库：数据导入测试环境",
        ),
        _entry("2026-12-03", "life/运动", "轻度核心力量锻炼，轻度上肢力量锻炼。"),
        _entry(
            "2026-12-04",
            "work",
            "今日工作\r\n"
            "1. AI助理：测试优化多任务并发处理和自动保存功能\r\n"
            "2. AI助理：实现 ReAct 架构下的测评。",
        ),
        _entry("2026-12-04", "life/运动", "730慢跑4.6公里，其中430跑400米"),
        _entry(
            "2026-12-05",
            "work",
            "今日工作\r\n"
            "1. AI助理：实现 ReAct架构\r\n"
            "2. AI助理：修复已有审阅时是上报状态错误的bug 和 修复工作类型没有提示的问题。\r\n"
            "3. AI助理：实现回复的执行 tasks 摘要 。",
        ),
        _entry("2026-12-06", "life/运动", "730起，每公里快5秒，跑13公里，630结束，时间91分钟。"),
        _entry("2026-12-06", "life/运动", "轻度下肢力量锻炼"),
    ]


def test_machine_run_block_wins_over_owner_distances() -> None:
    block = (
        "<!-- garmin:run -->\n"
        "跑步 5.71 km · 配速 6'21\" · 心率 168\n"
        "触地平衡 50.3%（左 50.3 / 右 49.7） · 触地时间 262ms\n"
        "<!-- /garmin:run -->"
    )
    entries = [
        _entry("2026-12-01", "life/运动", "6分配跑3公里，加慢跑一共5.7公里。\n\n" + block),
        _entry(
            "2026-12-04",
            "life/运动",
            "730慢跑4.6公里，其中430跑400米\n\n"
            "<!-- garmin:run -->\n"
            "跑步 4.61 km · 配速 7'16\" · 心率 156\n"
            "<!-- /garmin:run -->",
        ),
        _entry(
            "2026-12-06",
            "life/运动",
            "730起，每公里快5秒，跑13公里，630结束，时间91分钟。\n\n"
            "<!-- garmin:run -->\n"
            "跑步 13.14 km · 配速 6'59\" · 心率 162\n"
            "<!-- /garmin:run -->",
        ),
        _entry("2026-12-06", "life/运动", "轻度下肢力量锻炼"),
    ]
    metrics = planner_metrics.collect_week_metrics(entries)
    assert metrics["run_km"] == 23.46
    assert metrics["run_count"] == 3
    assert metrics["strength_count"] == 1


def test_machine_run_block_counts_each_run_line() -> None:
    content = (
        "主人写的两次跑步\n\n"
        "<!-- garmin:run -->\n"
        "18:00 跑步 2.00 km · 配速 5'00\" · 心率 150\n"
        "20:30 跑步 3.50 km · 配速 5'30\" · 心率 155\n"
        "<!-- /garmin:run -->"
    )
    metrics = planner_metrics.collect_week_metrics([_entry("2026-12-07", "life/运动", content)])
    assert metrics["run_km"] == 5.5
    assert metrics["run_count"] == 2


def test_machine_run_block_is_ignored_by_body_verification() -> None:
    content = (
        "## 本周数据\n\n"
        "- 跑步里程: 23.46 km\n"
        "- 跑步次数: 3 次\n\n"
        "### 运动\n\n"
        "12-06 跑13公里\n\n"
        "<!-- garmin:run -->\n"
        "跑步 13.14 km · 配速 6'59\" · 心率 162\n"
        "<!-- /garmin:run -->\n"
    )
    assert planner_metrics.verify_metrics({"run_km": 23.46, "run_count": 3}, content) == []
    body = planner_metrics.extract_body_metrics(content)
    assert body["run_km"] == [(23.46, False)]
    assert body["run_count"] == [(3.0, False)]


def test_machine_run_block_does_not_change_work_or_strength() -> None:
    entries = [
        _entry("2026-12-01", "work", "今日工作\n1. 实现 A\n2. 修复 B"),
        _entry(
            "2026-12-01",
            "life/运动",
            "6分配跑3公里\n\n"
            "<!-- garmin:run -->\n"
            "跑步 5.71 km · 配速 6'21\" · 心率 168\n"
            "<!-- /garmin:run -->\n\n"
            "腿部力量2次",
        ),
    ]
    metrics = planner_metrics.collect_week_metrics(entries)
    assert metrics["run_km"] == 5.71
    assert metrics["run_count"] == 1
    assert metrics["strength_count"] == 2
    assert metrics["work_days"] == 1
    assert metrics["work_items"] == {
        "new_requirement": 1,
        "bug_fix": 1,
        "architecture": 0,
        "other": 0,
    }


def test_collect_w49_metrics_matches_cards() -> None:
    metrics = planner_metrics.collect_week_metrics(
        _w49_entries(),
        weight_kg=80.34,
        previous_weight_kg=80.71,
        commute_km=860,
    )
    assert metrics["run_km"] == 23.3
    assert metrics["run_count"] == 3
    assert metrics["strength_count"] == 3
    assert metrics["work_days"] == 6
    assert metrics["weight_delta_kg"] == -0.37
    assert metrics["work_items"] == {
        "new_requirement": 7,
        "bug_fix": 4,
        "architecture": 3,
        "other": 2,
    }


def test_render_week_data_section_is_fixed_format() -> None:
    metrics = planner_metrics.collect_week_metrics(
        _w49_entries(),
        weight_kg=80.34,
        previous_weight_kg=80.71,
        commute_km=860,
    )
    lines = planner_metrics.render_week_data_section(metrics)
    assert lines[0] == "## 本周数据"
    assert "- 体重: 80.34 kg" in lines
    assert "- 体重较上周: -0.37 kg" in lines
    assert "- 跑步里程: 23.3 km" in lines
    assert "- 跑步次数: 3 次" in lines
    assert "- 力量锻炼次数: 3 次" in lines
    assert "- 上班行程: 860 km" in lines
    assert "- 工作天数: 6 天" in lines
    assert "- 工作项-新需求: 7 项" in lines
    assert "- 工作项-缺陷修复: 4 项" in lines
    assert "- 工作项-架构调整: 3 项" in lines
    assert "- 工作项-其他: 2 项" in lines


def test_render_missing_values_uses_unrecorded() -> None:
    metrics = planner_metrics.collect_week_metrics([])
    lines = planner_metrics.render_week_data_section(metrics)
    assert "- 体重: 未记录" in lines
    assert "- 体重较上周: 未记录" in lines
    assert "- 跑步里程: 未记录" in lines
    assert "- 力量锻炼次数: 未记录" in lines
    assert "- 工作天数: 未记录" in lines
    assert "- 工作项-新需求: 未记录" in lines


def test_total_distance_cue_wins_over_partial_distances() -> None:
    metrics = planner_metrics.collect_week_metrics(
        [_entry("2026-12-01", "life/运动", "6分配跑3公里，加慢跑一共5.7公里。")]
    )
    assert metrics["run_km"] == 5.7
    assert metrics["run_count"] == 1


def test_explicit_run_and_strength_counts_are_honoured() -> None:
    content = "跑步两次、5公里慢跑、9公里慢跑\n腿部力量2次、核心力量1次、上肢力量1次"
    metrics = planner_metrics.collect_week_metrics([_entry("2026-11-02", "life/运动", content)])
    assert metrics["run_km"] == 14
    assert metrics["run_count"] == 2
    assert metrics["strength_count"] == 4


def test_legacy_sport_sections_are_parsed() -> None:
    cases = [
        (
            "## 运动\n跑步两次、5公里慢跑、9公里慢跑\n"
            "腿部力量2次、核心力量1次、上肢力量1次\n\n## 开发\n个人项目",
            14,
            2,
            4,
        ),
        (
            "## 运动\n跑步两次，5.6公里慢跑，6.4公里慢加速跑\n两次腿部力量锻炼\n",
            12,
            2,
            2,
        ),
        (
            "## 运动\n跑步3次，5.6公里慢跑、3公里快跑、12公里慢跑\n"
            "一次腿部力量、一次上肢力量、一次核心力量\n",
            20.6,
            3,
            3,
        ),
        (
            "## 运动\n跑步两次，6公里快跑最后失败，5公里慢跑，周日搬家放弃慢跑\n一次腿部力量锻炼\n",
            11,
            2,
            1,
        ),
    ]
    for content, run_km, run_count, strength in cases:
        parsed = planner_metrics.parse_summary_metrics(content)
        assert parsed["run_km"] == run_km
        assert parsed["run_count"] == run_count
        assert parsed["strength_count"] == strength


def test_legacy_sport_contradiction_returns_unrecorded() -> None:
    content = (
        "### 运动（共 5 次，约 19.3 公里跑步 + 3 次力量）\n\n"
        "| 日期 | 内容 |\n"
        "| 12-01 | 含 6 分配跑 3 公里，加慢跑共 5.7 公里 |\n"
        "| 12-04 | 730 慢跑 4.6 公里 |\n"
        "| 12-06 | 13 公里 |\n"
        "| 12-03 | 轻度核心 + 轻度上肢力量 |\n"
        "| 12-06 | 轻度下肢力量 |\n"
    )
    parsed = planner_metrics.parse_summary_metrics(content)
    assert parsed["run_km"] is None
    assert parsed["run_count"] is None
    assert parsed["strength_count"] is None


def test_fixed_section_sport_values_are_parsed() -> None:
    content = "## 本周数据\n\n- 跑步里程: 23.3 km\n- 跑步次数: 3 次\n- 力量锻炼次数: 3 次\n"
    parsed = planner_metrics.parse_summary_metrics(content)
    assert parsed["run_km"] == 23.3
    assert parsed["run_count"] == 3
    assert parsed["strength_count"] == 3


def test_cards_override_legacy_run_fallbacks() -> None:
    metrics = planner_metrics.collect_week_metrics(
        [_entry("2026-12-01", "life/运动", "6分配跑3公里，加慢跑一共5.7公里。")],
        fallback_run_km=14,
        fallback_run_count=2,
    )
    assert metrics["run_km"] == 5.7
    assert metrics["run_count"] == 1
    assert metrics["strength_count"] == 0


def test_run_only_cards_fall_back_to_legacy_strength() -> None:
    entries = [_entry("2026-11-27", "life/运动", "跑步 6.08 km · 配速 6'33\"")]
    metrics = planner_metrics.collect_week_metrics(
        entries,
        fallback_strength_count=2,
        legacy_strength_count=2,
    )
    assert metrics["strength_count"] == 2


def test_legacy_strength_wins_when_key_line_is_zero() -> None:
    entries = [_entry("2026-11-27", "life/运动", "跑步 6.08 km · 配速 6'33\"")]
    metrics = planner_metrics.collect_week_metrics(
        entries,
        fallback_strength_count=0,
        legacy_strength_count=3,
    )
    assert metrics["strength_count"] == 3


def test_card_strength_is_not_stacked_with_legacy_fallback() -> None:
    entries = [
        _entry("2026-12-03", "life/运动", "轻度核心力量锻炼，轻度上肢力量锻炼。"),
        _entry("2026-12-06", "life/运动", "轻度下肢力量锻炼"),
    ]
    metrics = planner_metrics.collect_week_metrics(
        entries,
        fallback_strength_count=4,
        legacy_strength_count=4,
    )
    assert metrics["strength_count"] == 3


def test_legacy_strength_is_read_only_from_sport_sections() -> None:
    content = (
        "## 本周数据\n\n"
        "- 力量锻炼次数: 0 次\n\n"
        "## 运动\n"
        "跑步两次，5.6公里慢跑，6.4公里慢加速跑\n"
        "两次腿部力量锻炼\n"
    )
    assert planner_metrics.parse_legacy_strength(content) == 2
    assert planner_metrics.parse_legacy_strength("## 本周数据\n\n- 力量锻炼次数: 3 次\n") is None


def test_collect_from_manual_passes_legacy_strength() -> None:
    entries = [_entry("2026-11-27", "life/运动", "跑步 6.08 km · 配速 6'33\"")]
    metrics = planner_metrics.collect_week_metrics_from_manual(
        entries,
        {"fallback_strength_count": 0, "legacy_strength_count": 1},
    )
    assert metrics["strength_count"] == 1


def _verify_metrics() -> dict[str, float | int]:
    return {
        "weight_kg": 80.34,
        "run_km": 23.3,
        "run_count": 3,
        "strength_count": 3,
        "commute_km": 860,
        "work_days": 6,
    }


def test_verify_reports_w49_run_distance_conflict() -> None:
    content = (
        "### 运动（共 5 次，约 19.3 公里跑步 + 3 次力量）\n\n"
        "| 12-01 周二 | 含 6 分配跑 3 公里，加慢跑共 5.7 公里 |\n"
        "| 12-03 周四 | 轻度核心 + 轻度上肢力量 |\n"
        "| 12-04 周五 | 730 慢跑 4.6 公里 |\n"
        "| 12-06 周日 | 13 公里 |\n"
        "| 12-06 周日 | 轻度下肢力量 |\n\n"
        "## 本周概览\n\n"
        "| 工作日 | 6 天 |\n"
        "| 运动 | 跑步 3 次 ≈ 19.3 km，力量 3 次 |\n"
        "| 体重 | 80.34 kg |\n"
        "| 行程 | 860公里 |\n"
    )
    conflicts = planner_metrics.verify_metrics(_verify_metrics(), content)
    assert [item["line"] for item in conflicts] == [
        "- 待核对: 跑步里程 正文 19.3 km vs 卡片 23.3 km"
    ]


def test_verify_skips_component_only_sport_body() -> None:
    content = (
        "## 运动\n"
        "跑步两次、5公里慢跑、9公里慢跑\n"
        "腿部力量2次、核心力量1次、上肢力量1次\n"
        "| 12-03 | 腿部力量2次 |\n"
        "体重 80.44kg\n上班行程 704 公里\n"
    )
    metrics: dict[str, float | int | None] = {
        "weight_kg": 80.44,
        "run_km": 14,
        "run_count": 2,
        "strength_count": 4,
        "commute_km": 704,
        "work_days": None,
    }
    assert planner_metrics.verify_metrics(metrics, content) == []


def test_verify_applies_approx_tolerance() -> None:
    metrics = _verify_metrics()
    within = "| 运动 | 跑步 3 次 ≈ 23 km，力量 3 次 |"
    assert planner_metrics.verify_metrics(metrics, within) == []
    outside = "| 运动 | 跑步 3 次 ≈ 19 km，力量 3 次 |"
    assert [item["metric"] for item in planner_metrics.verify_metrics(metrics, outside)] == [
        "run_km"
    ]


def test_verify_accepts_fixed_section_values() -> None:
    content = (
        "## 本周数据\n\n"
        "- 体重: 80.34 kg\n"
        "- 跑步里程: 23.3 km\n"
        "- 跑步次数: 3 次\n"
        "- 力量锻炼次数: 3 次\n"
        "- 上班行程: 860 km\n"
        "- 工作天数: 6 天\n"
    )
    assert planner_metrics.verify_metrics(_verify_metrics(), content) == []


def test_verify_skips_missing_body_values() -> None:
    assert planner_metrics.verify_metrics(_verify_metrics(), "") == []
    assert planner_metrics.verify_metrics(_verify_metrics(), "## 工作\n\n完成内容") == []


def test_verify_reports_weight_and_work_days_conflicts() -> None:
    content = "体重 80.10 kg\n工作日 5 天"
    conflicts = planner_metrics.verify_metrics(_verify_metrics(), content)
    lines = [item["line"] for item in conflicts]
    assert "- 待核对: 体重 正文 80.1 kg vs 脚本 80.34 kg" in lines
    assert "- 待核对: 工作天数 正文 5 天 vs 卡片 6 天" in lines


def test_legacy_summary_metrics_are_parsed() -> None:
    content = "## 其他\n\n上班行程 704 公里\n体重 80.44kg\n本周工作了 6天\n"
    parsed = planner_metrics.parse_summary_metrics(content)
    assert parsed["commute_km"] == 704
    assert parsed["weight_kg"] == 80.44
    assert parsed["work_days"] == 6


def test_legacy_table_metrics_and_fixed_section_are_parsed() -> None:
    legacy = "| 体重 | 80.34 kg |\n| 行程 | 860公里 |\n| 工作日 | 6 天 |"
    parsed = planner_metrics.parse_summary_metrics(legacy)
    assert parsed["weight_kg"] == 80.34
    assert parsed["commute_km"] == 860
    assert parsed["work_days"] == 6

    fixed = (
        "## 本周数据\n\n"
        "- 体重: 80.34 kg\n"
        "- 体重较上周: -0.37 kg\n"
        "- 上班行程: 860 km\n"
        "- 工作天数: 6 天\n"
    )
    parsed_fixed = planner_metrics.parse_summary_metrics(fixed)
    assert parsed_fixed["weight_kg"] == 80.34
    assert parsed_fixed["commute_km"] == 860
    assert parsed_fixed["work_days"] == 6


def test_work_days_uses_legacy_when_cards_were_removed() -> None:
    metrics = planner_metrics.collect_week_metrics([], legacy_work_days=6)
    assert metrics["work_days"] == 6
    assert "- 工作天数: 6 天" in planner_metrics.render_week_data_section(metrics)


def test_manual_workdays_override_cards_and_legacy() -> None:
    entries = [
        _entry("2026-12-01", "work", "今日工作\n1. 完成 A"),
        _entry("2026-12-02", "work", "今日工作\n1. 完成 B"),
    ]
    assert planner_metrics.collect_week_metrics(entries)["work_days"] == 2
    assert planner_metrics.collect_week_metrics(entries, manual_work_days=5)["work_days"] == 5
    assert planner_metrics.collect_week_metrics([], legacy_work_days=6)["work_days"] == 6
    manual = planner_metrics.collect_week_metrics_from_manual(entries, {"manual_work_days": 5})
    assert manual["work_days"] == 5


def test_parse_optional_int_metric_validation() -> None:
    assert (
        planner_metrics.parse_optional_int_metric("5", field="工作天数", minimum=0, maximum=7) == 5
    )
    assert (
        planner_metrics.parse_optional_int_metric("", field="工作天数", minimum=0, maximum=7)
        is None
    )


def test_parse_optional_metric_validation() -> None:
    assert planner_metrics.parse_optional_metric("80.344", field="体重", maximum=500) == 80.34
    assert planner_metrics.parse_optional_metric("", field="体重", maximum=500) is None


def test_week_label_is_stable() -> None:
    assert week_label(date(2026, 11, 30)) == "2026-W49"
