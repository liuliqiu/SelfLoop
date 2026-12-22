"""Capture inbox and lightweight PlanItem services (P3A).

All queries/updates are scoped by ``owner_id``.  Writes require write access
to the target space (humans may only read AI spaces they created).
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from task_center.errors import NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import Capture, Period, PlanItem
from task_center.timeutil import now_iso

CAPTURE_SOURCES = ("manual", "link", "text", "file", "run", "upload", "health", "other")
CAPTURE_STATUSES = ("inbox", "linked", "archived")
PLAN_STATUSES = ("open", "done", "partial", "dropped")


def capture_dict(capture: Capture) -> dict[str, Any]:
    return {
        "id": capture.id,
        "owner_id": capture.owner_id,
        "actor_id": capture.actor_id,
        "source": capture.source,
        "title": capture.title,
        "body": capture.body,
        "link": capture.link,
        "occurred_at": capture.occurred_at,
        "status": capture.status,
        "meta": dict(capture.meta or {}),
        "created_at": capture.created_at,
        "updated_at": capture.updated_at,
    }


def plan_item_dict(item: PlanItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "owner_id": item.owner_id,
        "actor_id": item.actor_id,
        "period_id": item.period_id,
        "title": item.title,
        "detail": item.detail,
        "status": item.status,
        "source_capture_id": item.source_capture_id,
        "sort_order": item.sort_order,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _clean_text(value: str | None, limit: int, label: str) -> str:
    text = (value or "").strip()
    if len(text) > limit:
        raise ValidationError(f"{label}不能超过 {limit} 个字符", code="invalid_params")
    return text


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


# ---------------------------------------------------------------------------
# Captures


async def create_capture(
    db: Database,
    *,
    title: str = "",
    body: str = "",
    source: str = "manual",
    link: str | None = None,
    occurred_at: str | None = None,
    meta: dict[str, Any] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    if source not in CAPTURE_SOURCES:
        raise ValidationError(f"无效捕获来源: {source!r}", code="invalid_capture_source")
    clean_title = _clean_text(title, 200, "标题")
    clean_body = _clean_text(body, 200000, "内容")
    clean_link = (link or "").strip() or None
    if not (clean_title or clean_body or clean_link):
        raise ValidationError("捕获项至少需要标题、内容或链接", code="invalid_capture")
    occurred = (occurred_at or "").strip() or now_iso()
    now = now_iso()
    capture = Capture(
        id=f"cap_{secrets.token_hex(8)}",
        owner_id=target,
        actor_id=acting.id,
        source=source,
        title=clean_title,
        body=clean_body,
        link=clean_link,
        occurred_at=occurred,
        status="inbox",
        meta=dict(meta or {}),
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(capture)
        await session.commit()
    return capture_dict(capture)


async def get_capture(
    db: Database,
    capture_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> Capture:
    _acting, target = await _owner_read(db, actor, owner_id)
    async with db.session() as session:
        capture = await session.get(Capture, capture_id)
    if capture is None or capture.owner_id != target:
        raise NotFoundError("捕获项不存在", code="capture_not_found")
    return capture


async def update_capture(
    db: Database,
    capture_id: str,
    *,
    title: str | None = None,
    body: str | None = None,
    link: str | None = None,
    status: str | None = None,
    meta: dict[str, Any] | None = None,
    occurred_at: str | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    if status is not None and status not in CAPTURE_STATUSES:
        raise ValidationError(f"无效捕获状态: {status!r}", code="invalid_capture_status")
    async with db.write_lock, db.session() as session:
        capture = await session.get(Capture, capture_id)
        if capture is None or capture.owner_id != target:
            raise NotFoundError("捕获项不存在", code="capture_not_found")
        if title is not None:
            capture.title = _clean_text(title, 200, "标题")
        if body is not None:
            capture.body = _clean_text(body, 200000, "内容")
        if link is not None:
            capture.link = link.strip() or None
        if occurred_at is not None:
            capture.occurred_at = occurred_at.strip() or capture.occurred_at
        if status is not None:
            capture.status = status
        if meta is not None:
            capture.meta = dict(meta)
        capture.actor_id = acting.id
        capture.updated_at = now_iso()
        await session.commit()
        return capture_dict(capture)


async def archive_capture(
    db: Database,
    capture_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return await update_capture(db, capture_id, status="archived", actor=actor, owner_id=owner_id)


async def link_capture(
    db: Database,
    capture_id: str,
    *,
    period_id: str | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Link a capture to a period (stored in meta) and mark it linked."""
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        capture = await session.get(Capture, capture_id)
        if capture is None or capture.owner_id != target:
            raise NotFoundError("捕获项不存在", code="capture_not_found")
        if period_id is not None:
            period = await session.get(Period, period_id)
            if period is None or period.owner_id != target:
                raise NotFoundError("周期不存在", code="period_not_found")
        meta = dict(capture.meta or {})
        meta["period_id"] = period_id
        capture.meta = meta
        capture.status = "linked"
        capture.actor_id = acting.id
        capture.updated_at = now_iso()
        await session.commit()
        return capture_dict(capture)


