"""Persistent AI tool-call audit (issue #23).

Every actual tool-call attempt (success, handler error, invalid args,
unconfirmed/denied write, unknown tool, assistant-layer rejection, adopted
action) is stored as one ``ai_tool_invocations`` row.  Tool rows are kept
separate from ``ai_invocations`` so model-call counts, tokens, cost and budget
statistics are unaffected.

Privacy: only invocation metadata is stored (tool name, permission, source,
status, error summary, confirmation flag, duration, owner/actor, conversation
and model invocation links).  Full tool arguments and results are never
copied into this table.
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import AiToolInvocation
from task_center.timeutil import now_iso

SOURCE_ASSISTANT = "assistant"
SOURCE_GATEWAY = "gateway"
SOURCE_ADOPT = "adopt"
SOURCE_DIRECT = "direct"


def tool_invocation_dict(row: AiToolInvocation) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "conversation_id": row.conversation_id,
        "invocation_id": row.invocation_id,
        "tool": row.tool,
        "permission": row.permission,
        "source": row.source,
        "status": row.status,
        "ok": bool(row.ok),
        "error": redact_text(row.error or ""),
        "error_kind": row.error_kind,
        "confirmed": row.confirmed,
        "duration_ms": row.duration_ms,
        "created_at": row.created_at,
    }


async def record_tool_invocation(
    db: Database | None,
    *,
    owner_id: str | None,
    actor_id: str | None = None,
    tool: str,
    permission: str = "read",
    source: str = SOURCE_DIRECT,
    status: str = "ok",
    ok: bool = False,
    error: str = "",
    error_kind: str = "",
    confirmed: bool | None = None,
    duration_ms: int = 0,
    conversation_id: str | None = None,
    invocation_id: str | None = None,
) -> dict[str, Any] | None:
    """Persist one tool-call audit row.

    Best-effort: returns ``None`` when no database/owner is available or the
    write fails, so auditing never breaks the tool call itself.
    """

    if db is None or not owner_id:
        return None
    row_data = {
        "id": f"aitool_{secrets.token_hex(10)}",
        "owner_id": owner_id,
        "actor_id": actor_id or owner_id,
        "conversation_id": conversation_id,
        "invocation_id": invocation_id,
        "tool": tool[:120],
        "permission": permission or "read",
        "source": source or SOURCE_DIRECT,
        "status": status or "error",
        "ok": bool(ok),
        "error": redact_text(str(error or ""))[:1000],
        "error_kind": str(error_kind or "")[:32],
        "confirmed": confirmed,
        "duration_ms": max(0, int(duration_ms or 0)),
        "created_at": now_iso(),
    }
    try:
        async with db.write_lock, db.session() as session:
            session.add(AiToolInvocation(**row_data))
            await session.commit()
    except Exception:
        return None
    return row_data


async def list_tool_invocations(
    db: Database,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    limit: int = 100,
    status: str | None = None,
    invocation_id: str | None = None,
    conversation_id: str | None = None,
) -> list[dict[str, Any]]:
    """List tool-call audit rows for an owner/space (owner-scoped)."""

    from task_center.services import access

    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    statement = select(AiToolInvocation).where(AiToolInvocation.owner_id == target)
    if status:
        statement = statement.where(AiToolInvocation.status == status)
    if invocation_id:
        statement = statement.where(AiToolInvocation.invocation_id == invocation_id)
    if conversation_id:
        statement = statement.where(AiToolInvocation.conversation_id == conversation_id)
    statement = statement.order_by(
        AiToolInvocation.created_at.desc(), AiToolInvocation.id.desc()
    ).limit(max(1, min(limit, 500)))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [tool_invocation_dict(row) for row in rows]


async def delete_tool_invocations(
    db: Database,
    *,
    actor: Any = None,
    owner_id: str | None = None,
) -> int:
    """Delete all tool-call audit rows for an owner. Returns deleted count."""

    from sqlalchemy import delete

    from task_center.services import access

    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    async with db.write_lock, db.session() as session:
        statement = delete(AiToolInvocation).where(AiToolInvocation.owner_id == target)
        result = await session.execute(statement)
        await session.commit()
    return int(getattr(result, "rowcount", 0) or 0)


__all__ = [
    "SOURCE_ADOPT",
    "SOURCE_ASSISTANT",
    "SOURCE_DIRECT",
    "SOURCE_GATEWAY",
    "delete_tool_invocations",
    "list_tool_invocations",
    "record_tool_invocation",
    "tool_invocation_dict",
]
