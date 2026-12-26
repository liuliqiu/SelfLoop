from __future__ import annotations

import json

import pytest
import pytest_asyncio

from task_center.services import access, auth, periods, review_chat, reviews, rollup
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


async def _actors(database):
    admin = await access.ensure_default_admin(database)
    existing = await auth.get_user_by_name(database, "bob")
    if existing is None:
        existing = await auth.get_user(
            database, (await auth.create_user(database, name="bob", password="pw-bob"))["id"]
        )
    bob = auth.auth_user(existing)
    return admin, bob


async def _save_week(database, actor, label: str, text: str) -> dict:
    period = await periods.ensure_period(database, "week", label, actor=actor)
    summary = await reviews.save_summary(
        database, period["id"], f"# {label} 总结\n\n{text}", actor=actor
    )
    return {"period": period, "review": summary}


async def test_week_to_month_default_cross_month_assignment(database) -> None:
    admin, _bob = await _actors(database)
    # 2026-W49 spans 2026-11-30 (Mon) .. 2026-12-06 (Sun): 1 day in Nov, 6 in Dec.
    week = await periods.ensure_period(database, "week", "2026-W49", actor=admin)
    assert (week["start_date"], week["end_date"]) == ("2026-11-30", "2026-12-06")
    nov = await periods.ensure_period(database, "month", "2026-11", actor=admin)
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)

    nov_plan = await rollup.rollup_plan(database, nov["id"], actor=admin)
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    nov_weeks = {item["key"] for item in nov_plan["children"]}
    dec_weeks = {item["key"] for item in dec_plan["children"]}
    # Default: week belongs to the month containing the majority of its days (December).
    assert "2026-W49" in dec_weeks
    assert "2026-W49" not in nov_weeks
    # Each week appears in exactly one parent month (no 50/50 split).
    assert nov_weeks.isdisjoint(dec_weeks)
    # November owns W45..W48; December owns W49..W53 (5 weeks, majority rule).
    assert nov_weeks == {"2026-W45", "2026-W46", "2026-W47", "2026-W48"}
    assert dec_weeks == {"2026-W49", "2026-W50", "2026-W51", "2026-W52", "2026-W53"}
    # Stored derived parent link follows the new default (2026-12).
    assert week["parent_key"] == "2026-12"

    # A cross-month week with 4 days in the Monday month and 3 in the next
    # (e.g. 2026-W53 Mon 2026-12-28 .. Sun 2027-01-03) also defaults to December.
    w53 = await periods.ensure_period(database, "week", "2026-W53", actor=admin)
    assert (w53["start_date"], w53["end_date"]) == ("2026-12-28", "2027-01-03")
    jan = await periods.ensure_period(database, "month", "2027-01", actor=admin)
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    jan_plan = await rollup.rollup_plan(database, jan["id"], actor=admin)
    assert "2026-W53" in {item["key"] for item in dec_plan["children"]}
    assert "2026-W53" not in {item["key"] for item in jan_plan["children"]}

    # Explicit decision: move W49 to the previous month (November); verify assignment only.
    before = await periods.get_period(database, week["id"], actor=admin)
    decision = await periods.set_boundary_decision(
        database,
        child_kind="week",
        child_key="2026-W49",
        decision="prev",
        note="按周一所在月归 11 月",
        actor=admin,
    )
    assert decision["parent_key"] == "2026-11"
    after = await periods.get_period(database, week["id"], actor=admin)
    assert (after.start_date, after.end_date) == (before.start_date, before.end_date)
    assert after.updated_at == before.updated_at
    assert after.parent_key == "2026-11"
    nov_plan = await rollup.rollup_plan(database, nov["id"], actor=admin)
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert "2026-W49" in {item["key"] for item in nov_plan["children"]}
    assert "2026-W49" not in {item["key"] for item in dec_plan["children"]}
    w49 = next(item for item in nov_plan["children"] if item["key"] == "2026-W49")
    assert w49["assignment"] == "decision"

    # Changing the decision to next moves it back to December; history is kept.
    updated = await periods.set_boundary_decision(
        database,
        child_kind="week",
        child_key="2026-W49",
        decision="next",
        actor=admin,
    )
    assert updated["parent_key"] == "2026-12"
    assert updated["history"] and updated["history"][0]["decision"] == "prev"
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert "2026-W49" in {item["key"] for item in dec_plan["children"]}
    assert (await periods.get_period(database, week["id"], actor=admin)).parent_key == "2026-12"

    # Resetting the decision returns to the majority-month default (December).
    assert (
        await periods.delete_boundary_decision(
            database, child_kind="week", child_key="2026-W49", actor=admin
        )
        is True
    )
    assert (await periods.get_period(database, week["id"], actor=admin)).parent_key == "2026-12"
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    w49 = next(item for item in dec_plan["children"] if item["key"] == "2026-W49")
    assert w49["assignment"] == "default"

    # W53: explicit next moves it to January; reset restores December default.
    assert (
        await periods.delete_boundary_decision(
            database, child_kind="week", child_key="2026-W53", actor=admin
        )
        is False
    )
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2026-W53", decision="next", actor=admin
    )
    jan_plan = await rollup.rollup_plan(database, jan["id"], actor=admin)
    assert "2026-W53" in {item["key"] for item in jan_plan["children"]}
    reset = await periods.delete_boundary_decision(
        database, child_kind="week", child_key="2026-W53", actor=admin
    )
    assert reset is True
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert "2026-W53" in {item["key"] for item in dec_plan["children"]}
    jan_plan = await rollup.rollup_plan(database, jan["id"], actor=admin)
    assert "2026-W53" not in {item["key"] for item in jan_plan["children"]}

    # Audit list only shows this owner's decisions.
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2026-W49", decision="prev", actor=admin
    )
    listed = await periods.list_boundary_decisions(database, actor=admin)
    assert {item["child_key"] for item in listed} == {"2026-W49"}
    bob = await _actors(database)
    assert await periods.list_boundary_decisions(database, actor=bob[1]) == []