async def list_captures(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    status: str | None = None,
    source: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    if status is not None and status not in CAPTURE_STATUSES:
        raise ValidationError(f"无效捕获状态: {status!r}", code="invalid_capture_status")
    if source is not None and source not in CAPTURE_SOURCES:
        raise ValidationError(f"无效捕获来源: {source!r}", code="invalid_capture_source")
    statement = select(Capture).where(Capture.owner_id == target)
    if status is not None:
        statement = statement.where(Capture.status == status)
    if source is not None:
        statement = statement.where(Capture.source == source)
    statement = statement.order_by(Capture.occurred_at.desc(), Capture.created_at.desc())
    statement = statement.limit(max(1, min(limit, 1000)))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [capture_dict(row) for row in rows]


async def inbox(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    source: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    return await list_captures(
        db, actor=actor, owner_id=owner_id, status="inbox", source=source, limit=limit
    )


async def delete_capture(
    db: Database,
    capture_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> None:
    _acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        capture = await session.get(Capture, capture_id)
        if capture is None or capture.owner_id != target:
            raise NotFoundError("捕获项不存在", code="capture_not_found")
        await session.delete(capture)
        await session.commit()


# ---------------------------------------------------------------------------
# Plan items


async def create_plan_item(
    db: Database,
    *,
    title: str,
    detail: str = "",
    period_id: str | None = None,
    status: str = "open",
    source_capture_id: str | None = None,
    sort_order: int = 0,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    clean_title = _clean_text(title, 200, "计划标题")
    if not clean_title:
        raise ValidationError("计划项标题不能为空", code="invalid_plan_item")
    clean_detail = _clean_text(detail, 20000, "计划详情")
    if status not in PLAN_STATUSES:
        raise ValidationError(f"无效计划项状态: {status!r}", code="invalid_plan_status")
    async with db.write_lock, db.session() as session:
        if period_id is not None:
            period = await session.get(Period, period_id)
            if period is None or period.owner_id != target:
                raise NotFoundError("周期不存在", code="period_not_found")
        if source_capture_id is not None:
            capture = await session.get(Capture, source_capture_id)
            if capture is None or capture.owner_id != target:
                raise NotFoundError("捕获项不存在", code="capture_not_found")
        now = now_iso()
        item = PlanItem(
            id=f"pi_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            period_id=period_id,
            title=clean_title,
            detail=clean_detail,
            status=status,
            source_capture_id=source_capture_id,
            sort_order=sort_order,
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        await session.commit()
    return plan_item_dict(item)


async def get_plan_item(
    db: Database,
    item_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> PlanItem:
    _acting, target = await _owner_read(db, actor, owner_id)
    async with db.session() as session:
        item = await session.get(PlanItem, item_id)
    if item is None or item.owner_id != target:
        raise NotFoundError("计划项不存在", code="plan_item_not_found")
    return item


async def update_plan_item(
    db: Database,
    item_id: str,
    *,
    title: str | None = None,
    detail: str | None = None,
    status: str | None = None,
    period_id: str | None = None,
    sort_order: int | None = None,
    clear_period: bool = False,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    if status is not None and status not in PLAN_STATUSES:
        raise ValidationError(f"无效计划项状态: {status!r}", code="invalid_plan_status")
    async with db.write_lock, db.session() as session:
        item = await session.get(PlanItem, item_id)
        if item is None or item.owner_id != target:
            raise NotFoundError("计划项不存在", code="plan_item_not_found")
        if title is not None:
            clean = _clean_text(title, 200, "计划标题")
            if not clean:
                raise ValidationError("计划项标题不能为空", code="invalid_plan_item")
            item.title = clean
        if detail is not None:
            item.detail = _clean_text(detail, 20000, "计划详情")
        if status is not None:
            item.status = status
        if clear_period:
            item.period_id = None
        elif period_id is not None:
            period = await session.get(Period, period_id)
            if period is None or period.owner_id != target:
                raise NotFoundError("周期不存在", code="period_not_found")
            item.period_id = period_id
        if sort_order is not None:
            item.sort_order = sort_order
        item.actor_id = acting.id
        item.updated_at = now_iso()
        await session.commit()
        return plan_item_dict(item)


async def list_plan_items(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    period_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    statement = select(PlanItem).where(PlanItem.owner_id == target)
    if period_id is not None:
        statement = statement.where(PlanItem.period_id == period_id)
    if status is not None:
        if status not in PLAN_STATUSES:
            raise ValidationError(f"无效计划项状态: {status!r}", code="invalid_plan_status")
        statement = statement.where(PlanItem.status == status)
    statement = statement.order_by(PlanItem.sort_order.asc(), PlanItem.created_at.asc())
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [plan_item_dict(row) for row in rows]


async def delete_plan_item(
    db: Database,
    item_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> None:
    _acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        item = await session.get(PlanItem, item_id)
        if item is None or item.owner_id != target:
            raise NotFoundError("计划项不存在", code="plan_item_not_found")
        await session.delete(item)
        await session.commit()


__all__ = [
    "CAPTURE_SOURCES",
    "CAPTURE_STATUSES",
    "PLAN_STATUSES",
    "archive_capture",
    "capture_dict",
    "create_capture",
    "create_plan_item",
    "delete_capture",
    "delete_plan_item",
    "get_capture",
    "get_plan_item",
    "inbox",
    "link_capture",
    "list_captures",
    "list_plan_items",
    "plan_item_dict",
    "update_capture",
    "update_plan_item",
]
