"""AI agent spaces, human->AI requests, deliverables, and weekly activity (U4).

Rules (ADR-006 + 2026-12-21 visibility revision):

- A human creates AI agents (``users.type == "agent"``, ``created_by`` = human).
- Only the creating human may send requests to that agent; requests are copied
  into the agent's space with attachment snapshots.
- Humans can read (but not write) agent spaces they created; other humans
  (including admins) cannot see them.  Agents only read/write their own space.
- The agent accepts/delivers/fails requests with its own API token.  Delivery
  copies the result back to the requesting human's space as an independent
  copy (see ``services.delivery``); no confirmation step is required.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from task_center.config import Config
from task_center.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from task_center.services import access, delivery, uploads
from task_center.services.auth import AuthUser
from task_center.services.events import emit_event
from task_center.storage.db import Database
from task_center.storage.models import (
    AgentRequest,
    Deliverable,
    Delivery,
    DeliveryCopy,
    PlannerSummary,
    Run,
    User,
)
from task_center.timeutil import now_iso, parse_iso
from task_center.weekutil import parse_week_label, week_end, week_label, week_start

REQUEST_STATUSES = {"pending", "running", "done", "failed"}
OPEN_STATUSES = {"pending", "running"}
MAX_INSTRUCTION = 20000
MAX_BODY = 100000
MAX_ATTACHMENTS = 20


def agent_dict(user: User, *, self_view: bool = False) -> dict[str, Any]:
    return {
        "id": user.id,
        "name": user.name,
        "type": user.type,
        "role": user.role,
        "status": user.status,
        "created_by": user.created_by,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
        "read_only": not self_view,
    }


def request_dict(
    request: AgentRequest,
    *,
    from_name: str = "",
    to_name: str = "",
    actor: AuthUser | None = None,
    copy: DeliveryCopy | None = None,
) -> dict[str, Any]:
    read_only = True
    if actor is not None and actor.id == request.to_user_id:
        read_only = actor.type == "agent"
    data: dict[str, Any] = {
        "id": request.id,
        "from_user_id": request.from_user_id,
        "to_user_id": request.to_user_id,
        "from_name": from_name,
        "to_name": to_name,
        "actor_id": request.actor_id,
        "instruction": request.instruction,
        "attachments": list(request.attachments or []),
        "status": request.status,
        "result_ref": request.result_ref,
        "message": request.message,
        "read_only": read_only,
        "created_at": request.created_at,
        "updated_at": request.updated_at,
        "finished_at": request.finished_at,
    }
    if copy is not None:
        data["result_copy"] = delivery.copy_dict(copy)
    return data


def deliverable_dict(item: Deliverable) -> dict[str, Any]:
    return {
        "id": item.id,
        "request_id": item.request_id,
        "owner_id": item.owner_id,
        "actor_id": item.actor_id,
        "type": item.type,
        "title": item.title,
        "body": item.body,
        "data": item.data,
        "ai_generated": item.ai_generated,
        "source": item.source,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


async def _user_map(db: Database, ids: set[str]) -> dict[str, User]:
    if not ids:
        return {}
    async with db.session() as session:
        rows = await session.execute(select(User).where(User.id.in_(ids)))
        return {user.id: user for user in rows.scalars().all()}


# ---------------------------------------------------------------------------
# Agents


async def create_agent(db: Database, *, actor: AuthUser, name: str) -> dict[str, Any]:
    if actor.type != "human":
        raise ForbiddenError("只有人类账号可以创建 AI 空间", code="agent_create_forbidden")
    from task_center.services import auth as auth_service

    created = await auth_service.create_user(db, name=name, user_type="agent", created_by=actor.id)
    user = await auth_service.get_user(db, str(created["id"]))
    return agent_dict(user)


async def list_agents(db: Database, *, actor: AuthUser) -> list[dict[str, Any]]:
    async with db.session() as session:
        if actor.type == "agent":
            user = await session.get(User, actor.id)
            return [agent_dict(user, self_view=True)] if user is not None else []
        rows = await session.execute(
            select(User)
            .where(User.type == "agent", User.created_by == actor.id)
            .order_by(User.created_at.asc(), User.id.asc())
        )
        return [agent_dict(user) for user in rows.scalars().all()]


async def get_agent(db: Database, agent_id: str, *, actor: AuthUser) -> User:
    async with db.session() as session:
        user = await session.get(User, agent_id)
    if user is None or user.type != "agent":
        raise NotFoundError("AI 空间不存在或无权访问", code="agent_not_found")
    await access.assert_can_view(db, actor, user.id)
    return user


# ---------------------------------------------------------------------------
# Attachment snapshots


async def _snapshot_attachments(
    db: Database,
    config: Config,
    *,
    actor: AuthUser,
    target_id: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if len(items) > MAX_ATTACHMENTS:
        raise ValidationError(f"附件不能超过 {MAX_ATTACHMENTS} 个", code="too_many_attachments")
    admin = await access.ensure_default_admin(db)
    snapshots: list[dict[str, Any]] = []
    for index, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValidationError("附件格式必须是对象", code="invalid_attachment")
        kind = str(raw.get("kind") or "").strip().lower()
        title = str(raw.get("title") or raw.get("name") or f"附件 {index + 1}")[:200]
        if not kind:
            kind = "text"
        if kind in {"text", "note"}:
            content = str(raw.get("content") or raw.get("text") or "")
            if not content.strip():
                raise ValidationError("文本附件内容不能为空", code="invalid_attachment")
            snapshots.append(
                {
                    "kind": "text",
                    "title": title,
                    "content": content,
                    "size": len(content),
                    "source_owner": actor.id,
                }
            )
        elif kind == "upload":
            name = str(raw.get("name") or "")
            if not name:
                raise ValidationError("文件附件必须提供 name", code="invalid_attachment")
            found = uploads.find_upload(
                config, name, owner_ids=[actor.id], legacy_admin_id=admin.id
            )
            if found is None:
                raise NotFoundError(f"上传文件不存在: {name}", code="upload_not_found")
            data = Path(str(found["path"])).read_bytes()
            saved = uploads.save_markdown(
                config,
                filename=found["name"],
                data=data,
                owner_id=target_id,
                legacy_admin_id=admin.id,
            )
            snapshots.append(
                {
                    "kind": "upload",
                    "title": title,
                    "name": saved["name"],
                    "content": data.decode("utf-8", errors="replace"),
                    "size": saved["size"],
                    "source_owner": actor.id,
                }
            )
        elif kind == "summary":
            summary_id = str(raw.get("id") or raw.get("summary_id") or "")
            if not summary_id:
                raise ValidationError("总结附件必须提供 id", code="invalid_attachment")
            async with db.session() as session:
                summary = await session.get(PlannerSummary, summary_id)
            if summary is None:
                raise NotFoundError("总结不存在", code="summary_not_found")
            await access.assert_can_view(db, actor, summary.owner_id)
            snapshots.append(
                {
                    "kind": "summary",
                    "title": title or summary.title,
                    "id": summary.id,
                    "period_start": summary.period_start,
                    "period_end": summary.period_end,
                    "content": summary.content,
                    "source_owner": summary.owner_id,
                }
            )
        elif kind == "deliverable":
            deliverable_id = str(raw.get("id") or raw.get("deliverable_id") or "")
            if not deliverable_id:
                raise ValidationError("交付物附件必须提供 id", code="invalid_attachment")
            async with db.session() as session:
                item = await session.get(Deliverable, deliverable_id)
            if item is None:
                raise NotFoundError("交付物不存在", code="deliverable_not_found")
            await access.assert_can_view(db, actor, item.owner_id)
            snapshots.append(
                {
                    "kind": "deliverable",
                    "title": title or item.title,
                    "id": item.id,
                    "deliverable_type": item.type,
                    "content": item.body,
                    "data": item.data,
                    "source_owner": item.owner_id,
                }
            )
        else:
            raise ValidationError(f"不支持的附件类型: {kind}", code="invalid_attachment")
    return snapshots


# ---------------------------------------------------------------------------
# Requests


async def _load_request(db: Database, request_id: str) -> AgentRequest:
    async with db.session() as session:
        item = await session.get(AgentRequest, request_id)
    if item is None:
        raise NotFoundError("请求不存在或无权访问", code="request_not_found")
    return item


async def _visible_owner_ids(db: Database, actor: AuthUser) -> set[str]:
    owners = await access.readable_owner_ids(db, actor)
    return set(owners)


async def _can_view_request(db: Database, actor: AuthUser, item: AgentRequest) -> bool:
    if actor.type == "agent":
        return item.to_user_id == actor.id
    if item.from_user_id == actor.id:
        return True
    owners = await _visible_owner_ids(db, actor)
    return item.to_user_id in owners


async def create_request(
    db: Database,
    config: Config,
    *,
    actor: AuthUser,
    target_agent_id: str,
    instruction: str,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if actor.type != "human":
        raise ForbiddenError("只有人类账号可以发起请求", code="request_forbidden")
    clean_instruction = (instruction or "").strip()
    if not clean_instruction:
        raise ValidationError("请求说明不能为空", code="invalid_instruction")
    if len(clean_instruction) > MAX_INSTRUCTION:
        raise ValidationError("请求说明不能超过 20000 个字符", code="invalid_instruction")
    if "\x00" in clean_instruction:
        raise ValidationError("请求说明不能包含 NUL", code="invalid_instruction")
    async with db.session() as session:
        target = await session.get(User, target_agent_id)
    if target is None or target.type != "agent":
        raise NotFoundError("AI 空间不存在或无权访问", code="agent_not_found")
    if target.created_by != actor.id:
        # Do not reveal whether another human's agent exists.
        raise NotFoundError("AI 空间不存在或无权访问", code="agent_not_found")
    if target.status != "active":
        raise ValidationError("AI 账号不可用", code="agent_inactive")
    snapshots = await _snapshot_attachments(
        db, config, actor=actor, target_id=target.id, items=list(attachments or [])
    )
    now = now_iso()
    item = AgentRequest(
        id=f"req_{secrets.token_hex(12)}",
        from_user_id=actor.id,
        to_user_id=target.id,
        actor_id=actor.id,
        instruction=clean_instruction,
        attachments=snapshots,
        status="pending",
        result_ref=None,
        message="",
        created_at=now,
        updated_at=now,
        finished_at=None,
    )
    async with db.write_lock, db.session() as session:
        session.add(item)
        await session.commit()
    data = request_dict(item, from_name=actor.name, to_name=target.name, actor=actor)
    emit_event(
        "request.created",
        {"request_id": item.id, "from_user_id": actor.id, "to_user_id": target.id},
    )
    return data


async def list_requests(
    db: Database,
    *,
    actor: AuthUser,
    box: str = "all",
    status: str | None = None,
) -> list[dict[str, Any]]:
    if status is not None and status not in REQUEST_STATUSES:
        raise ValidationError(f"未知状态: {status}", code="invalid_status")
    if box not in {"all", "sent", "received"}:
        raise ValidationError("box 必须是 all、sent 或 received", code="invalid_box")
    owners = await _visible_owner_ids(db, actor)
    if actor.type == "agent":
        sent_clause = AgentRequest.from_user_id == actor.id
        received_clause = AgentRequest.to_user_id == actor.id
    else:
        sent_clause = AgentRequest.from_user_id == actor.id
        received_clause = AgentRequest.to_user_id.in_(owners - {actor.id})
    if box == "sent":
        condition = sent_clause
    elif box == "received":
        condition = received_clause
    else:
        condition = or_(sent_clause, received_clause)
    async with db.session() as session:
        statement = (
            select(AgentRequest)
            .where(condition)
            .order_by(AgentRequest.created_at.desc(), AgentRequest.id.desc())
        )
        if status:
            statement = statement.where(AgentRequest.status == status)
        rows = list((await session.execute(statement)).scalars().all())
    names = await _user_map(db, {r.from_user_id for r in rows} | {r.to_user_id for r in rows})
    return [
        request_dict(
            row,
            from_name=names[row.from_user_id].name if row.from_user_id in names else "",
            to_name=names[row.to_user_id].name if row.to_user_id in names else "",
            actor=actor,
        )
        for row in rows
    ]


async def get_request(db: Database, request_id: str, *, actor: AuthUser) -> dict[str, Any]:
    item = await _load_request(db, request_id)
    if not await _can_view_request(db, actor, item):
        raise NotFoundError("请求不存在或无权访问", code="request_not_found")
    names = await _user_map(db, {item.from_user_id, item.to_user_id})
    copy: DeliveryCopy | None = None
    result_ref = item.result_ref or {}
    copy_id = result_ref.get("copy_id") or result_ref.get("id")
    if isinstance(copy_id, str):
        async with db.session() as session:
            copy = await session.get(DeliveryCopy, copy_id)
    return request_dict(
        item,
        from_name=names[item.from_user_id].name if item.from_user_id in names else "",
        to_name=names[item.to_user_id].name if item.to_user_id in names else "",
        actor=actor,
        copy=copy,
    )


async def _load_for_agent(db: Database, request_id: str, actor: AuthUser) -> AgentRequest:
    if actor.type != "agent":
        raise ForbiddenError("只有该空间的 AI token 可以执行此操作", code="agent_only")
    item = await _load_request(db, request_id)
    if item.to_user_id != actor.id:
        raise NotFoundError("请求不存在或无权访问", code="request_not_found")
    return item


async def accept_request(db: Database, request_id: str, *, actor: AuthUser) -> dict[str, Any]:
    item = await _load_for_agent(db, request_id, actor)
    if item.status == "running":
        return await get_request(db, request_id, actor=actor)
    if item.status != "pending":
        raise ConflictError(f"请求状态为 {item.status}，不能接受", code="invalid_transition")
    item.status = "running"
    item.updated_at = now_iso()
    async with db.write_lock, db.session() as session:
        await session.merge(item)
        await session.commit()
    data = await get_request(db, request_id, actor=actor)
    emit_event(
        "request.status_changed",
        {"request_id": item.id, "status": "running", "from_status": "pending"},
    )
    return data


async def fail_request(
    db: Database, request_id: str, *, actor: AuthUser, message: str = ""
) -> dict[str, Any]:
    item = await _load_for_agent(db, request_id, actor)
    if item.status == "failed":
        return await get_request(db, request_id, actor=actor)
    if item.status == "done":
        raise ConflictError("请求已完成，不能标记失败", code="invalid_transition")
    item.status = "failed"
    item.message = (message or "")[:4000]
    stamp = now_iso()
    item.updated_at = stamp
    item.finished_at = stamp
    async with db.write_lock, db.session() as session:
        await session.merge(item)
        await session.commit()
    data = await get_request(db, request_id, actor=actor)
    emit_event(
        "request.status_changed",
        {"request_id": item.id, "status": "failed", "message": item.message},
    )
    return data


async def deliver_request(
    db: Database,
    *,
    actor: AuthUser,
    request_id: str,
    title: str,
    body: str,
    deliverable_type: str = "result",
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item = await _load_for_agent(db, request_id, actor)
    if item.status not in OPEN_STATUSES:
        raise ConflictError(f"请求状态为 {item.status}，不能交付", code="invalid_transition")
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValidationError("交付标题不能为空", code="invalid_title")
    if len(clean_title) > 200:
        raise ValidationError("标题不能超过 200 个字符", code="invalid_title")
    clean_body = body or ""
    if not clean_body.strip():
        raise ValidationError("交付内容不能为空", code="invalid_content")
    if len(clean_body) > MAX_BODY:
        raise ValidationError("交付内容过长", code="invalid_content")
    if "\x00" in clean_body:
        raise ValidationError("交付内容不能包含 NUL", code="invalid_content")
    stamp = now_iso()
    deliverable = Deliverable(
        id=f"delv_{secrets.token_hex(12)}",
        request_id=item.id,
        owner_id=actor.id,
        actor_id=actor.id,
        type=(deliverable_type or "result").strip()[:32] or "result",
        title=clean_title,
        body=clean_body,
        data=dict(data or {}),
        ai_generated=True,
        source="ai_request",
        created_at=stamp,
        updated_at=stamp,
    )
    async with db.write_lock, db.session() as session:
        session.add(deliverable)
        await session.commit()
    payload = {
        "request_id": item.id,
        "deliverable_id": deliverable.id,
        "deliverable_type": deliverable.type,
        **dict(data or {}),
    }
    result = await delivery.deliver(
        db,
        actor=actor,
        source_owner=actor.id,
        target_owner=item.from_user_id,
        source_ref={
            "table": "deliverables",
            "id": deliverable.id,
            "request_id": item.id,
            "owner_id": actor.id,
        },
        kind="request_result",
        title=clean_title,
        body=clean_body,
        data=payload,
    )
    copy_id = str(result["copy"]["id"])
    delivery_id = str(result["delivery"]["id"])
    item.status = "done"
    item.result_ref = {
        "mask": "copy",
        "table": "delivery_copies",
        "id": copy_id,
        "owner_id": item.from_user_id,
        "delivery_id": delivery_id,
        "deliverable_id": deliverable.id,
    }
    item.updated_at = now_iso()
    item.finished_at = item.updated_at
    async with db.write_lock, db.session() as session:
        await session.merge(item)
        await session.commit()
    payload = {
        "request": await get_request(db, item.id, actor=actor),
        "deliverable": deliverable_dict(deliverable),
        "delivery": result["delivery"],
        "copy": result["copy"],
    }
    emit_event(
        "request.delivered",
        {
            "request_id": item.id,
            "deliverable_id": deliverable.id,
            "delivery_id": delivery_id,
            "copy_id": copy_id,
        },
    )
    return payload


# ---------------------------------------------------------------------------
# Deliverables


async def list_deliverables(
    db: Database,
    *,
    actor: AuthUser,
    owner_id: str | None = None,
    request_id: str | None = None,
) -> list[dict[str, Any]]:
    owners = await _visible_owner_ids(db, actor)
    if owner_id is not None:
        if owner_id not in owners:
            raise NotFoundError("空间不存在或无权访问", code="space_not_found")
        owners = {owner_id}
    async with db.session() as session:
        statement = (
            select(Deliverable)
            .where(Deliverable.owner_id.in_(owners))
            .order_by(Deliverable.created_at.desc(), Deliverable.id.desc())
        )
        if request_id:
            statement = statement.where(Deliverable.request_id == request_id)
        rows = await session.execute(statement)
        return [deliverable_dict(item) for item in rows.scalars().all()]


async def get_deliverable(db: Database, deliverable_id: str, *, actor: AuthUser) -> dict[str, Any]:
    async with db.session() as session:
        item = await session.get(Deliverable, deliverable_id)
    if item is None:
        raise NotFoundError("交付物不存在", code="deliverable_not_found")
    await access.assert_can_view(db, actor, item.owner_id)
    return deliverable_dict(item)


# ---------------------------------------------------------------------------
# Weekly activity


def resolve_week(config: Config, week: str | None) -> tuple[str, datetime, datetime, str, str]:
    zone = ZoneInfo(config.timezone)
    if week:
        try:
            start = parse_week_label(week)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_week") from exc
    else:
        today = datetime.now(zone).date()
        start = week_start(today)
    end = week_end(start)
    start_local = datetime(start.year, start.month, start.day, tzinfo=zone)
    end_local = datetime(end.year, end.month, end.day, tzinfo=zone) + timedelta(days=1)
    return (
        week_label(start),
        start_local.astimezone(UTC),
        end_local.astimezone(UTC),
        start.isoformat(),
        end.isoformat(),
    )


def _in_window(stamp: str | None, start: datetime, end: datetime) -> bool:
    parsed = parse_iso(stamp)
    if parsed is None:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return start <= parsed < end


async def agent_activity(
    db: Database,
    config: Config,
    *,
    actor: AuthUser,
    agent_id: str,
    week: str | None = None,
) -> dict[str, Any]:
    agent = await get_agent(db, agent_id, actor=actor)
    label, start_dt, end_dt, start_date, end_date = resolve_week(config, week)
    async with db.session() as session:
        requests_rows = list(
            (
                await session.execute(
                    select(AgentRequest)
                    .where(AgentRequest.to_user_id == agent.id)
                    .order_by(AgentRequest.created_at.desc(), AgentRequest.id.desc())
                )
            )
            .scalars()
            .all()
        )
        deliverables_rows = list(
            (
                await session.execute(
                    select(Deliverable)
                    .where(Deliverable.owner_id == agent.id)
                    .order_by(Deliverable.created_at.desc(), Deliverable.id.desc())
                )
            )
            .scalars()
            .all()
        )
        deliveries_rows = list(
            (
                await session.execute(
                    select(Delivery)
                    .where(
                        or_(
                            Delivery.source_owner == agent.id,
                            Delivery.target_owner == agent.id,
                        )
                    )
                    .order_by(Delivery.created_at.desc(), Delivery.id.desc())
                )
            )
            .scalars()
            .all()
        )
        runs_rows = list(
            (
                await session.execute(
                    select(Run)
                    .where(Run.owner_id == agent.id)
                    .order_by(Run.created_at.desc(), Run.id.desc())
                )
            )
            .scalars()
            .all()
        )
    in_week_requests = [r for r in requests_rows if _in_window(r.created_at, start_dt, end_dt)]
    names = await _user_map(db, {r.from_user_id for r in requests_rows} | {agent.id})
    request_views = [
        request_dict(
            r,
            from_name=names[r.from_user_id].name if r.from_user_id in names else "",
            to_name=agent.name,
            actor=actor,
        )
        for r in in_week_requests
    ]
    week_deliverables = [
        deliverable_dict(d) for d in deliverables_rows if _in_window(d.created_at, start_dt, end_dt)
    ]
    week_deliveries = [
        {
            **delivery.delivery_dict(record),
            "direction": "sent" if record.source_owner == agent.id else "received",
        }
        for record in deliveries_rows
        if _in_window(record.created_at, start_dt, end_dt)
    ]
    week_runs = [
        {
            "id": run.id,
            "status": run.status,
            "script_name": run.script_name,
            "task_name": run.task_name,
            "created_at": run.created_at,
            "finished_at": run.finished_at,
        }
        for run in runs_rows
        if _in_window(run.created_at, start_dt, end_dt)
    ]
    unfinished = [
        request_dict(
            r,
            from_name=names[r.from_user_id].name if r.from_user_id in names else "",
            to_name=agent.name,
            actor=actor,
        )
        for r in in_week_requests
        if r.status in OPEN_STATUSES
    ]
    status_counts = {status: 0 for status in ("pending", "running", "done", "failed")}
    for row in in_week_requests:
        if row.status in status_counts:
            status_counts[row.status] += 1
    return {
        "agent": agent_dict(agent, self_view=actor.id == agent.id),
        "week": label,
        "week_start": start_date,
        "week_end": end_date,
        "requests": request_views,
        "status_counts": status_counts,
        "unfinished": unfinished,
        "deliverables": week_deliverables,
        "deliveries": week_deliveries,
        "runs": week_runs,
        "totals": {
            "requests": len(in_week_requests),
            "deliverables": len(week_deliverables),
            "deliveries": len(week_deliveries),
            "runs": len(week_runs),
        },
    }


async def agent_overview(
    db: Database, config: Config, *, actor: AuthUser, agent_id: str, week: str | None = None
) -> dict[str, Any]:
    """Read-only agent space page data: weekly activity plus all lists."""
    activity = await agent_activity(db, config, actor=actor, agent_id=agent_id, week=week)
    agent = activity["agent"]
    async with db.session() as session:
        all_requests = list(
            (
                await session.execute(
                    select(AgentRequest)
                    .where(
                        or_(
                            AgentRequest.to_user_id == agent_id,
                            AgentRequest.from_user_id == agent_id,
                        )
                    )
                    .order_by(AgentRequest.created_at.desc(), AgentRequest.id.desc())
                )
            )
            .scalars()
            .all()
        )
        all_deliverables = list(
            (
                await session.execute(
                    select(Deliverable)
                    .where(Deliverable.owner_id == agent_id)
                    .order_by(Deliverable.created_at.desc(), Deliverable.id.desc())
                )
            )
            .scalars()
            .all()
        )
        all_copies = list(
            (
                await session.execute(
                    select(DeliveryCopy)
                    .where(DeliveryCopy.owner_id == agent_id)
                    .order_by(DeliveryCopy.created_at.desc(), DeliveryCopy.id.desc())
                )
            )
            .scalars()
            .all()
        )
    names = await _user_map(db, {r.from_user_id for r in all_requests} | {agent_id})
    return {
        "activity": activity,
        "agent": agent,
        "requests": [
            request_dict(
                r,
                from_name=names[r.from_user_id].name if r.from_user_id in names else "",
                to_name=agent["name"],
                actor=actor,
            )
            for r in all_requests
        ],
        "deliverables": [deliverable_dict(item) for item in all_deliverables],
        "copies": [delivery.copy_dict(item) for item in all_copies],
    }
