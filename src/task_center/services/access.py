"""Space ownership/access rules shared by automation and review services.

Rules (ADR-004 simplified v2 + 2026-12-21 visibility revision):

- 1 account = 1 space; ``owner_id`` is the space owner, ``actor_id`` is the
  account performing the operation.
- A human can read/write their own space and can *read only* agent spaces they
  created (``agent.created_by == human.id``).
- An agent can only read/write its own space.
- Other humans (including admins) cannot see another user's or another user's
  agent's space.
- Writes always target the actor's own space.
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from task_center.errors import ForbiddenError, NotFoundError
from task_center.services.auth import AuthUser, auth_user
from task_center.storage.db import Database
from task_center.storage.models import User
from task_center.timeutil import now_iso

SPACE_NOT_FOUND = "空间不存在或无权访问"
READ_ONLY_SPACE = "该空间为只读空间，不能执行写操作"


def _owner_id_of(owner: AuthUser | User | str) -> str:
    if isinstance(owner, str):
        return owner
    return owner.id


def can_view_space(actor: AuthUser, owner: AuthUser | User | str) -> bool:
    """Return True if ``actor`` may read data owned by ``owner``."""
    owner_id = _owner_id_of(owner)
    if actor.id == owner_id:
        return True
    if isinstance(owner, str):
        return False
    return owner.type == "agent" and owner.created_by is not None and owner.created_by == actor.id


def can_write_space(actor: AuthUser, owner: AuthUser | User | str) -> bool:
    """Return True if ``actor`` may write data owned by ``owner``."""
    return actor.id == _owner_id_of(owner)


async def ensure_default_admin(db: Database) -> AuthUser:
    """Return the default human admin, creating/using one if needed.

    The default admin is the earliest-created human admin.  If none exists we
    reuse an existing human named ``admin`` (promoting it if needed) or create
    one without a password (it can later set a password via CLI).
    """
    async with db.write_lock, db.session() as session:
        admin = await session.scalar(
            select(User)
            .where(User.type == "human", User.role == "admin")
            .order_by(User.created_at.asc(), User.id.asc())
            .limit(1)
        )
        if admin is None:
            existing = await session.scalar(
                select(User).where(User.name == "admin", User.type == "human")
            )
            if existing is not None:
                if existing.role != "admin":
                    existing.role = "admin"
                    existing.updated_at = now_iso()
                    await session.commit()
                return auth_user(existing)
            stamp = now_iso()
            admin = User(
                id=f"u_{secrets.token_hex(8)}",
                name="admin",
                type="human",
                role="admin",
                status="active",
                created_by=None,
                password_hash=None,
                created_at=stamp,
                updated_at=stamp,
            )
            session.add(admin)
            await session.commit()
            return auth_user(admin)
        return auth_user(admin)


async def resolve_actor(db: Database, actor: AuthUser | None) -> AuthUser:
    """Resolve the acting user, falling back to the default admin context.

    API/Web routes always pass the authenticated user explicitly.  Local CLI
    commands and legacy service callers keep working under the default admin
    space when no actor is provided.
    """
    if actor is not None:
        return actor
    return await ensure_default_admin(db)


async def owner_actor(db: Database, owner_id: str) -> AuthUser:
    async with db.session() as session:
        user = await session.get(User, owner_id)
    if user is None:
        raise NotFoundError(SPACE_NOT_FOUND)
    return auth_user(user)


async def readable_owner_ids(db: Database, actor: AuthUser) -> list[str]:
    """Return owner ids whose spaces ``actor`` can read (own + created agents)."""
    owners = [actor.id]
    async with db.session() as session:
        result = await session.execute(
            select(User.id).where(User.type == "agent", User.created_by == actor.id)
        )
        owners.extend(str(item) for item in result.scalars())
    return owners


async def can_view_owner(db: Database, actor: AuthUser, owner_id: str) -> bool:
    if actor.id == owner_id:
        return True
    async with db.session() as session:
        owner = await session.get(User, owner_id)
    return owner is not None and can_view_space(actor, owner)


async def can_write_owner(db: Database, actor: AuthUser, owner_id: str) -> bool:
    return actor.id == owner_id


async def assert_can_view(db: Database, actor: AuthUser, owner_id: str) -> None:
    if not await can_view_owner(db, actor, owner_id):
        raise NotFoundError(SPACE_NOT_FOUND)


async def assert_can_write(db: Database, actor: AuthUser, owner_id: str) -> None:
    if can_write_space(actor, owner_id):
        return
    if await can_view_owner(db, actor, owner_id):
        raise ForbiddenError(READ_ONLY_SPACE, code="space_read_only")
    raise NotFoundError(SPACE_NOT_FOUND)


def owner_fields(actor: AuthUser) -> dict[str, Any]:
    """Owner/actor columns for writes into the actor's own space."""
    return {"owner_id": actor.id, "actor_id": actor.id}