async def test_rollup_coverage_summaries_only_gaps_and_staleness(database) -> None:
    admin, _bob = await _actors(database)
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)
    # Existing weeks: W50 has static summary, W51 process draft only, W52 skipped; W49/W53 missing.
    await _save_week(database, admin, "2026-W50", "W50 输出")
    w51 = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    await review_chat.start_or_resume(database, w51["id"], gateway=None, config=None, actor=admin)
    w52 = await periods.ensure_period(database, "week", "2026-W52", actor=admin)
    await review_chat.skip_period_review(database, w52["id"], actor=admin)

    plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    # W49 belongs to December by majority default; December expects W49..W53 (5 weeks).
    assert plan["expected_total"] == 5
    assert plan["existing_total"] == 3
    assert plan["summary_total"] == 1
    assert plan["coverage"]["denominator"] == 3
    assert plan["coverage"]["summarized"] == 1
    assert plan["coverage"]["ratio"] == pytest.approx(1 / 3)
    reasons = {gap["key"]: gap["reason"] for gap in plan["gaps"]}
    assert reasons["2026-W49"] == "missing_period"
    assert reasons["2026-W51"] == "missing_review"
    assert reasons["2026-W52"] == "skipped"
    assert reasons["2026-W53"] == "missing_period"

    # Rollup draft writes parent process state only; only W50 summary is aggregated.
    generated = await rollup.regenerate_rollup(database, dec["id"], actor=admin)
    assert generated["generated"] is True
    assert generated["review"] is None
    parent_process = generated["process"]
    state = parent_process["state"]
    assert "W50 输出" in json.dumps(state["draft"], ensure_ascii=False)
    assert "W51" not in json.dumps(state["draft"], ensure_ascii=False)
    assert state["rollup"]["coverage"]["summarized"] == 1
    assert generated["stale"] is False
    # Rollup does not create a static summary.
    assert await reviews.get_review_for_period(database, dec["id"], actor=admin) is None

    # Child summary edit marks parent saved summary stale after it is saved.
    parent_summary = await review_chat.save_process_as_summary(
        database, dec["id"], selected_keys=[], actor=admin
    )
    assert parent_summary["summary"]["markdown"]
    stored = await reviews.get_review_for_period(database, dec["id"], actor=admin)
    assert stored is not None and stored["ai_meta"]["rollup"]["coverage"]["summarized"] == 1
    w50 = await periods.get_period_by_key(database, "week", "2026-W50", actor=admin)
    assert w50 is not None
    w50_summary = await reviews.get_review_for_period(database, w50.id, actor=admin)
    assert w50_summary is not None
    await reviews.edit_summary_markdown(
        database, w50_summary["id"], "# 2026-W50 总结\n\nW50 微调输出", actor=admin
    )
    stale_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert stale_plan["stale"] is True

    # A saved parent summary is never auto-modified by regeneration.
    locked = await rollup.regenerate_rollup(database, dec["id"], actor=admin)
    assert locked["generated"] is False
    assert locked["reason"] == "summary_exists"
    protected = await reviews.get_review_for_period(database, dec["id"], actor=admin)
    assert protected is not None
    assert protected["markdown"] == stored["markdown"]


