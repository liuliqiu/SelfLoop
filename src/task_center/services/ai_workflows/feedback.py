"""AI workflow feedback recording and listing."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from task_center.errors import ValidationError
from task_center.services.ai_workflows._common import (
    FEEDBACK_VERDICTS,
    _clean,
    _owner_read,
    _owner_write,
)
from task_center.storage.db import Database
from task_center.storage.models import AiFeedback
from task_center.timeutil import now_iso


def _feedback_dict(row: AiFeedback) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "invocation_id": row.invocation_id,
        "target_type": row.target_type,
        "target_ref": row.target_ref,
        "verdict": row.verdict,
        "note": row.note,
        "created_at": row.created_at,
    }


async def record_feedback(
    db: Database,
    *,
    verdict: str,
    invocation_id: str | None = None,
    target_type: str = "",
    target_ref: str = "",
    note: str = "",
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Record useful / not_useful feedback for an AI output or invocation."""
    import secrets

    if verdict not in FEEDBACK_VERDICTS:
        raise ValidationError(
            f"无效反馈: {verdict!r}（应为 useful 或 not_useful）", code="invalid_feedback"
        )
    acting, target = await _owner_write(db, actor, owner_id)
    now = now_iso()
    row = AiFeedback(
        id=f"aifb_{secrets.token_hex(8)}",
        owner_id=target,
        actor_id=acting.id,
        invocation_id=(invocation_id or "").strip() or None,
        target_type=target_type.strip(),
        target_ref=target_ref.strip(),
        verdict=verdict,
        note=_clean(note, 1000),
        created_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(row)
        await session.commit()
    return _feedback_dict(row)


async def list_feedback(
    db: Database,
    *,
    invocation_id: str | None = None,
    actor: Any = None,
    owner_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    statement = select(AiFeedback).where(AiFeedback.owner_id == target)
    if invocation_id:
        statement = statement.where(AiFeedback.invocation_id == invocation_id)
    statement = statement.order_by(AiFeedback.created_at.desc()).limit(max(1, min(limit, 500)))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [_feedback_dict(row) for row in rows]
