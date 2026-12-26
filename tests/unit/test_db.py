from __future__ import annotations

import json as _json
import sqlite3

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
        from task_center.services import access

        owner = await access.ensure_default_admin(database)
        async with database.session() as session:
            session.add(
                Script(
                    id="s_migration",
                    owner_id=owner.id,
                    actor_id=owner.id,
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


_V6_STATEMENTS = [
    "DROP TABLE IF EXISTS runs",
    "DROP TABLE IF EXISTS task_schedules",
    "DROP TABLE IF EXISTS tasks",
    "DROP TABLE IF EXISTS scripts",
    """CREATE TABLE scripts (
        id VARCHAR(40) NOT NULL PRIMARY KEY,
        name VARCHAR(128) COLLATE NOCASE NOT NULL UNIQUE,
        description TEXT NOT NULL,
        executable VARCHAR(512) NOT NULL,
        argv_template JSON NOT NULL,
        params JSON NOT NULL,
        cwd TEXT NOT NULL,
        timeout_seconds INTEGER NOT NULL,
        source_command TEXT NOT NULL,
        warnings JSON NOT NULL,
        version INTEGER NOT NULL,
        content_hash VARCHAR(64) NOT NULL,
        archived_at VARCHAR(40),
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        last_run_at VARCHAR(40),
        run_count INTEGER NOT NULL
    )""",
    """CREATE TABLE tasks (
        id VARCHAR(40) NOT NULL PRIMARY KEY,
        name VARCHAR(128) COLLATE NOCASE NOT NULL UNIQUE,
        description TEXT NOT NULL,
        script_id VARCHAR(40) NOT NULL REFERENCES scripts(id) ON DELETE RESTRICT,
        params JSON NOT NULL,
        archived_at VARCHAR(40),
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        last_run_at VARCHAR(40),
        run_count INTEGER NOT NULL
    )""",
    """CREATE TABLE task_schedules (
        task_id VARCHAR(40) NOT NULL PRIMARY KEY
            REFERENCES tasks(id) ON DELETE CASCADE,
        cron VARCHAR(128) NOT NULL,
        enabled BOOLEAN NOT NULL,
        next_run_at VARCHAR(40),
        last_fire_at VARCHAR(40),
        last_error TEXT NOT NULL,
        allow_dangerous BOOLEAN NOT NULL,
        success_policy VARCHAR(32) DEFAULT 'keep' NOT NULL,
        last_success_at VARCHAR(40),
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL
    )""",
    """CREATE TABLE runs (
        id VARCHAR(40) NOT NULL PRIMARY KEY,
        script_id VARCHAR(40) NOT NULL REFERENCES scripts(id) ON DELETE RESTRICT,
        task_id VARCHAR(40) REFERENCES tasks(id) ON DELETE SET NULL,
        script_version INTEGER NOT NULL,
        script_name VARCHAR(128) NOT NULL,
        task_name VARCHAR(128),
        params JSON NOT NULL,
        definition JSON NOT NULL,
        argv JSON NOT NULL,
        command_preview TEXT NOT NULL,
        cwd TEXT NOT NULL,
        status VARCHAR(20) NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        started_at VARCHAR(40),
        finished_at VARCHAR(40),
        duration_ms INTEGER,
        pid INTEGER,
        exit_code INTEGER,
        term_signal INTEGER,
        error_type VARCHAR(32),
        error_message TEXT,
        stdout_path TEXT,
        stderr_path TEXT,
        stdout_bytes INTEGER NOT NULL,
        stderr_bytes INTEGER NOT NULL,
        stdout_lines INTEGER NOT NULL,
        stderr_lines INTEGER NOT NULL,
        stdout_truncated INTEGER NOT NULL,
        stderr_truncated INTEGER NOT NULL,
        summary JSON,
        summary_text TEXT,
        cancel_requested_at VARCHAR(40),
        requested_from VARCHAR(16) NOT NULL
    )""",
]


def _raw_connect(config) -> sqlite3.Connection:
    return sqlite3.connect(str(config.database_path))


def _downgrade_tables_raw(config, target_version: str, *, drop_auth: bool = False) -> None:
    conn = _raw_connect(config)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        for statement in _V6_STATEMENTS:
            conn.execute(statement)
        if drop_auth:
            conn.execute("DROP TABLE IF EXISTS sessions")
            conn.execute("DROP TABLE IF EXISTS api_tokens")
            conn.execute("DROP TABLE IF EXISTS users")
        conn.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'", (target_version,))
        conn.commit()
    finally:
        conn.close()


def _insert_legacy_rows_raw(config) -> None:
    conn = _raw_connect(config)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        stamp = now_iso()
        conn.execute(
            "INSERT INTO scripts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "s_legacy",
                "legacy script",
                "",
                "echo",
                _json.dumps([{"kind": "literal", "value": "hi"}]),
                "[]",
                str(config.project_root),
                60,
                "",
                "[]",
                1,
                "",
                None,
                stamp,
                stamp,
                None,
                0,
            ),
        )
        conn.execute(
            "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("t_legacy", "legacy task", "", "s_legacy", "{}", None, stamp, stamp, None, 0),
        )
        conn.execute(
            "INSERT INTO task_schedules VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "t_legacy",
                "0 7 * * *",
                1,
                None,
                None,
                "",
                0,
                "keep",
                None,
                stamp,
                stamp,
            ),
        )
        placeholders = ",".join("?" for _ in range(33))
        conn.execute(
            f"INSERT INTO runs VALUES ({placeholders})",
            (
                "r_legacy",
                "s_legacy",
                "t_legacy",
                1,
                "legacy script",
                "legacy task",
                "{}",
                "{}",
                "[]",
                "",
                str(config.project_root),
                "success",
                stamp,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                0,
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                None,
                "web",
            ),
        )
        conn.commit()
    finally:
        conn.close()


