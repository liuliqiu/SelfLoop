from __future__ import annotations

import pytest
from sqlalchemy import text

from task_center.storage.db import SCHEMA_VERSION, Database, DatabaseError
from task_center.storage.models import SchemaMeta, Script
from task_center.timeutil import now_iso


async def test_database_reopens_existing_schema(config) -> None:
    first = await Database.open(config)
    await first.close()

    reopened = await Database.open(config)
    try:
        async with reopened.session() as session:
            row = await session.get(SchemaMeta, "schema_version")
            assert row is not None
            assert row.value == SCHEMA_VERSION
    finally:
        await reopened.close()


async def test_migrates_v1_database_and_keeps_scripts(config) -> None:
    stamp = now_iso()
    database = await Database.open(config)
    try:
        async with database.session() as session:
            session.add(
                Script(
                    id="s_migration",
                    name="migration",
                    description="",
                    executable="echo",
                    argv_template=[{"kind": "literal", "value": "hi"}],
                    params=[],
                    cwd=str(config.project_root),
                    timeout_seconds=60,
                    source_command="",
                    warnings=[],
                    version=1,
                    content_hash="",
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            await session.commit()
        await database.execute(text("DROP TABLE task_schedules"))
        await database.execute(text("UPDATE schema_meta SET value='1' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            row = await session.get(SchemaMeta, "schema_version")
            assert row is not None
            assert row.value == SCHEMA_VERSION
            script = await session.get(Script, "s_migration")
            assert script is not None
            table = await session.scalar(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='task_schedules'")
            )
            assert table == "task_schedules"
            links_table = await session.scalar(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='links'")
            )
            assert links_table == "links"
    finally:
        await migrated.close()


async def test_migrates_v2_database_and_adds_links(config) -> None:
    database = await Database.open(config)
    try:
        await database.execute(text("DROP TABLE links"))
        await database.execute(text("UPDATE schema_meta SET value='2' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            row = await session.get(SchemaMeta, "schema_version")
            assert row is not None
            assert row.value == SCHEMA_VERSION
            table = await session.scalar(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='links'")
            )
            assert table == "links"
    finally:
        await migrated.close()


async def test_unknown_schema_version_is_rejected(config) -> None:
    database = await Database.open(config)
    try:
        await database.execute(text("UPDATE schema_meta SET value='99' WHERE key='schema_version'"))
    finally:
        await database.close()

    with pytest.raises(DatabaseError):
        await Database.open(config)


async def test_migrates_v3_schedule_success_columns(config) -> None:
    database = await Database.open(config)
    try:
        await database.execute(text("DROP TABLE task_schedules"))
        await database.execute(
            text(
                """
                CREATE TABLE task_schedules (
                    task_id VARCHAR(40) PRIMARY KEY,
                    cron VARCHAR(128) NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT 1,
                    next_run_at VARCHAR(40),
                    last_fire_at VARCHAR(40),
                    last_error TEXT NOT NULL DEFAULT '',
                    allow_dangerous BOOLEAN NOT NULL DEFAULT 0,
                    created_at VARCHAR(40) NOT NULL,
                    updated_at VARCHAR(40) NOT NULL
                )
                """
            )
        )
        await database.execute(text("UPDATE schema_meta SET value='3' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            columns = {
                row[1]
                for row in (await session.execute(text("PRAGMA table_info(task_schedules)"))).all()
            }
            assert {"success_policy", "last_success_at"} <= columns
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION
    finally:
        await migrated.close()


async def test_migrates_v4_database_and_adds_planner_tables(config) -> None:
    database = await Database.open(config)
    try:
        await database.execute(text("DROP TABLE planner_entries"))
        await database.execute(text("DROP TABLE planner_summaries"))
        await database.execute(text("DROP TABLE planner_meta"))
        await database.execute(text("UPDATE schema_meta SET value='4' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION
            for table in ("planner_entries", "planner_summaries", "planner_meta"):
                name = await session.scalar(
                    text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name"),
                    {"name": table},
                )
                assert name == table
    finally:
        await migrated.close()
