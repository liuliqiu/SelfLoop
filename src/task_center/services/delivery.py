"""Copy-based delivery between spaces (ADR-006).

A delivery copies data from a source space into a target space as an
independent ``delivery_copies`` row and records a ``deliveries`` audit row.
The original object is never modified; the copy is never synced back.  There
is no receiver confirmation step: receiving the copy is effective immediately.
To send changes back, deliver again (a new Delivery row is recorded).
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select

from task_center.config import Config
from task_center.errors import ForbiddenError, NotFoundError, ValidationError
from task_center.services import access, uploads
from task_center.services.auth import AuthUser
from task_center.services.events import emit_event
from task_center.storage.db import Database
from task_center.storage.models import Delivery, DeliveryCopy, User
from task_center.timeutil import now_iso

DELIVERY_KINDS = {"request_result", "deliverable", "note", "text", "upload", "summary", "report"}


def copy_dict(copy: DeliveryCopy) -> dict[str, Any]:
    return {
        "id": copy.id,
        "owner_id": copy.owner_id,
        "actor_id": copy.actor_id,
        "kind": copy.kind,
        "title": copy.title,
        "body": copy.body,
        "data": copy.data,
        "origin": copy.origin,
        "source_owner": copy.source_owner,
        "source_ref": copy.source_ref,
        "created_at": copy.created_at,
        "updated_at": copy.updated_at,
    }


def delivery_dict(delivery: Delivery, copy: DeliveryCopy | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": delivery.id,
        "source_owner": delivery.source_owner,
        "target_owner": delivery.target_owner,
        "source_ref": delivery.source_ref,
        "copy_ref": delivery.copy_ref,
        "kind": delivery.kind,
        "origin": delivery.origin,
        "delivered_by": delivery.delivered_by,
        "created_at": delivery.created_at,
    }
    if copy is not None:
        data["copy"] = copy_dict(copy)
    return data


async def _get_user(db: Database, user_id: str) -> User:
    async with db.session() as session:
        user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError("空间不存在或无权访问", code="space_not_found")
    return user


def _check_target(actor: AuthUser, source: User, target: User) -> None:
    """Validate who may deliver out of ``source`` into ``target``."""
    if source.id == target.id:
        raise ValidationError("不能投递到同一空间", code="delivery_same_space")
    if actor.id != source.id:
        raise ForbiddenError("只能从自己的空间投递", code="delivery_forbidden")
    if target.status != "active":
        raise ValidationError("目标账号不可用", code="delivery_target_inactive")
    if target.id == actor.id:
        return
    if target.type == "agent" and target.created_by == actor.id:
        return
    if actor.type == "agent" and actor.created_by == target.id:
        return
    if actor.type == "human" and target.type == "human":
        # Explicit sharing: a human may deliver a copy to another human.
        return
    raise ForbiddenError("无权向该空间投递", code="delivery_forbidden")


async def deliver(
    db: Database,
    *,
    actor: AuthUser,
    source_owner: str,
    target_owner: str,
    source_ref: dict[str, Any],
    kind: str,
    title: str,
    body: str = "",
    data: dict[str, Any] | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Copy data from ``source_owner`` into ``target_owner`` and record it."""
    source = await _get_user(db, source_owner)
    target = await _get_user(db, target_owner)
    _check_target(actor, source, target)
    clean_kind = (kind or "note").strip().lower()
    if clean_kind not in DELIVERY_KINDS:
        raise ValidationError(f"不支持的投递类型: {kind}", code="invalid_delivery_kind")
    clean_title = (title or "").strip() or "未命名副本"
    if len(clean_title) > 200:
        raise ValidationError("标题不能超过 200 个字符", code="invalid_title")
    clean_body = body or ""
    if "\x00" in clean_body:
        raise ValidationError("内容不能包含 NUL", code="invalid_content")
    now = now_iso()
    copy_id = f"cp_{secrets.token_hex(12)}"
    delivery_id = f"dl_{secrets.token_hex(12)}"
    origin: dict[str, Any] = {
        "source_owner": source.id,
        "source_owner_name": source.name,
        "source_ref": source_ref,
        "kind": clean_kind,
        "delivered_by": actor.id,
        "delivered_by_name": actor.name,
        "at": now,
    }
    copy = DeliveryCopy(
        id=copy_id,
        owner_id=target.id,
        actor_id=actor.id,
        kind=clean_kind,
        title=clean_title,
        body=clean_body,
        data=dict(data or {}),
        origin=origin,
        source_owner=source.id,
        source_ref=dict(source_ref),
        created_at=now,
        updated_at=now,
    )
    delivery = Delivery(
        id=delivery_id,
        source_owner=source.id,
        target_owner=target.id,
        source_ref=dict(source_ref),
        copy_ref={"table": "delivery_copies", "id": copy_id, "owner_id": target.id},
        kind=clean_kind,
        origin=origin,
        delivered_by=actor.id,
        created_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(copy)
        session.add(delivery)
        await session.commit()
    emit_event(
        "delivery.created",
        {
            "delivery_id": delivery_id,
            "copy_id": copy_id,
            "kind": clean_kind,
            "source_owner": source.id,
            "target_owner": target.id,
        },
    )
    return {
        "delivery": delivery_dict(delivery, copy),
        "copy": copy_dict(copy),
    }


async def deliver_upload(
    config: Config,
    db: Database,
    *,
    actor: AuthUser,
    source_owner: str,
    target_owner: str,
    filename: str,
    kind: str = "upload",
    title: str | None = None,
) -> dict[str, Any]:
    """Copy a Markdown upload file into the target space's upload directory."""
    source = await _get_user(db, source_owner)
    target = await _get_user(db, target_owner)
    _check_target(actor, source, target)
    admin = await access.ensure_default_admin(db)
    found = uploads.find_upload(config, filename, owner_ids=[source.id], legacy_admin_id=admin.id)
    if found is None:
        raise NotFoundError("源文件不存在", code="upload_not_found")
    raw = Path(str(found["path"])).read_bytes()
    saved = uploads.save_markdown(
        config,
        filename=found["name"],
        data=raw,
        owner_id=target.id,
        legacy_admin_id=admin.id,
    )
    text = raw.decode("utf-8", errors="replace")
    return await deliver(
        db,
        actor=actor,
        source_owner=source.id,
        target_owner=target.id,
        source_ref={"table": "uploads", "name": found["name"], "owner_id": source.id},
        kind=kind,
        title=title or saved["title"],
        body=text,
        data={"filename": saved["name"], "size": saved["size"], "owner_id": target.id},
    )


async def list_copies(
    db: Database,
    actor: AuthUser,
    *,
    owner_id: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List copies readable by ``actor`` (own space + created agent spaces)."""
    owners = await access.readable_owner_ids(db, actor)
    if owner_id is not None:
        if owner_id not in owners:
            raise NotFoundError("空间不存在或无权访问", code="space_not_found")
        owners = [owner_id]
    async with db.session() as session:
        statement = (
            select(DeliveryCopy)
            .where(DeliveryCopy.owner_id.in_(owners))
            .order_by(DeliveryCopy.created_at.desc(), DeliveryCopy.id.desc())
        )
        if kind:
            statement = statement.where(DeliveryCopy.kind == kind)
        result = await session.execute(statement)
        return [copy_dict(item) for item in result.scalars().all()]


async def get_copy(db: Database, copy_id: str, *, actor: AuthUser) -> DeliveryCopy:
    async with db.session() as session:
        copy = await session.get(DeliveryCopy, copy_id)
    if copy is None:
        raise NotFoundError("副本不存在", code="copy_not_found")
    await access.assert_can_view(db, actor, copy.owner_id)
    return copy


async def update_copy(
    db: Database,
    copy_id: str,
    *,
    actor: AuthUser,
    title: str | None = None,
    body: str | None = None,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Edit a copy in the actor's own space (never modifies the source)."""
    async with db.session() as session:
        copy = await session.get(DeliveryCopy, copy_id)
    if copy is None:
        raise NotFoundError("副本不存在", code="copy_not_found")
    await access.assert_can_write(db, actor, copy.owner_id)
    if title is not None:
        clean = title.strip()
        if not clean:
            raise ValidationError("标题不能为空", code="invalid_title")
        if len(clean) > 200:
            raise ValidationError("标题不能超过 200 个字符", code="invalid_title")
        copy.title = clean
    if body is not None:
        if "\x00" in body:
            raise ValidationError("内容不能包含 NUL", code="invalid_content")
        copy.body = body
    if data is not None:
        copy.data = dict(data)
    copy.updated_at = now_iso()
    async with db.write_lock, db.session() as session:
        await session.merge(copy)
        await session.commit()
    return copy_dict(copy)


async def list_deliveries(
    db: Database,
    actor: AuthUser,
    *,
    box: str = "received",
    owner_id: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List delivery records received by or sent from readable spaces."""
    owners = await access.readable_owner_ids(db, actor)
    if owner_id is not None:
        if owner_id not in owners:
            raise NotFoundError("空间不存在或无权访问", code="space_not_found")
        owners = [owner_id]
    async with db.session() as session:
        statement = select(Delivery)
        if box == "sent":
            statement = statement.where(Delivery.source_owner.in_(owners))
        elif box == "received":
            statement = statement.where(Delivery.target_owner.in_(owners))
        else:
            statement = statement.where(
                or_(Delivery.source_owner.in_(owners), Delivery.target_owner.in_(owners))
            )
        if kind:
            statement = statement.where(Delivery.kind == kind)
        statement = statement.order_by(Delivery.created_at.desc(), Delivery.id.desc())
        deliveries = list((await session.execute(statement)).scalars().all())
        copy_ids = [
            str(item.copy_ref.get("id"))
            for item in deliveries
            if isinstance(item.copy_ref.get("id"), str)
        ]
        copies: dict[str, DeliveryCopy] = {}
        if copy_ids:
            copy_rows = await session.execute(
                select(DeliveryCopy).where(DeliveryCopy.id.in_(copy_ids))
            )
            copies = {copy.id: copy for copy in copy_rows.scalars().all()}
    return [delivery_dict(item, copies.get(str(item.copy_ref.get("id")))) for item in deliveries]


async def get_delivery(db: Database, delivery_id: str, *, actor: AuthUser) -> dict[str, Any]:
    async with db.session() as session:
        delivery = await session.get(Delivery, delivery_id)
        if delivery is None:
            raise NotFoundError("投递记录不存在", code="delivery_not_found")
        copy_id = delivery.copy_ref.get("id")
        copy = await session.get(DeliveryCopy, str(copy_id)) if copy_id else None
    owners = await access.readable_owner_ids(db, actor)
    if delivery.source_owner not in owners and delivery.target_owner not in owners:
        raise NotFoundError("投递记录不存在", code="delivery_not_found")
    return delivery_dict(delivery, copy)
