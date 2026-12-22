from __future__ import annotations

import pytest
import pytest_asyncio

from task_center.services import access, auth, periods, reviews, rollup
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


async def _confirm_week(database, actor, label: str, text: str) -> dict:
    period = await periods.ensure_period(database, "week", label, actor=actor)
    review = await reviews.get_or_create_review(database, period["id"], actor=actor)
    await reviews.save_review(
        database,
        review["id"],
        actor=actor,
        fields={
            "intent": f"{label} 意图",
            "input_summary": f"{label} 输入",
            "output_text": text,
            "change_did": f"{label} 做了",
            "change_self": f"{label} 反思",
            "next_steps": f"{label} 下一步",
        },
    )
    confirmed = await reviews.confirm_review(database, review["id"], actor=actor)
    return {"period": period, "review": confirmed}


async def test_week_to_month_default_cross_month_assignment(database) -> None:
    admin, _bob = await _actors(database)
    # 2026-W49 spans 2026-11-30 (Mon) .. 2026-12-06 (Sun): 4 days in Nov, 3 in Dec.
    week = await periods.ensure_period(database, "week", "2026-W49", actor=admin)
    assert (week["start_date"], week["end_date"]) == ("2026-11-30", "2026-12-06")
    nov = await periods.ensure_period(database, "month", "2026-11", actor=admin)
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)

    nov_plan = await rollup.rollup_plan(database, nov["id"], actor=admin)
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    nov_weeks = {item["key"] for item in nov_plan["children"]}
    dec_weeks = {item["key"] for item in dec_plan["children"]}
    # Default: week belongs to the month containing its Monday (November).
    assert "2026-W49" in nov_weeks
    assert "2026-W49" not in dec_weeks
    # Each week appears in exactly one parent month (no 50/50 split).
    assert nov_weeks.isdisjoint(dec_weeks)
    # November owns every week whose Monday falls in November (W45..W49).
    assert nov_weeks == {"2026-W45", "2026-W46", "2026-W47", "2026-W48", "2026-W49"}
    assert dec_weeks == {"2026-W50", "2026-W51", "2026-W52", "2026-W53"}

    # A cross-month week with 3 days in the Monday month and 4 in the next
    # (e.g. 2026-12-28 Mon .. 2027-01-03 Sun) still defaults to Monday's month.
    w53 = await periods.ensure_period(database, "week", "2026-W53", actor=admin)
    assert (w53["start_date"], w53["end_date"]) == ("2026-12-28", "2027-01-03")
    jan = await periods.ensure_period(database, "month", "2027-01", actor=admin)
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    jan_plan = await rollup.rollup_plan(database, jan["id"], actor=admin)
    assert "2026-W53" in {item["key"] for item in dec_plan["children"]}
    assert "2026-W53" not in {item["key"] for item in jan_plan["children"]}

    # Decision: move W49 to next month (December) and verify assignment only.
    before = await periods.get_period(database, week["id"], actor=admin)
    decision = await periods.set_boundary_decision(
        database,
        child_kind="week",
        child_key="2026-W49",
        decision="next",
        note="按大部分工作日归 12 月",
        actor=admin,
    )
    assert decision["parent_key"] == "2026-12"
    after = await periods.get_period(database, week["id"], actor=admin)
    assert (after.start_date, after.end_date) == (before.start_date, before.end_date)
    assert after.updated_at == before.updated_at

    nov_plan = await rollup.rollup_plan(database, nov["id"], actor=admin)
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert "2026-W49" not in {item["key"] for item in nov_plan["children"]}
    assert "2026-W49" in {item["key"] for item in dec_plan["children"]}
    w49 = next(item for item in dec_plan["children"] if item["key"] == "2026-W49")
    assert w49["assignment"] == "decision"

    # Changing the decision to prev moves it back to November; history is kept.
    updated = await periods.set_boundary_decision(
        database,
        child_kind="week",
        child_key="2026-W49",
        decision="prev",
        actor=admin,
    )
    assert updated["parent_key"] == "2026-11"
    assert updated["history"] and updated["history"][0]["decision"] == "next"
    nov_plan = await rollup.rollup_plan(database, nov["id"], actor=admin)
    assert "2026-W49" in {item["key"] for item in nov_plan["children"]}

    # Deleting the decision resets to the default (Monday's month = November).
    assert (
        await periods.delete_boundary_decision(
            database, child_kind="week", child_key="2026-W53", actor=admin
        )
        is False
    )
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2026-W53", decision="next", actor=admin
    )
    reset = await periods.delete_boundary_decision(
        database, child_kind="week", child_key="2026-W53", actor=admin
    )
    assert reset is True
    dec_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert "2026-W53" in {item["key"] for item in dec_plan["children"]}

    # Audit list only shows this owner's decisions.
    listed = await periods.list_boundary_decisions(database, actor=admin)
    assert {item["child_key"] for item in listed} == {"2026-W49"}
    bob = await _actors(database)
    assert await periods.list_boundary_decisions(database, actor=bob[1]) == []


