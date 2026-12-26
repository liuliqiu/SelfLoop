from __future__ import annotations

from datetime import date

import pytest
import pytest_asyncio

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access, auth, captures, periods, review_process, reviews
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
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    return admin, bob


async def test_ensure_period_kinds_bounds_and_idempotency(database) -> None:
    admin, _bob = await _actors(database)
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    assert (week["start_date"], week["end_date"]) == ("2026-12-14", "2026-12-20")
    again = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    assert again["id"] == week["id"]

    by_date = await periods.ensure_period(database, "week", date_value="2026-12-16", actor=admin)
    assert by_date["id"] == week["id"]

    month = await periods.ensure_period(database, "month", "2026-12", actor=admin)
    # Parent spans are derived from existing assigned children (not natural month bounds).
    assert (month["start_date"], month["end_date"]) == ("2026-12-14", "2026-12-20")
    quarter = await periods.ensure_period(database, "quarter", "2026-Q4", actor=admin)
    assert (quarter["start_date"], quarter["end_date"]) == ("2026-12-14", "2026-12-20")
    year = await periods.ensure_period(database, "year", "2026", actor=admin)
    assert (year["start_date"], year["end_date"]) == ("2026-12-14", "2026-12-20")
    # A parent created with no existing children has an empty rollup span.
    empty_month = await periods.ensure_period(database, "month", "2026-11", actor=admin)
    assert (empty_month["start_date"], empty_month["end_date"]) == ("", "")
    assert periods.container_bounds("month", "2026-11") == (
        date(2026, 11, 1),
        date(2026, 11, 30),
    )

    # Parent links default by date bucket.
    assert week["parent_key"] == "2026-12"
    assert month["parent_key"] == "2026-Q4"
    assert quarter["parent_key"] == "2026"
    assert year["parent_key"] is None

    with pytest.raises(ValidationError):
        await periods.ensure_period(database, "week", "not-a-week", actor=admin)
    with pytest.raises(ValidationError):
        await periods.ensure_period(database, "month", "2026-13", actor=admin)


async def test_multi_year_lengths_anchor_and_containment(database) -> None:
    admin, _bob = await _actors(database)
    block = await periods.ensure_period(
        database, "multi_year", length=4, start_year=2026, actor=admin
    )
    assert block["key"] == "2026-2029"
    # No existing year children yet -> empty rollup span; container keeps config bounds.
    assert (block["start_date"], block["end_date"]) == ("", "")
    assert periods.container_bounds("multi_year", block["key"], block["config"]) == (
        date(2026, 1, 1),
        date(2029, 12, 31),
    )
    # Date lookups use container bounds even when the derived rollup span is empty.
    found = await periods.list_periods(
        database, actor=admin, kind="multi_year", date_value="2027-06-01"
    )
    assert [item["key"] for item in found] == ["2026-2029"]
    assert block["config"]["length"] == 4
    assert block["config"]["anchor_date"] == "2026-01-01"

    # Non-Jan-1 anchor.
    anchored = await periods.ensure_period(
        database,
        "multi_year",
        length=3,
        anchor_date="2010-07-01",
        actor=admin,
    )
    assert anchored["key"] == "2010-2013"
    assert periods.container_bounds("multi_year", anchored["key"], anchored["config"]) == (
        date(2010, 7, 1),
        date(2013, 6, 30),
    )
    assert (anchored["start_date"], anchored["end_date"]) == ("", "")

    five = await periods.ensure_period(
        database, "multi_year", length=5, start_year=2030, actor=admin
    )
    assert five["key"] == "2030-2034"
    assert (five["start_date"], five["end_date"]) == ("", "")
    assert periods.container_bounds("multi_year", five["key"], five["config"])[1] == date(
        2034, 12, 31
    )

    with pytest.raises(ValidationError):
        await periods.ensure_period(database, "multi_year", length=2, start_year=2026, actor=admin)
    with pytest.raises(ValidationError):
        await periods.ensure_period(database, "multi_year", length=4, actor=admin)

    # A fully contained year links to the block; its span flows up from descendants.
    year = await periods.ensure_period(database, "year", "2027", actor=admin)
    assert year["parent_kind"] == "multi_year"
    assert year["parent_key"] == "2026-2029"
    assert year["parent_id"] == block["id"]
    assert (year["start_date"], year["end_date"]) == ("", "")
    await periods.ensure_period(database, "week", "2027-W01", actor=admin)
    await periods.ensure_period(database, "month", "2027-01", actor=admin)
    await periods.ensure_period(database, "quarter", "2027-Q1", actor=admin)
    week_start, week_end = periods.key_bounds("week", "2027-W01")
    updated_year = await periods.ensure_period(database, "year", "2027", actor=admin)
    assert (updated_year["start_date"], updated_year["end_date"]) == (
        week_start.isoformat(),
        week_end.isoformat(),
    )
    updated_block = await periods.ensure_period(database, "multi_year", "2026-2029", actor=admin)
    assert (updated_block["start_date"], updated_block["end_date"]) == (
        week_start.isoformat(),
        week_end.isoformat(),
    )


