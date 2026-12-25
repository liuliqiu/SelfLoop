"""SQLite database setup and helpers."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event, insert, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from task_center import __version__
from task_center.config import Config
from task_center.storage.models import Base, SchemaMeta
from task_center.timeutil import now_iso

SCHEMA_VERSION = "12"

_OWNED_TABLES = ("scripts", "tasks", "task_schedules", "runs")
_REVIEW_OWNED_TABLES = ("planner_entries", "planner_summaries", "planner_meta", "links")

_PLANNER_ENTRIES_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    entry_date VARCHAR(10) NOT NULL,
    tag VARCHAR(80) NOT NULL,
    start_time VARCHAR(5),
    end_time VARCHAR(5),
    content TEXT NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_PLANNER_SUMMARIES_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    title VARCHAR(200) NOT NULL,
    period_kind VARCHAR(16) NOT NULL,
    period_start VARCHAR(10) NOT NULL,
    period_end VARCHAR(10) NOT NULL,
    parent_id VARCHAR(40),
    content TEXT NOT NULL,
    source VARCHAR(16) NOT NULL,
    meta JSON NOT NULL,
    generated_at VARCHAR(40),
    edited_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_planner_summaries_owner_period
        UNIQUE (owner_id, period_start, period_end),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT,
    FOREIGN KEY(parent_id) REFERENCES planner_summaries (id) ON DELETE SET NULL
)
"""

_PLANNER_META_DDL = """
CREATE TABLE {name} (
    owner_id VARCHAR(40) NOT NULL,
    key VARCHAR(64) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    value TEXT NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (owner_id, key),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_LINKS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    click_count INTEGER NOT NULL,
    first_clicked_at VARCHAR(40),
    last_clicked_at VARCHAR(40),
    PRIMARY KEY (id),
    CONSTRAINT uq_links_owner_url_source UNIQUE (owner_id, url, source),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""


def _ensure_v12_columns(conn: Any) -> None:
    """Add v12 additive columns (review Markdown result, planner card provenance)."""
    reviews_columns = _table_columns(conn, "reviews")
    if reviews_columns and "markdown" not in reviews_columns:
        conn.exec_driver_sql("ALTER TABLE reviews ADD COLUMN markdown TEXT NOT NULL DEFAULT ''")
    entry_columns = _table_columns(conn, "planner_entries")
    if entry_columns and "source" not in entry_columns:
        conn.exec_driver_sql(
            "ALTER TABLE planner_entries ADD COLUMN source JSON NOT NULL DEFAULT '{}'"
        )


_REVIEW_DDL = {
    "planner_entries": _PLANNER_ENTRIES_DDL,
    "planner_summaries": _PLANNER_SUMMARIES_DDL,
    "planner_meta": _PLANNER_META_DDL,
    "links": _LINKS_DDL,
}

_REVIEW_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_planner_entries_owner_id ON planner_entries (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_planner_entries_entry_date ON planner_entries (entry_date)",
    "CREATE INDEX IF NOT EXISTS ix_planner_entries_tag ON planner_entries (tag)",
    "CREATE INDEX IF NOT EXISTS ix_planner_summaries_owner_id ON planner_summaries (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_planner_summaries_parent_id ON planner_summaries (parent_id)",
    "CREATE INDEX IF NOT EXISTS ix_links_owner_id ON links (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_links_last_clicked_at ON links (last_clicked_at)",
    "CREATE INDEX IF NOT EXISTS ix_link_clicks_owner_id ON link_clicks (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_link_clicks_link_id ON link_clicks (link_id)",
    "CREATE INDEX IF NOT EXISTS ix_link_clicks_clicked_at ON link_clicks (clicked_at)",
)

_REVIEW_FALLBACK_COLUMNS: dict[str, dict[str, str]] = {
    "planner_entries": {
        "content": "''",
        "source": "'{}'",
        "created_at": "''",
        "updated_at": "''",
    },
    "planner_summaries": {
        "content": "''",
        "source": "'manual'",
        "meta": "'{}'",
        "created_at": "''",
        "updated_at": "''",
    },
    "planner_meta": {"value": "''", "updated_at": "''"},
    "links": {
        "title": "''",
        "source": "''",
        "created_at": "''",
        "click_count": "0",
    },
}

_SCRIPTS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    name VARCHAR(128) COLLATE NOCASE NOT NULL,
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
    run_count INTEGER NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_scripts_owner_name UNIQUE (owner_id, name),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_TASKS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    name VARCHAR(128) COLLATE NOCASE NOT NULL,
    description TEXT NOT NULL,
    script_id VARCHAR(40) NOT NULL,
    params JSON NOT NULL,
    archived_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    last_run_at VARCHAR(40),
    run_count INTEGER NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tasks_owner_name UNIQUE (owner_id, name),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT,
    FOREIGN KEY(script_id) REFERENCES scripts (id) ON DELETE RESTRICT
)
"""