async def test_month_quarter_year_chain_and_multi_year_incomplete_coverage(database) -> None:
    admin, _bob = await _actors(database)
    await periods.ensure_period(database, "month", "2026-12", actor=admin)
    quarter = await periods.ensure_period(database, "quarter", "2026-Q4", actor=admin)
    year = await periods.ensure_period(database, "year", "2026", actor=admin)

    q_plan = await rollup.rollup_plan(database, quarter["id"], actor=admin)
    assert {item["key"] for item in q_plan["children"]} == {
        "2026-10",
        "2026-11",
        "2026-12",
    }
    assert "2026-12" in {item["key"] for item in q_plan["children"]}
    y_plan = await rollup.rollup_plan(database, year["id"], actor=admin)
    assert {item["key"] for item in y_plan["children"]} == {
        "2026-Q1",
        "2026-Q2",
        "2026-Q3",
        "2026-Q4",
    }

    # Quarter decision moves a month between quarters.
    await periods.set_boundary_decision(
        database, child_kind="month", child_key="2026-09", decision="next", actor=admin
    )
    q3 = await periods.ensure_period(database, "quarter", "2026-Q3", actor=admin)
    q4 = await periods.ensure_period(database, "quarter", "2026-Q4", actor=admin)
    q3_plan = await rollup.rollup_plan(database, q3["id"], actor=admin)
    q4_plan = await rollup.rollup_plan(database, q4["id"], actor=admin)
    assert "2026-09" not in {item["key"] for item in q3_plan["children"]}
    assert "2026-09" in {item["key"] for item in q4_plan["children"]}

    # Multi-year block with mid-year anchor creates partial boundary years.
    await periods.ensure_period(database, "year", "2026", actor=admin)
    await periods.ensure_period(database, "year", "2027", actor=admin)
    await periods.ensure_period(database, "year", "2028", actor=admin)
    await periods.ensure_period(database, "year", "2029", actor=admin)
    anchored = await periods.ensure_period(
        database, "multi_year", length=3, anchor_date="2026-07-01", actor=admin
    )
    plan = await rollup.rollup_plan(database, anchored["id"], actor=admin)
    incomplete_keys = {item["key"] for item in plan["incomplete"]}
    # 2026 and 2029 boundary years are not fully contained.
    assert "2026" in incomplete_keys
    assert "2029" in incomplete_keys
    assert all(item["reason"] == "incomplete_coverage" for item in plan["incomplete"])
    assigned_keys = {item["key"] for item in plan["children"]}
    assert "2027" in assigned_keys
    assert "2028" in assigned_keys
    assert "2026" not in assigned_keys
    assert "2029" not in assigned_keys

    # Decision assignment only affects assignment, not child dates/data.
    week = await periods.ensure_period(database, "week", "2026-W49", actor=admin)
    before = await periods.get_period(database, week["id"], actor=admin)
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2026-W49", decision="next", actor=admin
    )
    after = await periods.get_period(database, week["id"], actor=admin)
    assert after.start_date == before.start_date
    assert after.end_date == before.end_date
    assert after.status == before.status

    # Unknown/invalid decisions fail validation.
    from task_center.errors import ValidationError

    with pytest.raises(ValidationError):
        await periods.set_boundary_decision(
            database, child_kind="week", child_key="2026-W49", decision="middle", actor=admin
        )
    with pytest.raises(ValidationError):
        await rollup.rollup_plan(database, week["id"], actor=admin)