async def test_period_owner_isolation_status_and_breadcrumb(database) -> None:
    admin, bob = await _actors(database)
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    month = await periods.ensure_period(database, "month", "2026-12", actor=admin)

    # Bob's identical key is a separate row and cannot see admin's period.
    bob_week = await periods.ensure_period(database, "week", "2026-W51", actor=bob)
    assert bob_week["id"] != week["id"]
    assert bob_week["owner_id"] == bob.id
    with pytest.raises(NotFoundError):
        await periods.get_period(database, week["id"], actor=bob)
    assert await periods.list_periods(database, actor=bob, kind="week") == [bob_week]

    chain = await periods.period_breadcrumb(database, week["id"], actor=admin)
    assert [item["key"] for item in chain] == ["2026-W51", "2026-12"]

    closed = await periods.close_period(database, week["id"], actor=admin)
    assert closed["status"] == "closed"
    archived = await periods.archive_period(database, month["id"], actor=admin)
    assert archived["status"] == "archived"
    assert [
        item["id"] for item in await periods.list_periods(database, actor=admin, kind="month")
    ] == [month["id"]]
    in_range = await periods.list_periods(database, actor=admin, date_value="2026-12-15")
    assert {item["key"] for item in in_range} == {"2026-W51", "2026-12"}


async def test_summary_save_edit_revisions_and_legacy_evidence(database) -> None:
    admin, _bob = await _actors(database)
    period = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    # No draft summary exists before save.
    assert await reviews.get_review_for_period(database, period["id"], actor=admin) is None
    with pytest.raises(ValidationError):
        await reviews.get_or_create_review(database, period["id"], actor=admin)

    summary = await reviews.save_summary(
        database,
        period["id"],
        "## 意图\n把接口做稳\n\n## 输出\n我的表达",
        actor=admin,
    )
    assert summary["has_summary"] is True
    assert summary["markdown"].startswith("## 意图")
    assert "status" not in summary and "confirmed_at" not in summary
    # Creating a second summary for the same period is rejected.
    with pytest.raises(ConflictError):
        await reviews.save_summary(database, period["id"], "另一份", actor=admin)

    edited = await reviews.edit_summary_markdown(
        database,
        summary["id"],
        "## 意图\n把接口做稳\n\n## 输出\n微调后的表达",
        note="微调",
        actor=admin,
    )
    assert "微调后的表达" in edited["markdown"]
    assert edited["edited_at"] is not None
    revisions = await reviews.list_summary_revisions(
        database, summary["id"], actor=admin, owner_id=admin.id
    )
    assert len(revisions) == 1
    assert revisions[0]["markdown"] == summary["markdown"]
    assert revisions[0]["note"] == "微调"
    # No review process is created by editing a summary.
    process = await review_process.get_process_for_period(
        database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is None

    # Legacy Evidence API remains readable/compatible.
    capture = await captures.create_capture(
        database, title="原始标题", body="原始正文", actor=admin
    )
    evidence = await reviews.add_evidence(
        database,
        review_id=summary["id"],
        role="input",
        source_type="capture",
        capture_id=capture["id"],
        actor=admin,
    )
    assert evidence["text_snapshot"] == "原始标题\n\n原始正文"
    listed = await reviews.list_evidence(database, summary["id"], role="input", actor=admin)
    assert listed[0]["text_snapshot"] == "原始标题\n\n原始正文"
    await reviews.add_evidence(
        database,
        review_id=summary["id"],
        role="change",
        source_type="link",
        source_ref="https://example.com",
        text_snapshot="链接",
        actor=admin,
    )
    changes = await reviews.list_evidence(database, summary["id"], role="change", actor=admin)
    assert len(changes) == 1
    await reviews.delete_evidence(database, changes[0]["id"], actor=admin)
    assert await reviews.list_evidence(database, summary["id"], role="change", actor=admin) == []
    with pytest.raises(ValidationError):
        await reviews.add_evidence(database, review_id=summary["id"], role="bad", actor=admin)


async def test_review_owner_isolation(database) -> None:
    admin, bob = await _actors(database)
    period = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    summary = await reviews.save_summary(database, period["id"], "## 输出\n内容", actor=admin)
    with pytest.raises(NotFoundError):
        await reviews.get_review(database, summary["id"], actor=bob)
    with pytest.raises(NotFoundError):
        await reviews.edit_summary_markdown(database, summary["id"], "hack", actor=bob)
    with pytest.raises(NotFoundError):
        await reviews.get_review_for_period(database, period["id"], actor=bob)
    with pytest.raises(NotFoundError):
        await reviews.save_summary(db=database, period_id=period["id"], markdown="x", actor=bob)
