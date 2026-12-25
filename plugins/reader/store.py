"""Plugin-owned persistence for the reader plugin.

The reader plugin manages its own document versions, blocks, notes and Q&A
session log in idempotently-created tables (``CREATE TABLE IF NOT EXISTS``).
``ctx.register_migration()`` only records a version marker, so table creation
is handled here on first use.  Disabling/uninstalling the plugin never deletes
uploaded files or these rows; re-enabling keeps existing notes readable.

All queries are scoped by ``owner_id`` (the authenticated actor's space).
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS reader_documents (
        owner_id TEXT NOT NULL,
        path TEXT NOT NULL,
        version_hash TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        page_count INTEGER,
        block_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_opened_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, path, version_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reader_blocks (
        owner_id TEXT NOT NULL,
        path TEXT NOT NULL,
        version_hash TEXT NOT NULL,
        block_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        block_type TEXT NOT NULL,
        page INTEGER,
        heading TEXT NOT NULL,
        quote TEXT NOT NULL,
        PRIMARY KEY (owner_id, path, version_hash, block_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reader_notes (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        path TEXT NOT NULL,
        version_hash TEXT NOT NULL,
        block_id TEXT NOT NULL,
        page INTEGER,
        heading TEXT NOT NULL,
        quote TEXT NOT NULL,
        note TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reader_messages (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        path TEXT NOT NULL,
        version_hash TEXT NOT NULL,
        scope_kind TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        page INTEGER,
        question TEXT NOT NULL,
        answer TEXT NOT NULL,
        citations TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_reader_notes_owner_path ON reader_notes (owner_id, path)",
    "CREATE INDEX IF NOT EXISTS ix_reader_messages_owner_path ON reader_messages (owner_id, path)",
    (
        "CREATE INDEX IF NOT EXISTS ix_reader_documents_owner_path "
        "ON reader_documents (owner_id, path)"
    ),
)

_READER_TABLES = (
    "reader_documents",
    "reader_blocks",
    "reader_notes",
    "reader_messages",
)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def ensure_schema(database: Any) -> None:
    """Idempotently create the reader plugin tables (safe to call per request)."""

    async with database.engine.begin() as conn:
        for statement in _DDL:
            await conn.exec_driver_sql(statement)


def note_dict(row: Any) -> dict[str, Any]:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    return {
        "id": str(mapping["id"]),
        "owner_id": str(mapping["owner_id"]),
        "path": str(mapping["path"]),
        "version_hash": str(mapping["version_hash"]),
        "block_id": str(mapping["block_id"]),
        "page": int(mapping["page"]) if mapping["page"] is not None else None,
        "heading": str(mapping["heading"] or ""),
        "quote": str(mapping["quote"] or ""),
        "note": str(mapping["note"] or ""),
        "created_at": str(mapping["created_at"]),
        "updated_at": str(mapping["updated_at"]),
    }


def message_dict(row: Any) -> dict[str, Any]:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    try:
        citations = json.loads(mapping["citations"] or "[]")
    except (ValueError, TypeError):
        citations = []
    return {
        "id": str(mapping["id"]),
        "path": str(mapping["path"]),
        "version_hash": str(mapping["version_hash"]),
        "scope_kind": str(mapping["scope_kind"]),
        "scope_id": str(mapping["scope_id"]),
        "page": int(mapping["page"]) if mapping["page"] is not None else None,
        "question": str(mapping["question"]),
        "answer": str(mapping["answer"]),
        "citations": citations if isinstance(citations, list) else [],
        "created_at": str(mapping["created_at"]),
    }


async def record_document(
    database: Any,
    *,
    owner_id: str,
    path: str,
    version_hash: str,
    kind: str,
    title: str,
    blocks: list[dict[str, Any]],
    page_count: int | None = None,
) -> None:
    stamp = _now()
    async with database.write_lock, database.session() as session:
        await session.execute(
            text(
                "INSERT INTO reader_documents "
                "(owner_id, path, version_hash, kind, title, page_count, block_count, "
                "created_at, last_opened_at) "
                "VALUES (:owner_id, :path, :version_hash, :kind, :title, :page_count, "
                ":block_count, :created_at, :last_opened_at) "
                "ON CONFLICT(owner_id, path, version_hash) DO UPDATE SET "
                "kind = excluded.kind, title = excluded.title, "
                "page_count = excluded.page_count, block_count = excluded.block_count, "
                "last_opened_at = excluded.last_opened_at"
            ),
            {
                "owner_id": owner_id,
                "path": path,
                "version_hash": version_hash,
                "kind": kind,
                "title": title,
                "page_count": page_count,
                "block_count": len(blocks),
                "created_at": stamp,
                "last_opened_at": stamp,
            },
        )
        for ordinal, block in enumerate(blocks):
            await session.execute(
                text(
                    "INSERT INTO reader_blocks "
                    "(owner_id, path, version_hash, block_id, ordinal, block_type, page, "
                    "heading, quote) VALUES (:owner_id, :path, :version_hash, :block_id, "
                    ":ordinal, :block_type, :page, :heading, :quote) "
                    "ON CONFLICT(owner_id, path, version_hash, block_id) DO UPDATE SET "
                    "ordinal = excluded.ordinal, block_type = excluded.block_type, "
                    "page = excluded.page, heading = excluded.heading, quote = excluded.quote"
                ),
                {
                    "owner_id": owner_id,
                    "path": path,
                    "version_hash": version_hash,
                    "block_id": str(block.get("id") or ""),
                    "ordinal": ordinal,
                    "block_type": str(block.get("type") or "paragraph"),
                    "page": block.get("page"),
                    "heading": str(block.get("heading") or ""),
                    "quote": str(block.get("quote") or ""),
                },
            )
        await session.commit()


async def list_notes(
    database: Any, *, owner_id: str, path: str, version_hash: str
) -> list[dict[str, Any]]:
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT * FROM reader_notes WHERE owner_id = :owner_id AND path = :path "
                "AND version_hash = :version_hash ORDER BY created_at ASC, id ASC"
            ),
            {"owner_id": owner_id, "path": path, "version_hash": version_hash},
        )
        return [note_dict(row) for row in result.fetchall()]


async def list_all_notes_for_path(
    database: Any, *, owner_id: str, path: str
) -> list[dict[str, Any]]:
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT * FROM reader_notes WHERE owner_id = :owner_id AND path = :path "
                "ORDER BY created_at ASC, id ASC"
            ),
            {"owner_id": owner_id, "path": path},
        )
        return [note_dict(row) for row in result.fetchall()]


async def version_summary(database: Any, *, owner_id: str, path: str) -> list[dict[str, Any]]:
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT version_hash, COUNT(*) AS note_count, MIN(created_at) AS first_at "
                "FROM reader_notes WHERE owner_id = :owner_id AND path = :path "
                "GROUP BY version_hash ORDER BY first_at ASC"
            ),
            {"owner_id": owner_id, "path": path},
        )
        return [
            {
                "version_hash": str(row._mapping["version_hash"]),
                "note_count": int(row._mapping["note_count"]),
                "first_at": str(row._mapping["first_at"] or ""),
            }
            for row in result.fetchall()
        ]


async def create_note(
    database: Any,
    *,
    owner_id: str,
    path: str,
    version_hash: str,
    block_id: str,
    page: int | None,
    heading: str,
    quote: str,
    note: str,
) -> dict[str, Any]:
    note_id = f"rn_{secrets.token_hex(8)}"
    stamp = _now()
    async with database.write_lock, database.session() as session:
        await session.execute(
            text(
                "INSERT INTO reader_notes (id, owner_id, path, version_hash, block_id, "
                "page, heading, quote, note, created_at, updated_at) VALUES (:id, "
                ":owner_id, :path, :version_hash, :block_id, :page, :heading, :quote, "
                ":note, :created_at, :updated_at)"
            ),
            {
                "id": note_id,
                "owner_id": owner_id,
                "path": path,
                "version_hash": version_hash,
                "block_id": block_id,
                "page": page,
                "heading": heading,
                "quote": quote,
                "note": note,
                "created_at": stamp,
                "updated_at": stamp,
            },
        )
        await session.commit()
    return {
        "id": note_id,
        "owner_id": owner_id,
        "path": path,
        "version_hash": version_hash,
        "block_id": block_id,
        "page": page,
        "heading": heading,
        "quote": quote,
        "note": note,
        "created_at": stamp,
        "updated_at": stamp,
    }


async def delete_note(database: Any, *, owner_id: str, note_id: str) -> bool:
    async with database.write_lock, database.session() as session:
        result = await session.execute(
            text("DELETE FROM reader_notes WHERE id = :id AND owner_id = :owner_id"),
            {"id": note_id, "owner_id": owner_id},
        )
        await session.commit()
        return bool(result.rowcount)


async def save_message(
    database: Any,
    *,
    owner_id: str,
    path: str,
    version_hash: str,
    scope_kind: str,
    scope_id: str,
    page: int | None,
    question: str,
    answer: str,
    citations: list[dict[str, Any]],
) -> dict[str, Any]:
    message_id = f"rm_{secrets.token_hex(8)}"
    stamp = _now()
    payload = json.dumps(citations, ensure_ascii=False)
    async with database.write_lock, database.session() as session:
        await session.execute(
            text(
                "INSERT INTO reader_messages (id, owner_id, path, version_hash, "
                "scope_kind, scope_id, page, question, answer, citations, created_at) "
                "VALUES (:id, :owner_id, :path, :version_hash, :scope_kind, :scope_id, "
                ":page, :question, :answer, :citations, :created_at)"
            ),
            {
                "id": message_id,
                "owner_id": owner_id,
                "path": path,
                "version_hash": version_hash,
                "scope_kind": scope_kind,
                "scope_id": scope_id,
                "page": page,
                "question": question,
                "answer": answer,
                "citations": payload,
                "created_at": stamp,
            },
        )
        await session.commit()
    return {
        "id": message_id,
        "path": path,
        "version_hash": version_hash,
        "scope_kind": scope_kind,
        "scope_id": scope_id,
        "page": page,
        "question": question,
        "answer": answer,
        "citations": citations,
        "created_at": stamp,
    }


async def list_messages(
    database: Any, *, owner_id: str, path: str, version_hash: str
) -> list[dict[str, Any]]:
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT * FROM reader_messages WHERE owner_id = :owner_id AND path = :path "
                "AND version_hash = :version_hash ORDER BY created_at ASC, id ASC"
            ),
            {"owner_id": owner_id, "path": path, "version_hash": version_hash},
        )
        return [message_dict(row) for row in result.fetchall()]