async def _assert_current_legacy(config, owner_id: str) -> None:
    from task_center.services import access, auth

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION == "16"
            for table in ("scripts", "tasks", "task_schedules", "runs"):
                columns = {
                    row[1]
                    for row in (await session.execute(text(f"PRAGMA table_info({table})"))).all()
                }
                assert {"owner_id", "actor_id"} <= columns
                row = (
                    await session.execute(text(f"SELECT owner_id, actor_id FROM {table} LIMIT 1"))
                ).first()
                assert row is not None
                assert tuple(row) == (owner_id, owner_id)
            scripts_sql = str(
                await session.scalar(
                    text("SELECT sql FROM sqlite_master WHERE type='table' AND name='scripts'")
                )
            )
            tasks_sql = str(
                await session.scalar(
                    text("SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'")
                )
            )
            assert "uq_scripts_owner_name" in scripts_sql
            assert "uq_tasks_owner_name" in tasks_sql
            assert "REFERENCES users" in scripts_sql
        admin = await auth.get_user_by_name(migrated, "admin")
        assert admin is not None
        assert admin.role == "admin"
        assert (await access.ensure_default_admin(migrated)).id == owner_id
        async with migrated.write_lock, migrated.session() as session:
            await session.execute(text("DELETE FROM tasks WHERE id='t_legacy'"))
            await session.commit()
            schedule_left = await session.scalar(
                text("SELECT COUNT(*) FROM task_schedules WHERE task_id='t_legacy'")
            )
            assert schedule_left == 0
            run_task = await session.scalar(text("SELECT task_id FROM runs WHERE id='r_legacy'"))
            assert run_task is None
    finally:
        await migrated.close()


async def test_migrates_v6_database_to_current_schema_with_legacy_data(config) -> None:
    from task_center.services import auth

    database = await Database.open(config)
    try:
        admin = await auth.create_user(database, name="admin", password="pw", admin=True)
    finally:
        await database.close()
    _downgrade_tables_raw(config, "6")
    _insert_legacy_rows_raw(config)
    await _assert_current_legacy(config, admin["id"])


async def test_migrates_v5_database_to_current_schema_without_users(config) -> None:
    from task_center.services import auth

    database = await Database.open(config)
    try:
        auth_admin = await auth.create_user(database, name="oldadmin", password="pw", admin=True)
    finally:
        await database.close()
    _downgrade_tables_raw(config, "5", drop_auth=True)
    _insert_legacy_rows_raw(config)

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION == "16"
            owner_row = (
                await session.execute(
                    text("SELECT id, type, role FROM users WHERE name='admin' LIMIT 1")
                )
            ).first()
            assert owner_row is not None
            assert str(owner_row[1]) == "human"
            assert str(owner_row[2]) == "admin"
            new_owner = str(owner_row[0])
            assert new_owner != auth_admin["id"]
            script_owner = await session.scalar(
                text("SELECT owner_id FROM scripts WHERE id='s_legacy'")
            )
            assert script_owner == new_owner
            run_actor = await session.scalar(text("SELECT actor_id FROM runs WHERE id='r_legacy'"))
            assert run_actor == new_owner
    finally:
        await migrated.close()


