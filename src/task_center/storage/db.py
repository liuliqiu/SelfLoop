"""SQLite database setup and helpers."""

from __future__ import annotations

import asyncio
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

SCHEMA_VERSION = "6"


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
            elif version in {"4", "5"}:
                # v5 adds planner tables, v6 adds auth tables; create_all already made them.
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