async def test_cross_month_4_3_and_3_4_weeks_and_five_week_month(database) -> None:
    admin, _bob = await _actors(database)
    # 2026-W18 starts Mon 2026-04-27 and ends Sun 2026-05-03 (4 days in April, 3 in May).
    w18 = await periods.ensure_period(database, "week", "2026-W18", actor=admin)
    assert (w18["start_date"], w18["end_date"]) == ("2026-04-27", "2026-05-03")
    april = await periods.ensure_period(database, "month", "2026-04", actor=admin)
    may = await periods.ensure_period(database, "month", "2026-05", actor=admin)
    april_plan = await rollup.rollup_plan(database, april["id"], actor=admin)
    may_plan = await rollup.rollup_plan(database, may["id"], actor=admin)
    assert "2026-W18" in {item["key"] for item in april_plan["children"]}
    assert "2026-W18" not in {item["key"] for item in may_plan["children"]}
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2026-W18", decision="next", actor=admin
    )
    april_plan = await rollup.rollup_plan(database, april["id"], actor=admin)
    may_plan = await rollup.rollup_plan(database, may["id"], actor=admin)
    assert "2026-W18" not in {item["key"] for item in april_plan["children"]}
    assert "2026-W18" in {item["key"] for item in may_plan["children"]}

    # 2027-W13 starts Mon 2027-03-29 and ends Sun 2027-04-04 (3 days in March, 4 in April).
    w13 = await periods.ensure_period(database, "week", "2027-W13", actor=admin)
    assert (w13["start_date"], w13["end_date"]) == ("2027-03-29", "2027-04-04")
    march = await periods.ensure_period(database, "month", "2027-03", actor=admin)
    next_april = await periods.ensure_period(database, "month", "2027-04", actor=admin)
    march_plan = await rollup.rollup_plan(database, march["id"], actor=admin)
    next_april_plan = await rollup.rollup_plan(database, next_april["id"], actor=admin)
    # Default = majority month (April).
    assert "2027-W13" in {item["key"] for item in next_april_plan["children"]}
    assert "2027-W13" not in {item["key"] for item in march_plan["children"]}
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2027-W13", decision="prev", actor=admin
    )
    march_plan = await rollup.rollup_plan(database, march["id"], actor=admin)
    next_april_plan = await rollup.rollup_plan(database, next_april["id"], actor=admin)
    assert "2027-W13" in {item["key"] for item in march_plan["children"]}
    assert "2027-W13" not in {item["key"] for item in next_april_plan["children"]}

    # 2026-03 owns W10..W13 (4 weeks; W14 has only 2 days in March).
    march_2026 = await periods.ensure_period(database, "month", "2026-03", actor=admin)
    plan = await rollup.rollup_plan(database, march_2026["id"], actor=admin)
    keys = [item["key"] for item in plan["children"]]
    assert keys == ["2026-W10", "2026-W11", "2026-W12", "2026-W13"]
    # A 5-week month under the majority rule: 2026-12 owns W49..W53.
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)
    plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert [item["key"] for item in plan["children"]] == [
        "2026-W49",
        "2026-W50",
        "2026-W51",
        "2026-W52",
        "2026-W53",
    ]


async def test_boundary_decision_recomputes_parent_and_ancestor_spans(database) -> None:
    admin, _bob = await _actors(database)
    w48 = await periods.ensure_period(database, "week", "2026-W48", actor=admin)
    w49 = await periods.ensure_period(database, "week", "2026-W49", actor=admin)
    nov = await periods.ensure_period(database, "month", "2026-11", actor=admin)
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)
    quarter = await periods.ensure_period(database, "quarter", "2026-Q4", actor=admin)

    def _span(row) -> tuple[str, str]:
        if isinstance(row, dict):
            return (row["start_date"], row["end_date"])
        return (row.start_date, row.end_date)

    assert _span(nov) == (w48["start_date"], w48["end_date"])
    assert _span(dec) == (w49["start_date"], w49["end_date"])
    assert _span(quarter) == (w48["start_date"], w49["end_date"])

    # Move W49 to November: November expands, December loses its only child,
    # quarter ancestor stays the union of remaining month spans.
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2026-W49", decision="prev", actor=admin
    )
    nov = await periods.get_period_by_key(database, "month", "2026-11", actor=admin)
    dec = await periods.get_period_by_key(database, "month", "2026-12", actor=admin)
    quarter = await periods.get_period_by_key(database, "quarter", "2026-Q4", actor=admin)
    assert nov is not None and dec is not None and quarter is not None
    assert _span(nov) == (w48["start_date"], w49["end_date"])
    assert _span(dec) == ("", "")
    assert _span(quarter) == (w48["start_date"], w49["end_date"])

    # Reset decision: W49 returns to December and spans follow.
    await periods.delete_boundary_decision(
        database, child_kind="week", child_key="2026-W49", actor=admin
    )
    nov = await periods.get_period_by_key(database, "month", "2026-11", actor=admin)
    dec = await periods.get_period_by_key(database, "month", "2026-12", actor=admin)
    quarter = await periods.get_period_by_key(database, "quarter", "2026-Q4", actor=admin)
    assert nov is not None and dec is not None and quarter is not None
    assert _span(nov) == (w48["start_date"], w48["end_date"])
    assert _span(dec) == (w49["start_date"], w49["end_date"])
    assert _span(quarter) == (w48["start_date"], w49["end_date"])