async def test_owner_scoped_uniqueness_for_scripts(config) -> None:
    from task_center.services import auth

    database = await Database.open(config)
    try:
        alice = await auth.create_user(database, name="alice", password="pw", admin=True)
        bob = await auth.create_user(database, name="bob", password="pw")
        stamp = now_iso()
        async with database.write_lock, database.session() as session:
            for script_id, owner in (("s_a", alice["id"]), ("s_b", bob["id"])):
                await session.execute(
                    text(
                        "INSERT INTO scripts (id, owner_id, actor_id, name, description, "
                        "executable, argv_template, params, cwd, timeout_seconds, "
                        "source_command, warnings, version, content_hash, created_at, "
                        "updated_at, run_count) VALUES (:id, :owner, :owner, 'same-name', '', "
                        "'echo', '[]', '[]', :cwd, 60, '', '[]', 1, '', :stamp, :stamp, 0)"
                    ),
                    {
                        "id": script_id,
                        "owner": owner,
                        "cwd": str(config.project_root),
                        "stamp": stamp,
                    },
                )
            await session.commit()
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            async with database.write_lock, database.session() as session:
                await session.execute(
                    text(
                        "INSERT INTO scripts (id, owner_id, actor_id, name, description, "
                        "executable, argv_template, params, cwd, timeout_seconds, "
                        "source_command, warnings, version, content_hash, created_at, "
                        "updated_at, run_count) VALUES ('s_dup', :owner, :owner, 'same-name', "
                        "'' , 'echo', '[]', '[]', :cwd, 60, '', '[]', 1, '', :stamp, :stamp, 0)"
                    ),
                    {
                        "owner": alice["id"],
                        "cwd": str(config.project_root),
                        "stamp": stamp,
                    },
                )
                await session.commit()
    finally:
        await database.close()


async def test_migrates_v8_database_and_creates_collab_tables(config) -> None:
    from task_center.services import access, auth

    database = await Database.open(config)
    try:
        admin = await auth.create_user(database, name="admin", password="pw", admin=True)
        actor = await access.owner_actor(database, admin["id"])
        from task_center.services import planner_summaries

        summary = await planner_summaries.create_standalone_summary(
            database,
            title="旧数据",
            period_start="2026-12-01",
            period_end="2026-12-07",
            content="old content",
            actor=actor,
        )
        # Simulate a v8 database: drop v9 tables and roll the version back.
        for table in ("deliveries", "delivery_copies", "deliverables", "requests"):
            await database.execute(text(f"DROP TABLE {table}"))
        await database.execute(text("UPDATE schema_meta SET value='8' WHERE key='schema_version'"))
    finally:
        await database.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION == "16"
            for table in ("requests", "deliverables", "deliveries", "delivery_copies"):
                name = await session.scalar(
                    text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name"),
                    {"name": table},
                )
                assert name == table, table
            # Old data is intact after the v8 -> v9 migration.
            row = (
                await session.execute(
                    text("SELECT title, content FROM planner_summaries WHERE id=:id"),
                    {"id": summary["id"]},
                )
            ).first()
            assert row is not None
            assert tuple(row) == ("旧数据", "old content")
    finally:
        await migrated.close()


async def test_migrates_v15_database_adds_profile_columns_without_losing_users(config) -> None:
    from task_center.services import auth

    database = await Database.open(config)
    try:
        admin = await auth.create_user(database, name="admin", password="pw-admin", admin=True)
        await auth.update_user_profile(
            database, admin["id"], github_username="octocat", git_emails="a@example.com"
        )
    finally:
        await database.close()

    # Simulate a v15 schema: rebuild users without the v16 profile columns.
    conn = sqlite3.connect(str(config.database_path))
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            """
            CREATE TABLE users_v15 (
                id VARCHAR(40) NOT NULL,
                name VARCHAR(128) COLLATE NOCASE NOT NULL,
                type VARCHAR(16) NOT NULL,
                role VARCHAR(16) NOT NULL,
                status VARCHAR(16) NOT NULL,
                created_by VARCHAR(40),
                password_hash TEXT,
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                PRIMARY KEY (id),
                UNIQUE (name),
                FOREIGN KEY(created_by) REFERENCES users (id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO users_v15 (id, name, type, role, status, created_by, password_hash, "
            "created_at, updated_at) SELECT id, name, type, role, status, created_by, "
            "password_hash, created_at, updated_at FROM users"
        )
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_v15 RENAME TO users")
        conn.execute("UPDATE schema_meta SET value='15' WHERE key='schema_version'")
        conn.commit()
    finally:
        conn.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.get(SchemaMeta, "schema_version")
            assert version is not None
            assert version.value == SCHEMA_VERSION == "16"
            columns = {
                row[1] for row in (await session.execute(text("PRAGMA table_info(users)"))).all()
            }
            assert {"github_username", "git_emails"} <= columns
            row = (
                await session.execute(
                    text("SELECT id, name, github_username, git_emails FROM users LIMIT 1")
                )
            ).first()
            assert row is not None
            assert str(row[1]) == "admin"
            assert str(row[2]) == ""
            assert str(row[3]) in {"[]", ""}
        admin = await auth.get_user_by_name(migrated, "admin")
        assert admin is not None and admin.password_hash is not None
        profile = await auth.get_user_profile(migrated, admin.id)
        assert profile is not None
        assert profile["github_username"] == ""
        assert profile["git_emails"] == []
        updated = await auth.update_user_profile(
            migrated, admin.id, github_username="octocat", git_emails=["octo@example.com"]
        )
        assert updated["github_username"] == "octocat"
        assert updated["git_emails"] == ["octo@example.com"]
    finally:
        await migrated.close()
