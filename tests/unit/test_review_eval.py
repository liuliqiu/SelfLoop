"""Issue #44: replay evaluator hard gates, report fields, baseline and cost cap."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts import eval_review as script

from task_center.services import review_eval
from task_center.storage.db import Database


@pytest.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def test_replay_fixtures_cover_required_cases() -> None:
    cases = review_eval.load_cases()
    ids = {case["id"] for case in cases}
    required = {
        "w52-scoped-rewrite",
        "w52-delete-span",
        "goal-and-standard",
        "first-turn-summary",
        "plan-vs-result",
        "gap-answer",
        "no-duplicate-next-focus",
        "source-sanitize",
        "prompt-injection-material",
        "ai-failure-fallback",
    }
    assert required <= ids
    for case in cases:
        for key in ("period", "philosophy", "digest", "initial_state", "turns", "expected"):
            assert key in case, (case["id"], key)
        assert isinstance(case["rubric"], dict)
        assert set(case["rubric"]) >= set(review_eval.QUALITY_DIMENSIONS)


def test_replay_all_hard_gates_pass_and_quality_scores() -> None:
    report = review_eval.run_eval(mode="replay")
    assert report["mode"] == "replay"
    assert report["cases_total"] == 10
    assert report["cases_passed"] == 10
    assert report["hard_gates_all_passed"] is True
    for gate in review_eval.HARD_GATES:
        info = report["hard_gates"][gate]
        assert info["rate"] == 1.0, (gate, info)
    for dim in review_eval.QUALITY_DIMENSIONS:
        mean = report["quality"][dim]["mean"]
        assert mean is not None and mean >= 4.0, dim
    assert report["quality"]["fact_fidelity"]["mean"] >= 4.5
    assert report["quality"]["instruction_following"]["mean"] >= 4.5
    assert report["cost_usd"] == 0.0
    assert report["retries"] >= 1  # unauthorized scope and invalid sources retried once
    # Each case has gates, scores with rationale, and expected scope checks.
    by_id = {case["id"]: case for case in report["cases"]}
    assert by_id["w52-scoped-rewrite"]["changed_titles"] == [["目标回顾", "下周期重点"]]
    assert by_id["w52-scoped-rewrite"]["retries"] == 1
    assert by_id["w52-delete-span"]["changed_titles"] == [["反思与收获"]]
    assert by_id["ai-failure-fallback"]["changed_titles"] == [[]]
    assert by_id["source-sanitize"]["retries"] == 1
    for case in report["cases"]:
        for _dim, value in case["scores"].items():
            assert 1.0 <= value["score"] <= 5.0
            assert value["rationale"]
    markdown = review_eval.render_report_markdown(report)
    for token in (
        "硬性门禁",
        "质量评分",
        "逐用例明细",
        "w52-scoped-rewrite",
        "与基线差异",
        "成本",
        "耗时",
    ):
        assert token in markdown, token


def test_baseline_write_compare_and_regression_detection(tmp_path: Path) -> None:
    report = review_eval.run_eval(mode="replay")
    baseline = review_eval.build_baseline(report)
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")
    loaded = review_eval.load_baseline(path)
    assert loaded is not None and loaded["schema"] == review_eval.BASELINE_SCHEMA
    compared = review_eval.compare_baseline(report, loaded)
    assert compared["passed"] is True
    assert compared["regressions"] == []
    assert compared["gates"]["edit_scope"]["delta"] == 0.0

    # Quality drop > 0.3 is flagged as regression.
    degraded_baseline = json.loads(json.dumps(loaded))
    degraded_baseline["quality"]["first_person_naturalness"]["mean"] = 5.0
    degraded = review_eval.compare_baseline(report, degraded_baseline)
    assert degraded["passed"] is False
    assert any("first_person_naturalness" in item for item in degraded["regressions"])

    # Case that passed in baseline now failing is flagged.
    report_fail = review_eval.run_eval(mode="replay")
    for case in report_fail["cases"]:
        if case["id"] == "gap-answer":
            case["passed"] = False
            case["hard_gates_all_passed"] = False
            case["gates"]["edit_scope"] = {
                "passed": False,
                "violations": ["越权"],
            }
    report_fail["cases_passed"] = 9
    report_fail["hard_gates"]["edit_scope"]["passed"] = 9
    report_fail["hard_gates"]["edit_scope"]["rate"] = 0.9
    report_fail["hard_gates_all_passed"] = False
    fail_compare = review_eval.compare_baseline(report_fail, loaded)
    assert fail_compare["passed"] is False
    assert any("gap-answer" in item for item in fail_compare["regressions"])
    assert any("edit_scope" in item for item in fail_compare["regressions"])


def test_replay_report_files_and_baseline_cli(tmp_path: Path) -> None:
    cases_dir = review_eval.DEFAULT_CASES_DIR
    baseline_path = Path("tests/fixtures/review_eval/baseline.json")
    output = tmp_path / "report.md"
    code = script.main(
        [
            "--mode",
            "replay",
            "--cases-dir",
            str(cases_dir),
            "--baseline",
            str(baseline_path),
            "--output",
            str(output),
        ]
    )
    assert code == 0
    assert output.is_file()
    markdown = output.read_text(encoding="utf-8")
    assert "硬性门禁" in markdown and "与基线差异" in markdown
    data = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
    assert data["hard_gates_all_passed"] is True
    assert data["baseline"]["passed"] is True
    assert data["baseline"]["gates"]["edit_scope"]["delta"] == 0.0
    # Committed replay baseline exists and matches the current replay run.
    committed = review_eval.load_baseline(baseline_path)
    assert committed is not None
    assert committed["schema"] == review_eval.BASELINE_SCHEMA
    assert committed["cases_total"] == 10
    assert committed["hard_gates_all_passed"] is True


def test_live_mode_without_gateway_records_not_executed_and_respects_max_cost() -> None:
    import asyncio

    report = asyncio.run(
        review_eval.run_eval_live(
            gateway=None,
            max_cost=0.01,
            baseline=review_eval.load_baseline(),
        )
    )
    assert report["mode"] == "live"
    assert report["live_executed"] is False
    assert report["cases_total"] == 0
    assert "未配置" in report["skipped_reason"]
    # No fabricated live scores.
    assert all(value["mean"] is None for value in report["quality"].values())
    assert report["baseline"] is not None
    markdown = review_eval.render_report_markdown(report)
    assert "live 执行：未执行" in markdown
    assert "不编造 live 分数" in markdown

    # Max-cost cap is carried and validated by exit code helper.
    capped = dict(report)
    capped["max_cost"] = 0.01
    capped["live_executed"] = True
    capped["cost_usd"] = 0.02
    assert review_eval.report_exit_code(capped) == 1
    capped["cost_usd"] = 0.005
    capped["hard_gates_all_passed"] = True
    capped["baseline"] = {"passed": True}
    assert review_eval.report_exit_code(capped) == 0


def test_export_baseline_helper_and_eval_exports() -> None:
    report = review_eval.run_eval(mode="replay")
    baseline = review_eval.build_baseline(report)
    assert baseline["cases"]["w52-scoped-rewrite"]["passed"] is True
    assert baseline["hard_gates"]["stability"]["rate"] == 1.0
    with pytest.raises(ValueError):
        review_eval.run_eval(mode="unknown")


async def test_export_week_dry_run_local_and_never_touches_summary(database) -> None:
    """Exporting a real period to local var/review-eval does not change summaries."""
    from task_center.services import access, periods, planner, review_chat, reviews

    admin = await access.ensure_default_admin(database)
    await periods.ensure_period(database, "week", "2026-W52", actor=admin)
    row = await periods.get_period_by_key(database, "week", "2026-W52", actor=admin)
    period = periods.period_dict(row)
    await planner.create_entry(
        database,
        entry_date="2026-12-22",
        tag="work",
        start_time=None,
        end_time=None,
        content="完成接口联调",
        actor=admin,
    )
    await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    await review_chat.send_message(
        database, period["id"], "我实际也补了测试", gateway=None, config=None, actor=admin
    )
    summary_markdown = "## 反思与收获\n\n已保存的静态总结不应被修改。\n"
    await reviews.save_summary(database, period["id"], summary_markdown, actor=admin)
    exported = await review_eval.export_week(
        database, week="2026-W52", owner_id=admin.id, actor=admin
    )
    assert exported["exported"]["week"] == "2026-W52"
    assert exported["exported"]["summary_markdown_included"] is True
    assert exported["period"]["key"] == "2026-W52"
    assert exported["turns"]
    # Export is read-only: saved summary and process state untouched.
    summary = await reviews.get_review_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert summary is not None and summary["markdown"] == summary_markdown
    # Exporting an unknown week fails clearly.
    try:
        await review_eval.export_week(database, week="2099-W01", owner_id=admin.id, actor=admin)
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "周期不存在" in str(exc)
