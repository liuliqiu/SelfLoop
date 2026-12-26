"""Mutable review process storage (conversation + working draft).

Process state is intentionally separate from the static summary in
``reviews``.  A process can be created, updated, resumed or marked skipped;
it never writes summary Markdown by itself.
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from task_center.errors import NotFoundError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import Period, ReviewProcess
from task_center.timeutil import now_iso


def process_dict(row: ReviewProcess) -> dict[str, Any]:
    state = dict(row.state or {})
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "period_id": row.period_id,
        "state": state,
        "skipped_at": row.skipped_at,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def _owner_read(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    return acting, target


async def _owner_write(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    return acting, target


async def _period_for_owner(db: Database, period_id: str, owner_id: str) -> Period:
    async with db.session() as session:
        period = await session.get(Period, period_id)
    if period is None or period.owner_id != owner_id:
        raise NotFoundError("周期不存在", code="period_not_found")
    return period


async def get_process_for_period(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    _acting, target = await _owner_read(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    async with db.session() as session:
        row = await session.scalar(
            select(ReviewProcess).where(
                ReviewProcess.owner_id == target,
                ReviewProcess.period_id == period.id,
            )
        )
    return process_dict(row) if row is not None else None


async def ensure_process(
    db: Database,
    period_id: str,
    *,
    state: dict[str, Any] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Get or create a process row; returns (process, created)."""
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    async with db.write_lock, db.session() as session:
        row = await session.scalar(
            select(ReviewProcess).where(
                ReviewProcess.owner_id == target,
                ReviewProcess.period_id == period.id,
            )
        )
        if row is not None:
            return process_dict(row), False
        now = now_iso()
        row = ReviewProcess(
            id=f"rp_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            period_id=period.id,
            state=dict(state or {}),
            skipped_at=None,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.commit()
        return process_dict(row), True


async def save_process_state(
    db: Database,
    process_id: str,
    state: dict[str, Any],
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    now = now_iso()
    state = dict(state)
    state["updated_at"] = now
    async with db.write_lock, db.session() as session:
        row = await session.get(ReviewProcess, process_id)
        if row is None or row.owner_id != target:
            raise NotFoundError("复盘过程不存在", code="review_process_not_found")
        row.state = state
        row.actor_id = acting.id
        row.updated_at = now
        await session.commit()
        return process_dict(row)


async def set_process_skipped(
    db: Database,
    period_id: str,
    *,
    skipped: bool = True,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    now = now_iso()
    async with db.write_lock, db.session() as session:
        row = await session.scalar(
            select(ReviewProcess).where(
                ReviewProcess.owner_id == target,
                ReviewProcess.period_id == period.id,
            )
        )
        if row is None:
            row = ReviewProcess(
                id=f"rp_{secrets.token_hex(8)}",
                owner_id=target,
                actor_id=acting.id,
                period_id=period.id,
                state={},
                skipped_at=None,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        row.skipped_at = now if skipped else None
        row.actor_id = acting.id
        row.updated_at = now
        await session.commit()
        return process_dict(row)


async def list_processes_for_periods(
    db: Database,
    period_ids: list[str],
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    if not period_ids:
        return {}
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(ReviewProcess).where(
                        ReviewProcess.owner_id == target,
                        ReviewProcess.period_id.in_(period_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.period_id: process_dict(row) for row in rows}


__all__ = [
    "ensure_process",
    "get_process_for_period",
    "list_processes_for_periods",
    "process_dict",
    "save_process_state",
    "set_process_skipped",
]
