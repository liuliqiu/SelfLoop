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
    review_chat,
    review_process,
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
        content="## 手动月总结\n\n正文",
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
    assert await periods.list_periods(database, actor=admin) == []

    result = await period_migration.adapt_legacy(database, actor=admin, apply=True)
    assert result["dry_run"] is False
    assert result["summaries_created"] == 2
    assert result["reviews_created"] == 2
    assert result["plan_items_created"] == 2
    assert result["periods_created"] == 4  # week + month + quarter + year chain

    week_period = await periods.get_period_by_key(database, "week", "2026-W51", actor=admin)
    assert week_period is not None
    month_period = await periods.get_period_by_key(database, "month", "2026-12", actor=admin)
    assert month_period is not None

    week_summary = await reviews.get_review_for_period(database, week_period.id, actor=admin)
    assert week_summary is not None
    assert "完成接口" in week_summary["markdown"]
    assert week_summary["has_summary"] is True
    assert "status" not in week_summary and "confirmed_at" not in week_summary
    assert week_summary["ai_meta"]["legacy"]["legacy_title"]
    assert week_summary["ai_meta"]["legacy"]["legacy_generated"] is True
    assert week_summary["ai_meta"]["legacy"]["legacy_source"] != "manual"
    # Migration creates static summaries only; no draft process is needed.
    assert (
        await review_chat.build_review_view(
            database,
            period=periods.period_dict(week_period),
            owner_id=admin.id,
            config=None,
            can_write=False,
            actor=admin,
        )
    )["view_state"] == "saved"

    month_summary = await reviews.get_review_for_period(database, month_period.id, actor=admin)
    assert month_summary is not None
    assert month_summary["markdown"] == parent["content"]
    assert month_summary["ai_meta"]["legacy"]["legacy_source"] == "manual"

    items = await captures.list_plan_items(database, actor=admin, period_id=week_period.id)
    assert len(items) == 2
    assert {item["title"] for item in items} == {"完成接口", "跑步 5 公里"}
    assert all(item["status"] == "done" for item in items)

    again = await period_migration.adapt_legacy(database, actor=admin, apply=True)
    assert again["summaries_created"] == 0
    assert again["summaries_existing"] == 2
    assert again["plan_items_created"] == 0
    assert again["plan_items_existing"] == 2

    legacy_parent = await planner_summaries.get_summary(database, parent["id"], actor=admin)
    assert legacy_parent.content == parent["content"]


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
            assert version.value == SCHEMA_VERSION == "16"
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
        assert await reviews.get_review_for_period(migrated, period["id"], actor=actor) is None
        summary = await reviews.save_summary(migrated, period["id"], "## 输出\n内容", actor=actor)
        assert summary["has_summary"] is True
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
            assert version.value == SCHEMA_VERSION == "16"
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


def test_schema_version_bumped_for_static_summary_domain() -> None:
    assert SCHEMA_VERSION == "16"


