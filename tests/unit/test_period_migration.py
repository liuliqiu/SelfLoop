from __future__ import annotations

from datetime import date

import pytest_asyncio
from sqlalchemy import text

from task_center.services import (
    access,
    auth,
    captures,
    period_migration,
    periods,
    planner,
    planner_summaries,
    reviews,
)
from task_center.storage.db import SCHEMA_VERSION, Database
from task_center.storage.models import SchemaMeta


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


async def test_legacy_planner_adapt_dry_run_and_apply(database, config) -> None:
    admin = await access.ensure_default_admin(database)
    # Legacy planner data: week cards + a weekly summary + a parent summary.
    await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work/项目A",
        start_time="09:00",
        end_time="10:00",
        content="完成接口\n补充说明",
        actor=admin,
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-16",
        tag="life",
        start_time="07:00",
        end_time="07:40",
        content="跑步 5 公里",
        actor=admin,
    )
    await planner_summaries.generate_weekly_summary(
        database, config, date(2026, 12, 14), actor=admin, force=True
    )
    parent = await planner_summaries.create_standalone_summary(
        database,
        title="12 月总结",
        period_start="2026-12-01",
        period_end="2026-12-31",
        content="手动月总结",
        actor=admin,
    )
    custom = await planner_summaries.create_standalone_summary(
        database,
        title="自定义区间",
        period_start="2026-12-03",
        period_end="2026-12-11",
        content="自定义内容",
        actor=admin,
    )

    report = await period_migration.legacy_report(database, actor=admin)
    assert report["dry_run"] is True
    assert report["summaries_total"] == 3
    assert report["summaries_mappable"] == 2
    assert report["entries_total"] == 2
    assert [item["id"] for item in report["summaries_skipped"]] == [custom["id"]]
    # Dry run writes nothing.
    assert await periods.list_periods(database, actor=admin) == []

    result = await period_migration.adapt_legacy(database, actor=admin, apply=True)
    assert result["dry_run"] is False
    assert result["reviews_created"] == 2
    assert result["plan_items_created"] == 2
    assert result["periods_created"] == 2  # week + month

    week_period = await periods.get_period_by_key(database, "week", "2026-W51", actor=admin)
    assert week_period is not None
    month_period = await periods.get_period_by_key(database, "month", "2026-12", actor=admin)
    assert month_period is not None

    week_review = await reviews.get_review_for_period(database, week_period.id, actor=admin)
    assert week_review is not None
    assert week_review["ai_meta"]["legacy"]["legacy_title"]
    assert "完成接口" in week_review["ai_meta"]["legacy"]["legacy_content"]
    assert week_review["ai_meta"]["legacy"]["legacy_generated"] is True
    # Generated legacy content is preserved in ai_meta, not copied into human fields.
    assert week_review["output_text"] == ""

    month_review = await reviews.get_review_for_period(database, month_period.id, actor=admin)
    assert month_review is not None
    # Manual legacy summary maps to the human output_text/intent fields.
    assert month_review["output_text"] == "手动月总结"
    assert month_review["intent"] == "12 月总结"
    assert month_review["ai_meta"]["legacy"]["legacy_source"] == "manual"

    # Entries became plan items linked to the ISO week period.
    items = await captures.list_plan_items(database, actor=admin, period_id=week_period.id)
    assert len(items) == 2
    assert {item["title"] for item in items} == {"完成接口", "跑步 5 公里"}
    assert all(item["status"] == "done" for item in items)

    # Re-running apply is idempotent.
    again = await period_migration.adapt_legacy(database, actor=admin, apply=True)
    assert again["reviews_created"] == 0
    assert again["reviews_existing"] == 2
    assert again["plan_items_created"] == 0
    assert again["plan_items_existing"] == 2

    # Legacy tables are untouched (old rows still readable).
    legacy_parent = await planner_summaries.get_summary(database, parent["id"], actor=admin)
    assert legacy_parent.content == "手动月总结"


async def test_v9_database_migrates_to_current_and_creates_period_tables(config) -> None:
    database = await Database.open(config)
    try:
        admin = await auth.create_user(database, name="admin", password="pw", admin=True)
        # Simulate a v9 database: drop post-v9 tables and roll the version back.
        for table in (
            "ai_tool_invocations",
            "boundary_decisions",
            "plan_items",
            "evidence",
            "captures",
            "reviews",
            "periods",
        ):
            await database.execute(text(f"DROP TABLE {table}"))
        await database.execute(text("UPDATE schema_meta SET value='9' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION == "12"
            for table in (
                "periods",
                "reviews",
                "captures",
                "evidence",
                "plan_items",
                "boundary_decisions",
                "ai_tool_invocations",
                "planner_entries",
                "planner_summaries",
            ):
                name = await session.scalar(
                    text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name"),
                    {"name": table},
                )
                assert name == table, table
            columns = {
                row[1] for row in (await session.execute(text("PRAGMA table_info(periods)"))).all()
            }
            assert {"owner_id", "actor_id", "kind", "key", "start_date", "end_date"} <= columns
            reviews_sql = str(
                await session.scalar(
                    text("SELECT sql FROM sqlite_master WHERE type='table' AND name='reviews'")
                )
            )
            assert "uq_reviews_period" in reviews_sql
        # Period tables are usable after migration.
        actor = auth.auth_user(await auth.get_user(migrated, admin["id"]))
        period = await periods.ensure_period(migrated, "week", "2026-W51", actor=actor)
        review = await reviews.get_or_create_review(migrated, period["id"], actor=actor)
        assert review["status"] == "draft"
    finally:
        await migrated.close()


async def test_v10_database_migrates_to_current_and_creates_tool_audit_table(config) -> None:
    database = await Database.open(config)
    try:
        await database.execute(text("DROP TABLE ai_tool_invocations"))
        await database.execute(text("UPDATE schema_meta SET value='10' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION == "12"
            name = await session.scalar(
                text(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name='ai_tool_invocations'"
                )
            )
            assert name == "ai_tool_invocations"
            columns = {
                row[1]
                for row in (
                    await session.execute(text("PRAGMA table_info(ai_tool_invocations)"))
                ).all()
            }
            assert {
                "id",
                "owner_id",
                "actor_id",
                "conversation_id",
                "invocation_id",
                "tool",
                "permission",
                "source",
                "status",
                "ok",
                "error",
                "error_kind",
                "confirmed",
                "duration_ms",
                "created_at",
            } <= columns
    finally:
        await migrated.close()


def test_schema_version_bumped_for_review_chat_domain() -> None:
    assert SCHEMA_VERSION == "12"
