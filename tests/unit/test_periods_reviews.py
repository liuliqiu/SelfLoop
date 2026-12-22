from __future__ import annotations

import pytest
import pytest_asyncio

from task_center.errors import NotFoundError, ValidationError
from task_center.services import access, auth, captures, periods, reviews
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
    assert (month["start_date"], month["end_date"]) == ("2026-12-01", "2026-12-31")
    quarter = await periods.ensure_period(database, "quarter", "2026-Q4", actor=admin)
    assert (quarter["start_date"], quarter["end_date"]) == ("2026-10-01", "2026-12-31")
    year = await periods.ensure_period(database, "year", "2026", actor=admin)
    assert (year["start_date"], year["end_date"]) == ("2026-01-01", "2026-12-31")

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
    assert (block["start_date"], block["end_date"]) == ("2026-01-01", "2029-12-31")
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
    assert (anchored["start_date"], anchored["end_date"]) == ("2010-07-01", "2013-06-30")

    five = await periods.ensure_period(
        database, "multi_year", length=5, start_year=2030, actor=admin
    )
    assert five["key"] == "2030-2034"
    assert five["end_date"] == "2034-12-31"

    with pytest.raises(ValidationError):
        await periods.ensure_period(database, "multi_year", length=2, start_year=2026, actor=admin)
    with pytest.raises(ValidationError):
        await periods.ensure_period(database, "multi_year", length=4, actor=admin)

    # A fully contained year links to the block.
    year = await periods.ensure_period(database, "year", "2027", actor=admin)
    assert year["parent_kind"] == "multi_year"
    assert year["parent_key"] == "2026-2029"
    assert year["parent_id"] == block["id"]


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


async def test_review_fields_confirm_snapshot_skip_and_ai_isolation(database) -> None:
    admin, _bob = await _actors(database)
    period = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    review = await reviews.get_or_create_review(database, period["id"], actor=admin)
    assert review["status"] == "draft"
    again = await reviews.get_or_create_review(database, period["id"], actor=admin)
    assert again["id"] == review["id"]

    saved = await reviews.save_review(
        database,
        review["id"],
        actor=admin,
        fields={
            "intent": "把接口做稳",
            "input_summary": "输入",
            "output_text": "我的表达",
            "change_did": "做了A",
            "change_self": "更耐心",
            "next_steps": "继续B",
        },
    )
    assert saved["output_text"] == "我的表达"
    assert saved["edited_at"] is not None

    # AI draft never overwrites human fields and is recorded separately.
    ai = await reviews.apply_ai_draft(
        database,
        review["id"],
        generated={"output_text": "AI表达", "next_steps": "AI下一步", "input_summary": "AI输入"},
        source="test",
        model="fake",
        actor=admin,
    )
    assert ai["output_text"] == "我的表达"
    assert ai["input_summary"] == "输入"
    assert ai["ai_meta"]["ai_fields"]["output_text"] == "AI表达"
    assert ai["ai_meta"]["ai_generated"] is True
    assert ai["ai_meta"]["ai_source"] == "test"

    # Capture -> Evidence snapshot; capture later changes, confirm freezes it.
    capture = await captures.create_capture(
        database, title="原始标题", body="原始正文", actor=admin
    )
    evidence = await reviews.add_evidence(
        database,
        review_id=review["id"],
        role="input",
        source_type="capture",
        capture_id=capture["id"],
        actor=admin,
    )
    assert evidence["text_snapshot"] == "原始标题\n\n原始正文"
    await captures.update_capture(database, capture["id"], body="已修改正文", actor=admin)
    # Before confirm the evidence still holds the creation-time snapshot.
    listed = await reviews.list_evidence(database, review["id"], role="input", actor=admin)
    assert listed[0]["text_snapshot"] == "原始标题\n\n原始正文"

    confirmed = await reviews.confirm_review(database, review["id"], actor=admin)
    assert confirmed["status"] == "confirmed"
    assert confirmed["confirmed_at"] is not None
    listed = await reviews.list_evidence(database, review["id"], actor=admin)
    assert "已修改正文" in listed[0]["text_snapshot"]
    assert listed[0]["text_snapshot"] != evidence["text_snapshot"]

    # Confirming again is idempotent.
    again_confirmed = await reviews.confirm_review(database, review["id"], actor=admin)
    assert again_confirmed["confirmed_at"] == confirmed["confirmed_at"]

    # Manual edit after confirm bumps updated_at (rollup staleness signal).
    edited = await reviews.save_review(
        database, review["id"], actor=admin, fields={"next_steps": "修订下一步"}
    )
    assert edited["updated_at"] > confirmed["updated_at"]
    assert edited["status"] == "confirmed"

    skipped = await reviews.skip_review(database, review["id"], actor=admin)
    assert skipped["status"] == "skipped"
    assert skipped["confirmed_at"] is None

    # Evidence role filtering and deletion.
    await reviews.add_evidence(
        database,
        review_id=review["id"],
        role="change",
        source_type="link",
        source_ref="https://example.com",
        text_snapshot="链接",
        actor=admin,
    )
    changes = await reviews.list_evidence(database, review["id"], role="change", actor=admin)
    assert len(changes) == 1
    await reviews.delete_evidence(database, changes[0]["id"], actor=admin)
    assert await reviews.list_evidence(database, review["id"], role="change", actor=admin) == []
    with pytest.raises(ValidationError):
        await reviews.add_evidence(database, review_id=review["id"], role="bad", actor=admin)


async def test_review_owner_isolation(database) -> None:
    admin, bob = await _actors(database)
    period = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    review = await reviews.get_or_create_review(database, period["id"], actor=admin)
    with pytest.raises(NotFoundError):
        await reviews.get_review(database, review["id"], actor=bob)
    with pytest.raises(NotFoundError):
        await reviews.save_review(database, review["id"], actor=bob, fields={"output_text": "hack"})
    with pytest.raises(NotFoundError):
        await reviews.get_or_create_review(database, period["id"], actor=bob)