async def test_rollup_coverage_confirmed_only_gaps_and_staleness(database) -> None:
    admin, _bob = await _actors(database)
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)
    # Existing weeks: W50 confirmed, W51 draft, W52 skipped; W49/W53 missing.
    await _confirm_week(database, admin, "2026-W50", "W50 输出")
    w51 = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    w51_review = await reviews.get_or_create_review(database, w51["id"], actor=admin)
    await reviews.save_review(
        database, w51_review["id"], actor=admin, fields={"output_text": "W51 草稿"}
    )
    w52 = await periods.ensure_period(database, "week", "2026-W52", actor=admin)
    w52_review = await reviews.get_or_create_review(database, w52["id"], actor=admin)
    await reviews.skip_review(database, w52_review["id"], actor=admin)

    plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    # W49 belongs to November by default; December expects W50..W53 (4 weeks).
    assert plan["expected_total"] == 4
    assert plan["existing_total"] == 3
    assert plan["confirmed_total"] == 1
    assert plan["coverage"]["denominator"] == 3
    assert plan["coverage"]["confirmed"] == 1
    assert plan["coverage"]["ratio"] == pytest.approx(1 / 3)
    reasons = {gap["key"]: gap["reason"] for gap in plan["gaps"]}
    assert "2026-W49" not in reasons
    assert reasons["2026-W51"] == "unconfirmed"
    assert reasons["2026-W52"] == "skipped"
    assert reasons["2026-W53"] == "missing_period"

    # Rollup draft only aggregates confirmed child reviews (W50), not draft/skipped.
    generated = await rollup.regenerate_rollup(database, dec["id"], actor=admin)
    assert generated["generated"] is True
    parent_review = generated["review"]
    assert "W50 输入" in parent_review["input_summary"]
    assert "W50 输出" in parent_review["output_text"]
    assert "W51" not in parent_review["output_text"]
    assert parent_review["ai_meta"]["ai_generated"] is True
    assert parent_review["ai_meta"]["ai_source"] == "rollup_rules"
    assert "W50 输出" in parent_review["ai_meta"]["ai_fields"]["output_text"]
    assert generated["stale"] is False

    # Human edits are never overwritten by regeneration.
    await reviews.save_review(
        database,
        parent_review["id"],
        actor=admin,
        fields={"output_text": "人工总结", "change_self": "人工反思"},
    )
    again = await rollup.regenerate_rollup(database, dec["id"], actor=admin)
    assert again["review"]["output_text"] == "人工总结"
    assert again["review"]["change_self"] == "人工反思"
    assert "W50 输出" in again["review"]["ai_meta"]["ai_fields"]["output_text"]

    # Child review change marks the parent draft stale; regenerate refreshes it.
    w50 = await periods.get_period_by_key(database, "week", "2026-W50", actor=admin)
    assert w50 is not None
    w50_review = await reviews.get_review_for_period(database, w50.id, actor=admin)
    assert w50_review is not None
    await reviews.save_review(
        database, w50_review["id"], actor=admin, fields={"next_steps": "W50 新下一步"}
    )
    stale_plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert stale_plan["stale"] is True
    refreshed = await rollup.regenerate_rollup(database, dec["id"], actor=admin)
    assert refreshed["stale"] is False
    assert refreshed["review"]["output_text"] == "人工总结"
    assert "W50 新下一步" in refreshed["review"]["ai_meta"]["ai_fields"]["next_steps"]
    # Already-filled draft fields are not overwritten on regeneration.
    assert refreshed["review"]["next_steps"] == "[2026-W50] 2026-W50 下一步"

    # A confirmed parent is never auto-modified by regenerate.
    await reviews.confirm_review(database, parent_review["id"], actor=admin)
    locked = await rollup.regenerate_rollup(database, dec["id"], actor=admin)
    assert locked["generated"] is False
    assert locked["reason"] == "parent_confirmed"
    assert locked["review"]["next_steps"] == refreshed["review"]["next_steps"]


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
    # Default = Monday's month (March).
    assert "2027-W13" in {item["key"] for item in march_plan["children"]}
    assert "2027-W13" not in {item["key"] for item in next_april_plan["children"]}
    await periods.set_boundary_decision(
        database, child_kind="week", child_key="2027-W13", decision="next", actor=admin
    )
    march_plan = await rollup.rollup_plan(database, march["id"], actor=admin)
    next_april_plan = await rollup.rollup_plan(database, next_april["id"], actor=admin)
    assert "2027-W13" not in {item["key"] for item in march_plan["children"]}
    assert "2027-W13" in {item["key"] for item in next_april_plan["children"]}

    # A month with 5 Monday-based weeks: 2026-03 owns W10..W14 (5 weeks).
    march_2026 = await periods.ensure_period(database, "month", "2026-03", actor=admin)
    plan = await rollup.rollup_plan(database, march_2026["id"], actor=admin)
    keys = [item["key"] for item in plan["children"]]
    assert keys == ["2026-W10", "2026-W11", "2026-W12", "2026-W13", "2026-W14"]
    # A month with 4 Monday-based weeks: 2026-12 owns W50..W53.
    dec = await periods.ensure_period(database, "month", "2026-12", actor=admin)
    plan = await rollup.rollup_plan(database, dec["id"], actor=admin)
    assert [item["key"] for item in plan["children"]] == [
        "2026-W50",
        "2026-W51",
        "2026-W52",
        "2026-W53",
    ]
