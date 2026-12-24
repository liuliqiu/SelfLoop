"""Summary CRUD and listing (standalone, root/children, detail, update, delete)."""

from __future__ import annotations

import secrets
from datetime import date
from typing import Any

from sqlalchemy import func, select, update

from task_center.config import Config
from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import local_today
from task_center.services.planner_summaries._common import (
    _period_conflict,
    get_summary,
    summary_dict,
)
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import days_between, detect_period_kind, parse_date, week_label


async def create_standalone_summary(
    db: Database,
    *,
    title: str,
    period_start: str,
    period_end: str,
    content: str,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    clean_title = title.strip()
    if not clean_title:
        raise ValidationError("总结标题不能为空", code="invalid_summary")
    if len(clean_title) > 200:
        raise ValidationError("总结标题不能超过 200 个字符", code="invalid_summary")
    try:
        start = parse_date(period_start)
        end = parse_date(period_end)
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_summary") from exc
    if end < start:
        raise ValidationError("总结结束日期不能早于开始日期", code="invalid_summary")
    if days_between(start, end) < 7:
        raise ValidationError("总结周期至少为 7 天", code="invalid_summary")
    body = content.strip()
    if len(body) > 200000:
        raise ValidationError("总结内容过长", code="invalid_summary")
    now = now_iso()
    summary = PlannerSummary(
        id=f"ps_{secrets.token_hex(8)}",
        owner_id=acting.id,
        actor_id=acting.id,
        title=clean_title,
        period_kind=detect_period_kind(start, end),
        period_start=start.isoformat(),
        period_end=end.isoformat(),
        parent_id=None,
        content=body,
        source="manual",
        meta={"generation": "manual", "ai_status": "not_used"},
        generated_at=None,
        edited_at=now,
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        if await _period_conflict(session, start, end, owner_id=acting.id) is not None:
            raise ConflictError("该周期已有总结", code="summary_period_conflict")
        session.add(summary)
        await session.commit()
    return summary_dict(summary)


async def summary_for_period(
    db: Database,
    start: date,
    end: date,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> PlannerSummary | None:
    if owner_id is None:
        acting = await access.resolve_actor(db, actor)
        owner_id = acting.id
    async with db.session() as session:
        return await session.scalar(
            select(PlannerSummary).where(
                PlannerSummary.owner_id == owner_id,
                PlannerSummary.period_start == start.isoformat(),
                PlannerSummary.period_end == end.isoformat(),
            )
        )


async def list_root_summaries(
    db: Database, *, actor: AuthUser | None = None, owner_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id.in_(owner_ids))
            .where(PlannerSummary.parent_id.is_(None))
            .order_by(PlannerSummary.period_end.desc(), PlannerSummary.title)
        )
        roots = list(result.scalars())
        counts_result = await session.execute(
            select(PlannerSummary.parent_id, func.count())
            .where(PlannerSummary.owner_id.in_(owner_ids))
            .where(PlannerSummary.parent_id.is_not(None))
            .group_by(PlannerSummary.parent_id)
        )
        counts = {str(parent_id): int(count) for parent_id, count in counts_result.all()}
    return [summary_dict(root, child_count=counts.get(root.id, 0)) for root in roots]


async def list_children(
    db: Database,
    parent_id: str,
    *,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id.in_(owner_ids))
            .where(PlannerSummary.parent_id == parent_id)
            .order_by(PlannerSummary.period_start)
        )
        return [summary_dict(child) for child in result.scalars()]


async def _load_tree(
    db: Database,
    parent_id: str,
    seen: set[str],
    *,
    owner_ids: list[str],
) -> list[dict[str, Any]]:
    if parent_id in seen:
        return []
    seen.add(parent_id)
    children = await list_children(db, parent_id, owner_ids=owner_ids)
    for child in children:
        child["children"] = await _load_tree(db, str(child["id"]), seen, owner_ids=owner_ids)
    return children


async def summary_detail(
    db: Database,
    summary_id: str,
    config: Config,
    *,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    owners = await access.readable_owner_ids(db, acting)
    summary = await get_summary(db, summary_id, actor=acting)
    parent = None
    if summary.parent_id:
        parent = await get_summary(db, summary.parent_id, actor=acting)
    children = await list_children(db, summary.id, owner_ids=owners)
    data = summary_dict(summary, child_count=len(children))
    ended = parse_date(summary.period_end) < local_today(config)
    data["parent"] = summary_dict(parent) if parent is not None else None
    data["children"] = children
    data["tree"] = await _load_tree(db, summary.id, set(), owner_ids=owners)
    data["can_create_parent"] = ended
    data["can_append"] = summary.parent_id is None and ended
    data["ai_enabled"] = config.ai.usable
    data["ai_warning"] = ""
    if data["generation"] == "rules" and data["ai_status"] in {"failed", "disabled"}:
        data["ai_warning"] = "AI 汇总不可用，已使用规则汇总。" + (
            f"原因：{data['ai_error']}" if data["ai_error"] else ""
        )
    if summary.source == "cards":
        data["week"] = week_label(parse_date(summary.period_start))
    return data


async def update_summary(
    db: Database,
    summary_id: str,
    *,
    title: str,
    content: str,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    clean_title = title.strip()
    if not clean_title:
        raise ValidationError("总结标题不能为空", code="invalid_summary")
    if len(clean_title) > 200:
        raise ValidationError("总结标题不能超过 200 个字符", code="invalid_summary")
    if len(content) > 200000:
        raise ValidationError("总结内容过长", code="invalid_summary")
    now = now_iso()
    async with db.write_lock, db.session() as session:
        summary = await session.get(PlannerSummary, summary_id)
        if summary is None:
            raise NotFoundError("总结不存在", code="summary_not_found")
        await access.assert_can_write(db, acting, summary.owner_id)
        summary.title = clean_title
        summary.content = content
        summary.actor_id = acting.id
        summary.edited_at = now
        summary.updated_at = now
        await session.commit()
    return summary_dict(summary)


async def delete_summary(
    db: Database, summary_id: str, *, actor: AuthUser | None = None
) -> str | None:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        summary = await session.get(PlannerSummary, summary_id)
        if summary is None:
            raise NotFoundError("总结不存在", code="summary_not_found")
        await access.assert_can_write(db, acting, summary.owner_id)
        parent_id = summary.parent_id
        await session.execute(
            update(PlannerSummary)
            .where(PlannerSummary.parent_id == summary_id)
            .values(parent_id=None)
        )
        await session.delete(summary)
        await session.commit()
    return parent_id