async def test_v12_reviews_migrate_to_static_summaries_and_processes(config) -> None:
    import json
    import sqlite3

    db = await Database.open(config)
    admin = await access.ensure_default_admin(db)
    periods_by_key = {}
    for kind, key in (
        ("week", "2026-W47"),
        ("week", "2026-W48"),
        ("week", "2026-W49"),
        ("week", "2026-W50"),
        ("week", "2026-W51"),
    ):
        row = await periods.ensure_period(db, kind, key, actor=admin)
        periods_by_key[key] = row["id"]
    await db.close()

    conn = sqlite3.connect(config.database_path)
    try:
        conn.executescript(
            """
            DROP TABLE review_summary_revisions;
            DROP TABLE review_processes;
            DROP TABLE reviews;
            CREATE TABLE reviews (
                id VARCHAR(40) NOT NULL,
                owner_id VARCHAR(40) NOT NULL,
                actor_id VARCHAR(40) NOT NULL,
                period_id VARCHAR(40) NOT NULL,
                intent TEXT NOT NULL,
                input_summary TEXT NOT NULL,
                output_text TEXT NOT NULL,
                change_did TEXT NOT NULL,
                change_self TEXT NOT NULL,
                next_steps TEXT NOT NULL,
                markdown TEXT NOT NULL,
                status VARCHAR(16) NOT NULL,
                ai_meta JSON NOT NULL,
                generated_at VARCHAR(40),
                confirmed_at VARCHAR(40),
                edited_at VARCHAR(40),
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_reviews_period UNIQUE (period_id)
            );
            UPDATE schema_meta SET value='12' WHERE key='schema_version';
            """
        )
        rows = [
            (
                "rev_confirmed",
                periods_by_key["2026-W47"],
                "confirmed",
                "## 输出\n已确认输出",
                json.dumps({}),
            ),
            (
                "rev_fields",
                periods_by_key["2026-W48"],
                "confirmed",
                "",
                json.dumps({}),
            ),
            (
                "rev_legacy_adapter",
                periods_by_key["2026-W49"],
                "draft",
                "",
                json.dumps({"legacy": {"legacy_content": "# 旧适配器总结\n\n内容"}}),
            ),
            (
                "rev_draft",
                periods_by_key["2026-W50"],
                "draft",
                "草稿 Markdown 不应成为总结",
                json.dumps(
                    {
                        "review_chat": {
                            "messages": [{"role": "user", "content": "过程消息"}],
                            "draft": {"sections": [], "gaps": [], "next_steps": []},
                        }
                    }
                ),
            ),
            (
                "rev_skipped",
                periods_by_key["2026-W51"],
                "skipped",
                "",
                json.dumps({}),
            ),
        ]
        for rid, pid, status, markdown, meta in rows:
            conn.execute(
                "INSERT INTO reviews (id, owner_id, actor_id, period_id, intent, input_summary, "
                "output_text, change_did, change_self, next_steps, markdown, status, ai_meta, "
                "generated_at, confirmed_at, edited_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rid,
                    admin.id,
                    admin.id,
                    pid,
                    "旧意图" if rid == "rev_fields" else "",
                    "旧输入" if rid == "rev_fields" else "",
                    "旧输出字段" if rid == "rev_fields" else "",
                    "",
                    "",
                    "旧下一步" if rid == "rev_fields" else "",
                    markdown,
                    status,
                    meta,
                    None,
                    "2026-12-01T00:00:00+00:00" if status == "confirmed" else None,
                    None,
                    "2026-12-01T00:00:00+00:00",
                    "2026-12-02T00:00:00+00:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None and version.value == "16"
            columns = {
                row[1] for row in (await session.execute(text("PRAGMA table_info(reviews)"))).all()
            }
            assert "status" not in columns and "confirmed_at" not in columns
        # Confirmed, fields-fallback, and legacy-adapter drafts become static summaries.
        p47 = await periods.get_period(migrated, periods_by_key["2026-W47"], actor=admin)
        s47 = await reviews.get_review_for_period(migrated, p47.id, actor=admin)
        assert s47 is not None and s47["markdown"] == "## 输出\n已确认输出"
        p48 = await periods.get_period(migrated, periods_by_key["2026-W48"], actor=admin)
        s48 = await reviews.get_review_for_period(migrated, p48.id, actor=admin)
        assert s48 is not None and "## 输出" in s48["markdown"]
        assert "旧输出字段" in s48["markdown"]
        p49 = await periods.get_period(migrated, periods_by_key["2026-W49"], actor=admin)
        s49 = await reviews.get_review_for_period(migrated, p49.id, actor=admin)
        assert s49 is not None and s49["markdown"] == "# 旧适配器总结\n\n内容"
        # Plain draft becomes process state only; skipped becomes skip marker; no summary.
        p50 = await periods.get_period(migrated, periods_by_key["2026-W50"], actor=admin)
        assert await reviews.get_review_for_period(migrated, p50.id, actor=admin) is None
        process50 = await review_process.get_process_for_period(migrated, p50.id, actor=admin)
        assert process50 is not None
        assert process50["state"]["messages"][0]["content"] == "过程消息"
        p51 = await periods.get_period(migrated, periods_by_key["2026-W51"], actor=admin)
        assert await reviews.get_review_for_period(migrated, p51.id, actor=admin) is None
        process51 = await review_process.get_process_for_period(migrated, p51.id, actor=admin)
        assert process51 is not None and process51["skipped_at"] is not None
    finally:
        await migrated.close()


async def test_v13_parent_links_repaired_for_majority_month_and_decisions(config) -> None:
    db = await Database.open(config)
    try:
        admin = await access.ensure_default_admin(db)
        w49 = await periods.ensure_period(db, "week", "2026-W49", actor=admin)
        dec = await periods.ensure_period(db, "month", "2026-12", actor=admin)
        nov = await periods.ensure_period(db, "month", "2026-11", actor=admin)
        w13 = await periods.ensure_period(db, "week", "2027-W13", actor=admin)
        await periods.ensure_period(db, "month", "2027-03", actor=admin)
        await periods.ensure_period(db, "month", "2027-04", actor=admin)
        # Explicit decision must win over the majority-month default on repair.
        await periods.set_boundary_decision(
            db, child_kind="week", child_key="2027-W13", decision="prev", actor=admin
        )
        # Simulate stale v13 derived parent pointers (old Monday-month default).
        async with db.session() as session:
            await session.execute(
                text("UPDATE periods SET parent_key='2026-11', parent_id=:nov WHERE id=:w49"),
                {"nov": nov["id"], "w49": w49["id"]},
            )
            await session.execute(
                text("UPDATE periods SET parent_key='2027-04' WHERE id=:w13"),
                {"w13": w13["id"]},
            )
            await session.execute(
                text("UPDATE schema_meta SET value='13' WHERE key='schema_version'")
            )
            await session.commit()
    finally:
        await db.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None and version.value == "16"
        fixed49 = await periods.get_period(migrated, w49["id"], actor=admin)
        assert fixed49.parent_key == "2026-12"
        assert fixed49.parent_id == dec["id"]
        fixed13 = await periods.get_period(migrated, w13["id"], actor=admin)
        assert fixed13.parent_key == "2027-03"
        # Child dates and summaries untouched by derived-link repair.
        assert (fixed49.start_date, fixed49.end_date) == ("2026-11-30", "2026-12-06")
        assert (fixed13.start_date, fixed13.end_date) == ("2027-03-29", "2027-04-04")
    finally:
        await migrated.close()


async def test_legacy_month_parent_summaries_map_by_majority_month(database) -> None:
    admin = await access.ensure_default_admin(database)
    week_rows = [
        ("2026-W42", "2026-10-12", "2026-10-18"),
        ("2026-W43", "2026-10-19", "2026-10-25"),
        ("2026-W44", "2026-10-26", "2026-11-01"),
        ("2026-W45", "2026-11-02", "2026-11-08"),
        ("2026-W46", "2026-11-09", "2026-11-15"),
        ("2026-W47", "2026-11-16", "2026-11-22"),
        ("2026-W48", "2026-11-23", "2026-11-29"),
    ]
    for label, start, end in week_rows:
        await planner_summaries.create_standalone_summary(
            database,
            title=f"{label} 周总结",
            period_start=start,
            period_end=end,
            content=f"# {label}\n\n周内容",
            actor=admin,
        )
    october = await planner_summaries.create_standalone_summary(
        database,
        title="2026年10月总结",
        period_start="2026-10-12",
        period_end="2026-11-01",
        content="# 2026年10月总结\n\n十月正文",
        actor=admin,
    )
    november = await planner_summaries.create_standalone_summary(
        database,
        title="2026年11月总结",
        period_start="2026-11-02",
        period_end="2026-11-29",
        content="# 2026年11月总结\n\n十一月正文",
        actor=admin,
    )
    january = await planner_summaries.create_standalone_summary(
        database,
        title="月度汇总",
        period_start="2027-01-04",
        period_end="2027-01-31",
        content="# 2027年1月总结\n\n一月正文",
        actor=admin,
    )
    mismatch = await planner_summaries.create_standalone_summary(
        database,
        title="2026年9月总结",
        period_start="2026-12-03",
        period_end="2026-12-11",
        content="标题月份与区间不一致",
        actor=admin,
    )
    custom = await planner_summaries.create_standalone_summary(
        database,
        title="自定义区间",
        period_start="2026-12-15",
        period_end="2026-12-22",
        content="普通自定义区间",
        actor=admin,
    )
    async with database.session() as session:
        await session.execute(
            text("UPDATE planner_summaries SET period_kind='month' WHERE id=:id"),
            {"id": november["id"]},
        )
        await session.execute(
            text("UPDATE planner_summaries SET period_kind='month' WHERE id=:id"),
            {"id": january["id"]},
        )
        await session.commit()

    report = await period_migration.legacy_report(database, actor=admin)
    skipped_reasons = {item["id"]: item["reason"] for item in report["summaries_skipped"]}
    assert skipped_reasons[mismatch["id"]] == "month_mismatch"
    assert skipped_reasons[custom["id"]] == "custom_interval"
    planned = {item["id"]: item for item in report["planned"]}
    assert planned[october["id"]]["kind"] == "month"
    assert planned[october["id"]]["key"] == "2026-10"
    assert planned[october["id"]]["mapping_reason"] == "month_majority"
    assert planned[november["id"]]["key"] == "2026-11"
    assert planned[january["id"]]["kind"] == "month"
    assert planned[january["id"]]["key"] == "2027-01"

    result = await period_migration.migrate_legacy_summaries(database, actor=admin, apply=True)
    assert result["summaries_created"] == 10
    assert {item["id"] for item in result["skipped"]} == {mismatch["id"], custom["id"]}

    oct_period = await periods.get_period_by_key(database, "month", "2026-10", actor=admin)
    nov_period = await periods.get_period_by_key(database, "month", "2026-11", actor=admin)
    assert oct_period is not None and nov_period is not None
    # Rollup spans of migrated month periods match the legacy child-week union.
    assert (oct_period.start_date, oct_period.end_date) == ("2026-10-12", "2026-11-01")
    assert (nov_period.start_date, nov_period.end_date) == ("2026-11-02", "2026-11-29")
    q4 = await periods.get_period_by_key(database, "quarter", "2026-Q4", actor=admin)
    year = await periods.get_period_by_key(database, "year", "2026", actor=admin)
    assert q4 is not None and (q4.start_date, q4.end_date) == ("2026-10-12", "2026-11-29")
    assert year is not None and (year.start_date, year.end_date) == ("2026-10-12", "2026-11-29")

    oct_summary = await reviews.get_review_for_period(database, oct_period.id, actor=admin)
    nov_summary = await reviews.get_review_for_period(database, nov_period.id, actor=admin)
    assert oct_summary is not None
    assert oct_summary["markdown"] == october["content"]
    legacy_meta = oct_summary["ai_meta"]["legacy"]
    assert legacy_meta["legacy_period_kind"] == "custom"
    assert legacy_meta["legacy_period_start"] == "2026-10-12"
    assert legacy_meta["legacy_period_end"] == "2026-11-01"
    assert legacy_meta["mapped_kind"] == "month"
    assert legacy_meta["mapped_key"] == "2026-10"
    assert legacy_meta["mapping_reason"] == "month_majority"
    assert nov_summary is not None
    assert nov_summary["markdown"] == november["content"]
    assert nov_summary["ai_meta"]["legacy"]["mapped_key"] == "2026-11"
    assert nov_summary["ai_meta"]["legacy"]["legacy_period_kind"] == "month"

    # Re-run is idempotent and does not duplicate/overwrite summaries.
    again = await period_migration.migrate_legacy_summaries(database, actor=admin, apply=True)
    assert again["summaries_created"] == 0
    assert again["summaries_existing"] == 10
    assert again["conflicts"] == []


async def test_v14_period_spans_recomputed_to_rollup_children(config) -> None:
    db = await Database.open(config)
    try:
        admin = await access.ensure_default_admin(db)
        block = await periods.ensure_period(
            db, "multi_year", length=5, start_year=2026, actor=admin
        )
        week = await periods.ensure_period(db, "week", "2026-W51", actor=admin)
        await periods.ensure_period(db, "month", "2026-12", actor=admin)
        await periods.ensure_period(db, "quarter", "2026-Q4", actor=admin)
        await periods.ensure_period(db, "year", "2026", actor=admin)
        summary = await reviews.save_summary(db, str(week["id"]), "# W51\n\n保留内容", actor=admin)
        # Simulate v14 data: natural calendar bounds stored on parent periods.
        async with db.session() as session:
            await session.execute(
                text(
                    "UPDATE periods SET start_date='2026-12-01', end_date='2026-12-31' WHERE id=:id"
                ),
                {"id": (await periods.ensure_period(db, "month", "2026-12", actor=admin))["id"]},
            )
            await session.execute(
                text(
                    "UPDATE periods SET start_date='2026-10-01', end_date='2026-12-31' WHERE id=:id"
                ),
                {"id": (await periods.ensure_period(db, "quarter", "2026-Q4", actor=admin))["id"]},
            )
            await session.execute(
                text(
                    "UPDATE periods SET start_date='2026-01-01', end_date='2026-12-31' WHERE id=:id"
                ),
                {"id": (await periods.ensure_period(db, "year", "2026", actor=admin))["id"]},
            )
            await session.execute(
                text(
                    "UPDATE periods SET start_date='2026-01-01', end_date='2030-12-31' WHERE id=:id"
                ),
                {"id": block["id"]},
            )
            await session.execute(
                text("UPDATE schema_meta SET value='14' WHERE key='schema_version'")
            )
            await session.commit()
    finally:
        await db.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None and version.value == "16"
        week_start, week_end = periods.key_bounds("week", "2026-W51")
        for kind, key in (
            ("month", "2026-12"),
            ("quarter", "2026-Q4"),
            ("year", "2026"),
            ("multi_year", "2026-2030"),
        ):
            row = await periods.get_period_by_key(migrated, kind, key, actor=admin)
            assert row is not None, (kind, key)
            assert (row.start_date, row.end_date) == (
                week_start.isoformat(),
                week_end.isoformat(),
            ), kind
        kept = await reviews.get_review_for_period(migrated, str(week["id"]), actor=admin)
        assert kept is not None and kept["markdown"] == summary["markdown"]
        assert (week_start.isoformat(), week_end.isoformat()) == (
            "2026-12-14",
            "2026-12-20",
        )
    finally:
        await migrated.close()
