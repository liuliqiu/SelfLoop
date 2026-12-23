"""JSON API routes for agents, requests, deliverables and deliveries (U4)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from task_center.api.deps import get_current_user
from task_center.api.schemas import (
    AgentCreate,
    AgentTokenCreate,
    CopyUpdate,
    DeliveryCreate,
    RequestCreate,
    RequestDeliver,
    RequestFail,
)
from task_center.api.state import AppState
from task_center.errors import ForbiddenError, ValidationError
from task_center.services import auth, delivery, requests

router = APIRouter(prefix="/api/v1")


def state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def _is_agent(request: Request) -> bool:
    user = get_current_user(request)
    return user.type == "agent"


# ---------------------------------------------------------------------------
# Agents (humans)


@router.post("/agents", status_code=201)
async def create_agent(request: Request, payload: AgentCreate) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    agent = await requests.create_agent(app.database, actor=actor, name=payload.name)
    result: dict[str, object] = {"agent": agent, **agent}
    if payload.token_name:
        record, plaintext = await auth.create_api_token(
            app.database, user=str(agent["id"]), name=payload.token_name
        )
        result["token"] = record
        result["token_plaintext"] = plaintext
    return result


@router.get("/agents")
async def list_agents(request: Request) -> dict[str, object]:
    app = state(request)
    items = await requests.list_agents(app.database, actor=get_current_user(request))
    return {"items": items, "total": len(items)}


@router.get("/agents/{agent_id}")
async def get_agent(request: Request, agent_id: str) -> dict[str, object]:
    app = state(request)
    agent = await requests.get_agent(app.database, agent_id, actor=get_current_user(request))
    return requests.agent_dict(agent, self_view=get_current_user(request).id == agent.id)


@router.post("/agents/{agent_id}/tokens", status_code=201)
async def create_agent_token(
    request: Request, agent_id: str, payload: AgentTokenCreate
) -> dict[str, object]:
    """Create an API token for an agent space (creator or the agent itself)."""
    app = state(request)
    actor = get_current_user(request)
    agent = await requests.get_agent(app.database, agent_id, actor=actor)
    if actor.type == "agent" and actor.id != agent.id:
        raise ForbiddenError("无权为该智能体创建 token", code="forbidden")
    record, plaintext = await auth.create_api_token(app.database, user=agent.id, name=payload.name)
    return {"token": record, "token_plaintext": plaintext}


@router.get("/agents/{agent_id}/activity")
async def agent_activity(
    request: Request, agent_id: str, week: str | None = None
) -> dict[str, object]:
    app = state(request)
    return await requests.agent_activity(
        app.database,
        app.config,
        actor=get_current_user(request),
        agent_id=agent_id,
        week=week,
    )


# ---------------------------------------------------------------------------
# Requests (humans)


@router.post("/requests", status_code=201)
async def create_request(request: Request, payload: RequestCreate) -> dict[str, object]:
    app = state(request)
    return await requests.create_request(
        app.database,
        app.config,
        actor=get_current_user(request),
        target_agent_id=payload.target_agent_id,
        instruction=payload.instruction,
        attachments=payload.attachments,
    )


@router.get("/requests")
async def list_requests(
    request: Request,
    box: str = "all",
    status: str | None = None,
) -> dict[str, object]:
    app = state(request)
    items = await requests.list_requests(
        app.database, actor=get_current_user(request), box=box, status=status
    )
    return {"items": items, "total": len(items)}


@router.get("/requests/{request_id}")
async def get_request(request: Request, request_id: str) -> dict[str, object]:
    app = state(request)
    return await requests.get_request(app.database, request_id, actor=get_current_user(request))


# ---------------------------------------------------------------------------
# Agent self-service (/me/requests) - API token (or agent identity) only


@router.get("/me/requests")
async def my_requests(
    request: Request, status: str | None = None, box: str = "received"
) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    if actor.type != "agent":
        raise ForbiddenError("只有智能体（AI 账号）token 可以访问 /me/requests", code="agent_only")
    items = await requests.list_requests(app.database, actor=actor, box=box, status=status)
    return {"items": items, "total": len(items)}


@router.get("/me/requests/{request_id}")
async def my_request(request: Request, request_id: str) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    if actor.type != "agent":
        raise ForbiddenError("只有智能体（AI 账号）token 可以访问 /me/requests", code="agent_only")
    return await requests.get_request(app.database, request_id, actor=actor)


@router.post("/me/requests/{request_id}/accept")
async def accept_request(request: Request, request_id: str) -> dict[str, object]:
    app = state(request)
    return await requests.accept_request(app.database, request_id, actor=get_current_user(request))


@router.post("/me/requests/{request_id}/deliver")
async def deliver_request(
    request: Request, request_id: str, payload: RequestDeliver
) -> dict[str, object]:
    app = state(request)
    return await requests.deliver_request(
        app.database,
        actor=get_current_user(request),
        request_id=request_id,
        title=payload.title,
        body=payload.body,
        deliverable_type=payload.type,
        data=payload.data,
    )


@router.post("/me/requests/{request_id}/fail")
async def fail_request(
    request: Request, request_id: str, payload: RequestFail | None = None
) -> dict[str, object]:
    app = state(request)
    message = payload.message if payload is not None else ""
    return await requests.fail_request(
        app.database, request_id, actor=get_current_user(request), message=message
    )


@router.get("/me/deliverables")
async def my_deliverables(request: Request) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    if actor.type != "agent":
        raise ForbiddenError(
            "只有智能体（AI 账号）token 可以访问 /me/deliverables", code="agent_only"
        )
    items = await requests.list_deliverables(app.database, actor=actor)
    return {"items": items, "total": len(items)}


@router.get("/me/activity")
async def my_activity(request: Request, week: str | None = None) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    if actor.type != "agent":
        raise ForbiddenError("只有智能体（AI 账号）token 可以访问 /me/activity", code="agent_only")
    return await requests.agent_activity(
        app.database, app.config, actor=actor, agent_id=actor.id, week=week
    )


# ---------------------------------------------------------------------------
# Deliverables & deliveries


@router.get("/deliverables")
async def list_deliverables(
    request: Request, owner_id: str | None = None, request_id: str | None = None
) -> dict[str, object]:
    app = state(request)
    items = await requests.list_deliverables(
        app.database, actor=get_current_user(request), owner_id=owner_id, request_id=request_id
    )
    return {"items": items, "total": len(items)}


@router.get("/deliverables/{deliverable_id}")
async def get_deliverable(request: Request, deliverable_id: str) -> dict[str, object]:
    app = state(request)
    return await requests.get_deliverable(
        app.database, deliverable_id, actor=get_current_user(request)
    )


@router.get("/deliveries")
async def list_deliveries(
    request: Request,
    box: str = Query("received", pattern="^(received|sent|all)$"),
    owner_id: str | None = None,
    kind: str | None = None,
) -> dict[str, object]:
    app = state(request)
    items = await delivery.list_deliveries(
        app.database, get_current_user(request), box=box, owner_id=owner_id, kind=kind
    )
    return {"items": items, "total": len(items)}


@router.post("/deliveries", status_code=201)
async def create_delivery(request: Request, payload: DeliveryCreate) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    data: dict[str, Any] = dict(payload.data)
    title = payload.title
    body = payload.body
    source_ref: dict[str, Any] = {
        "table": payload.source_type,
        "id": payload.source_id,
        "owner_id": actor.id,
    }
    if payload.source_type == "deliverable" and payload.source_id:
        item = await requests.get_deliverable(app.database, payload.source_id, actor=actor)
        title = title or item["title"]
        body = body or item["body"]
        data = {**item["data"], **data, "deliverable_id": item["id"]}
        source_ref = {
            "table": "deliverables",
            "id": item["id"],
            "owner_id": item["owner_id"],
        }
    elif payload.source_type == "copy" and payload.source_id:
        copy = await delivery.get_copy(app.database, payload.source_id, actor=actor)
        title = title or copy.title
        body = body or copy.body
        data = {**copy.data, **data, "source_copy_id": copy.id}
        source_ref = {
            "table": "delivery_copies",
            "id": copy.id,
            "owner_id": copy.owner_id,
            "origin": copy.origin,
        }
    elif payload.source_type == "upload" and payload.source_id:
        return await delivery.deliver_upload(
            app.config,
            app.database,
            actor=actor,
            source_owner=actor.id,
            target_owner=payload.target_owner,
            filename=payload.source_id,
            kind=payload.kind,
            title=payload.title or None,
        )
    if not title.strip() or not body.strip():
        raise ValidationError("投递需要标题和内容", code="invalid_delivery")
    return await delivery.deliver(
        app.database,
        actor=actor,
        source_owner=actor.id,
        target_owner=payload.target_owner,
        source_ref=source_ref,
        kind=payload.kind,
        title=title,
        body=body,
        data=data,
        config=app.config,
    )


@router.get("/deliveries/{delivery_id}")
async def get_delivery(request: Request, delivery_id: str) -> dict[str, object]:
    app = state(request)
    return await delivery.get_delivery(app.database, delivery_id, actor=get_current_user(request))


# ---------------------------------------------------------------------------
# Copies in a space (editable by the space owner)


@router.get("/copies")
async def list_copies(
    request: Request, owner_id: str | None = None, kind: str | None = None
) -> dict[str, object]:
    app = state(request)
    items = await delivery.list_copies(
        app.database, get_current_user(request), owner_id=owner_id, kind=kind
    )
    return {"items": items, "total": len(items)}


@router.get("/copies/{copy_id}")
async def get_copy(request: Request, copy_id: str) -> dict[str, object]:
    app = state(request)
    item = await delivery.get_copy(app.database, copy_id, actor=get_current_user(request))
    return delivery.copy_dict(item)


@router.patch("/copies/{copy_id}")
async def update_copy(request: Request, copy_id: str, payload: CopyUpdate) -> dict[str, object]:
    app = state(request)
    return await delivery.update_copy(
        app.database,
        copy_id,
        actor=get_current_user(request),
        title=payload.title,
        body=payload.body,
        data=payload.data,
    )