_TASK_SCHEDULES_DDL = """
CREATE TABLE {name} (
    task_id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    cron VARCHAR(128) NOT NULL,
    enabled BOOLEAN NOT NULL,
    next_run_at VARCHAR(40),
    last_fire_at VARCHAR(40),
    last_error TEXT NOT NULL,
    allow_dangerous BOOLEAN NOT NULL,
    success_policy VARCHAR(32) DEFAULT 'keep' NOT NULL,
    last_success_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (task_id),
    FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_RUNS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    script_id VARCHAR(40) NOT NULL,
    task_id VARCHAR(40),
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
    requested_from VARCHAR(16) NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT,
    FOREIGN KEY(script_id) REFERENCES scripts (id) ON DELETE RESTRICT,
    FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL
)
"""

_NEW_DDL = {
    "scripts": _SCRIPTS_DDL,
    "tasks": _TASKS_DDL,
    "task_schedules": _TASK_SCHEDULES_DDL,
    "runs": _RUNS_DDL,
}

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_scripts_owner_id ON scripts (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_owner_id ON tasks (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_script_id ON tasks (script_id)",
    "CREATE INDEX IF NOT EXISTS ix_task_schedules_owner_id ON task_schedules (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_task_schedules_next_run_at ON task_schedules (next_run_at)",
    "CREATE INDEX IF NOT EXISTS ix_runs_owner_id ON runs (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_script_id ON runs (script_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_task_id ON runs (task_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_status ON runs (status)",
    "CREATE INDEX IF NOT EXISTS ix_runs_created_at ON runs (created_at)",
)

_FALLBACK_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "scripts": [
        ("description", "''"),
        ("executable", "''"),
        ("argv_template", "'[]'"),
        ("params", "'[]'"),
        ("cwd", "''"),
        ("timeout_seconds", "3600"),
        ("source_command", "''"),
        ("warnings", "'[]'"),
        ("version", "1"),
        ("content_hash", "''"),
        ("created_at", "''"),
        ("updated_at", "''"),
        ("run_count", "0"),
    ],
    "tasks": [
        ("description", "''"),
        ("params", "'{}'"),
        ("created_at", "''"),
        ("updated_at", "''"),
        ("run_count", "0"),
    ],
    "task_schedules": [
        ("cron", "'* * * * *'"),
        ("enabled", "1"),
        ("last_error", "''"),
        ("allow_dangerous", "0"),
        ("success_policy", "'keep'"),
        ("created_at", "''"),
        ("updated_at", "''"),
    ],
    "runs": [
        ("script_version", "1"),
        ("script_name", "''"),
        ("params", "'{}'"),
        ("definition", "'{}'"),
        ("argv", "'[]'"),
        ("command_preview", "''"),
        ("cwd", "''"),
        ("status", "'failed'"),
        ("created_at", "''"),
        ("stdout_bytes", "0"),
        ("stderr_bytes", "0"),
        ("stdout_lines", "0"),
        ("stderr_lines", "0"),
        ("stdout_truncated", "0"),
        ("stderr_truncated", "0"),
        ("requested_from", "'web'"),
    ],
}


class DatabaseError(RuntimeError):
    pass


def _ensure_schedule_success_columns(conn: Any) -> None:
    """Add v4 schedule columns without rebuilding existing tables."""
    columns = {str(row[1]) for row in conn.exec_driver_sql("PRAGMA table_info(task_schedules)")}
    if "success_policy" not in columns:
        conn.exec_driver_sql(
            "ALTER TABLE task_schedules "
            "ADD COLUMN success_policy VARCHAR(32) NOT NULL DEFAULT 'keep'"
        )
    if "last_success_at" not in columns:
        conn.exec_driver_sql("ALTER TABLE task_schedules ADD COLUMN last_success_at VARCHAR(40)")


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _table_exists(conn: Any, table: str) -> bool:
    row = conn.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).first()
    return row is not None


def _table_columns(conn: Any, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(row[1]) for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}


def _table_sql(conn: Any, table: str) -> str:
    row = conn.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).first()
    return str(row[0] or "") if row is not None else ""


def _default_owner_id(conn: Any) -> str:
    """Return the default human admin id, creating/using one if needed."""
    row = conn.exec_driver_sql(
        "SELECT id FROM users WHERE type='human' AND role='admin' "
        "ORDER BY created_at ASC, id ASC LIMIT 1"
    ).first()
    if row is not None:
        return str(row[0])
    existing = conn.exec_driver_sql(
        "SELECT id, role FROM users WHERE type='human' AND lower(name)='admin' LIMIT 1"
    ).first()
    if existing is not None:
        conn.exec_driver_sql(
            "UPDATE users SET role='admin', updated_at=? WHERE id=?",
            (now_iso(), str(existing[0])),
        )
        return str(existing[0])
    owner_id = f"u_{secrets.token_hex(8)}"
    stamp = now_iso()
    conn.exec_driver_sql(
        "INSERT INTO users (id, name, type, role, status, created_by, password_hash, "
        "created_at, updated_at) VALUES (?, 'admin', 'human', 'admin', 'active', NULL, NULL, ?, ?)",
        (owner_id, stamp, stamp),
    )
    return owner_id


def _table_is_v7(conn: Any, table: str) -> bool:
    columns = _table_columns(conn, table)
    if not {"owner_id", "actor_id"} <= columns:
        return False
    sql = _table_sql(conn, table)
    if "REFERENCES users" not in sql:
        return False
    if table == "scripts":
        return "uq_scripts_owner_name" in sql
    if table == "tasks":
        return "uq_tasks_owner_name" in sql
    return True


def _migrate_v7_ownership(conn: Any) -> None:
    """Add owner_id/actor_id, backfill old data to default admin, adjust uniques."""
    if all(_table_is_v7(conn, table) for table in _OWNED_TABLES):
        return
    default_owner = _default_owner_id(conn)
    literals = {table: _sql_literal(default_owner) for table in _OWNED_TABLES}
    old_columns = {table: _table_columns(conn, table) for table in _OWNED_TABLES}

    # Rename old tables first so SQLite keeps old cross-references pointing at
    # the ``_old_*`` names; the new tables can then reference the final names.
    for table in _OWNED_TABLES:
        if _table_exists(conn, table):
            conn.exec_driver_sql(f"ALTER TABLE {table} RENAME TO _old_{table}")

    for table in _OWNED_TABLES:
        conn.exec_driver_sql(_NEW_DDL[table].format(name=table))

    def copy_columns(table: str) -> tuple[list[str], list[str]]:
        target_columns = [
            str(row[1]) for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")
        ]
        available = old_columns[table]
        owners = (
            f"COALESCE(NULLIF(owner_id, ''), {literals[table]})"
            if "owner_id" in available
            else literals[table]
        )
        actors = (
            f"COALESCE(NULLIF(actor_id, ''), {literals[table]})"
            if "actor_id" in available
            else owners
        )
        names: list[str] = []
        selects: list[str] = []
        for column in target_columns:
            if column == "owner_id":
                names.append("owner_id")
                selects.append(owners)
            elif column == "actor_id":
                names.append("actor_id")
                selects.append(actors)
            elif column in available:
                names.append(f'"{column}"')
                selects.append(f'"{column}"')
            else:
                fallback = dict(_FALLBACK_COLUMNS.get(table, [])).get(column)
                if fallback is None:
                    continue
                names.append(f'"{column}"')
                selects.append(fallback)
        return names, selects

    for table in ("scripts", "tasks", "task_schedules", "runs"):
        if not old_columns[table]:
            continue
        names, selects = copy_columns(table)
        conn.exec_driver_sql(
            f"INSERT INTO {table} ({', '.join(names)}) "
            f"SELECT {', '.join(selects)} FROM _old_{table}"
        )

    for table in ("runs", "task_schedules", "tasks", "scripts"):
        if _table_exists(conn, f"_old_{table}"):
            conn.exec_driver_sql(f"DROP TABLE _old_{table}")
    for statement in _INDEX_SQL:
        conn.exec_driver_sql(statement)


def _planner_meta_primary_key(conn: Any, table: str) -> list[str]:
    rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").all()
    ordered = sorted(rows, key=lambda row: int(row[5] or 0))
    return [str(row[1]) for row in ordered if int(row[5] or 0)]


def _table_is_v8_review(conn: Any, table: str) -> bool:
    columns = _table_columns(conn, table)
    if not {"owner_id", "actor_id"} <= columns:
        return False
    sql = _table_sql(conn, table)
    if "REFERENCES users" not in sql:
        return False
    if table == "planner_summaries":
        return "uq_planner_summaries_owner_period" in sql
    if table == "links":
        return "uq_links_owner_url_source" in sql
    if table == "planner_meta":
        return _planner_meta_primary_key(conn, table) == ["owner_id", "key"]
    return True


def _migrate_v8_review_ownership(conn: Any) -> None:
    """Add owner_id/actor_id to review/link tables and scope their unique keys."""
    if all(_table_is_v8_review(conn, table) for table in _REVIEW_OWNED_TABLES):
        return
    default_owner = _default_owner_id(conn)
    literal = _sql_literal(default_owner)
    old_columns = {table: _table_columns(conn, table) for table in _REVIEW_OWNED_TABLES}

    for table in _REVIEW_OWNED_TABLES:
        if _table_exists(conn, table):
            conn.exec_driver_sql(f"ALTER TABLE {table} RENAME TO _old_{table}")

    for table in _REVIEW_OWNED_TABLES:
        conn.exec_driver_sql(_REVIEW_DDL[table].format(name=table))

    conn.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
    try:
        for table in _REVIEW_OWNED_TABLES:
            available = old_columns[table]
            if not available:
                continue
            target_columns = [
                str(row[1]) for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")
            ]
            owners = (
                f"COALESCE(NULLIF(owner_id, ''), {literal})" if "owner_id" in available else literal
            )
            actors = (
                f"COALESCE(NULLIF(actor_id, ''), {literal})" if "actor_id" in available else owners
            )
            names: list[str] = []
            selects: list[str] = []
            for column in target_columns:
                if column == "owner_id":
                    names.append("owner_id")
                    selects.append(owners)
                elif column == "actor_id":
                    names.append("actor_id")
                    selects.append(actors)
                elif column in available:
                    names.append(f'"{column}"')
                    selects.append(f'"{column}"')
                else:
                    fallback = _REVIEW_FALLBACK_COLUMNS.get(table, {}).get(column)
                    if fallback is None:
                        continue
                    names.append(f'"{column}"')
                    selects.append(fallback)
            conn.exec_driver_sql(
                f"INSERT INTO {table} ({', '.join(names)}) "
                f"SELECT {', '.join(selects)} FROM _old_{table}"
            )
    finally:
        conn.exec_driver_sql("PRAGMA defer_foreign_keys = OFF")

    for table in ("planner_summaries", "planner_entries", "planner_meta", "links"):
        if _table_exists(conn, f"_old_{table}"):
            conn.exec_driver_sql(f"DROP TABLE _old_{table}")
    for statement in _REVIEW_INDEX_SQL:
        conn.exec_driver_sql(statement)


class Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.session_factory = async_sessionmaker(engine, expire_on_commit=False)
        self.write_lock = asyncio.Lock()

    @classmethod
    async def open(cls, config: Config) -> Database:
        config.ensure_dirs()
        engine = create_async_engine(
            config.db_url,
            connect_args={"timeout": 10},
            pool_pre_ping=True,
        )

        @event.listens_for(engine.sync_engine, "connect")
        def _set_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = NORMAL")
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.close()

        db = cls(engine)
        await db._init_schema()
        return db

    async def _init_schema(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            result = await conn.execute(
                select(SchemaMeta.value).where(SchemaMeta.key == "schema_version")
            )
            version = result.scalar_one_or_none()
            if version is None:
                await conn.execute(
                    insert(SchemaMeta),
                    [
                        {"key": "schema_version", "value": SCHEMA_VERSION},
                        {"key": "app_version", "value": __version__},
                        {"key": "created_at", "value": now_iso()},
                    ],
                )
            elif version in {"1", "2", "3"}:
                await conn.run_sync(_ensure_schedule_success_columns)
                await conn.run_sync(_migrate_v7_ownership)
                await conn.run_sync(_migrate_v8_review_ownership)
                await conn.run_sync(_ensure_v12_columns)
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "schema_version")
                    .values(value=SCHEMA_VERSION)
                )
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "app_version")
                    .values(value=__version__)
                )
            elif version in {"4", "5", "6", "7", "8", "9", "10", "11"}:
                # v5 planner tables, v6 auth tables, v7 automation ownership,
                # v8 review/link/uploads ownership, v9 collaboration tables,
                # v10 period domain tables (periods/reviews/captures/evidence/
                # plan_items/boundary_decisions), v11 AI tool invocation audit
                # table (ai_tool_invocations), v12 link click events
                # (link_clicks) + additive columns (reviews.markdown,
                # planner_entries.source).  Tables are created by
                # metadata.create_all above; additive columns are applied by
                # _ensure_v12_columns; old tables remain untouched.
                await conn.run_sync(_migrate_v7_ownership)
                await conn.run_sync(_migrate_v8_review_ownership)
                await conn.run_sync(_ensure_v12_columns)
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "schema_version")
                    .values(value=SCHEMA_VERSION)
                )
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "app_version")
                    .values(value=__version__)
                )
            elif version != SCHEMA_VERSION:
                raise DatabaseError(
                    f"数据库 schema 版本不匹配: {version}，程序需要 {SCHEMA_VERSION}。"
                    "请备份 var/ 后升级或重置。"
                )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    async def close(self) -> None:
        await self.engine.dispose()

    async def scalar(self, statement: Any) -> Any:
        async with self.session() as session:
            result = await session.execute(statement)
            return result.scalar_one_or_none()

    async def execute(self, statement: Any) -> None:
        async with self.session() as session:
            await session.execute(statement)
            await session.commit()

    async def ping(self) -> bool:
        try:
            async with self.session() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False


async def database_exists(path: Path) -> bool:
    return path.exists()
