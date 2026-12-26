"""JSON API routes for the P3A period domain (owner-scoped, CSRF via middleware).

All routes are mounted by the kernel app with the ``/api/v1`` prefix and cover:

* ``/periods*`` (ensure/list/get/close)
* ``/reviews*`` (get/save/confirm/skip/evidence)
* ``/captures*`` (CRUD + inbox)
* ``/plan-items*``
* ``/boundary-decisions*``
* ``/rollups*``
``/periods/adapt-legacy`` exposes the read-old/write-new adapter.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from task_center.api.deps import get_current_user
from task_center.api.state import AppState
from task_center.services import (
    captures,
    period_migration,
    periods,
    review_chat,
    review_materials,
    review_philosophy,
    review_process,
    reviews,
    rollup,
)
from task_center.services.auth import AuthUser

router = APIRouter(prefix="/api/v1")


def state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def actor_of(request: Request) -> AuthUser:
    return get_current_user(request)


class PeriodEnsure(BaseModel):
    kind: str
    key: str | None = None
    date: str | None = None
    length: int | None = None
    start_year: int | None = None
    anchor_date: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class CaptureCreate(BaseModel):
    title: str = ""
    body: str = ""
    source: str = "manual"
    link: str | None = None
    occurred_at: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class CaptureUpdate(BaseModel):
    title: str | None = None
    body: str | None = None
    link: str | None = None
    status: str | None = None
    occurred_at: str | None = None
    meta: dict[str, Any] | None = None
    period_id: str | None = None


class ReviewSave(BaseModel):
    intent: str | None = None
    input_summary: str | None = None
    output_text: str | None = None
    change_did: str | None = None
    change_self: str | None = None
    next_steps: str | None = None
    markdown: str | None = None
    note: str = ""


class EvidenceCreate(BaseModel):
    role: str = "input"
    source_type: str = "other"
    source_ref: str = ""
    text_snapshot: str = ""
    capture_id: str | None = None


class PlanItemCreate(BaseModel):
    title: str
    detail: str = ""
    period_id: str | None = None
    status: str = "open"
    source_capture_id: str | None = None
    sort_order: int = 0


class PlanItemUpdate(BaseModel):
    title: str | None = None
    detail: str | None = None
    status: str | None = None
    period_id: str | None = None
    clear_period: bool = False
    sort_order: int | None = None


class BoundaryDecisionCreate(BaseModel):
    child_kind: str
    child_key: str
    decision: str
    parent_kind: str | None = None
    note: str = ""


class AdaptRequest(BaseModel):
    apply: bool = False


class ReviewMessage(BaseModel):
    message: str


class ReviewSupplement(BaseModel):
    title: str = ""
    text: str = ""


class ReviewDraftAppend(BaseModel):
    content: str
    section_title: str = ""


class ReviewGapAction(BaseModel):
    action: str


class ReviewConfirmRequest(BaseModel):
    selected_keys: list[str] = Field(default_factory=list)


class PhilosophyItem(BaseModel):
    title: str


class PhilosophySave(BaseModel):
    items: list[PhilosophyItem] = Field(default_factory=list)


def _gateway_for(request: Request) -> Any:
    app = state(request)
    injected = getattr(app, "ai_gateway", None)
    if injected is not None:
        return injected
    from task_center.ai_gateway import AIGateway

    return AIGateway(app.config.ai, db=app.database)


def _optional_owner(request: Request) -> str | None:
    raw = request.query_params.get("owner_id")
    return raw or None


@router.post("/periods", status_code=200)
async def ensure_period(request: Request, payload: PeriodEnsure) -> dict[str, object]:
    app = state(request)
    return await periods.ensure_period(
        app.database,
        payload.kind,
        payload.key,
        date_value=payload.date,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
        length=payload.length,
        start_year=payload.start_year,
        anchor_date=payload.anchor_date,
        config=payload.config,
    )


@router.get("/periods")
async def list_periods(
    request: Request,
    kind: str | None = None,
    status: str | None = None,
    date: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    owner_id: str | None = None,
) -> dict[str, object]:
    app = state(request)
    items = await periods.list_periods(
        app.database,
        actor=actor_of(request),
        owner_id=owner_id,
        kind=kind,
        status=status,
        date_value=date,
        range_start=range_start,
        range_end=range_end,
    )
    return {"items": items, "total": len(items)}


@router.get("/periods/{period_id}")
async def get_period(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    actor = actor_of(request)
    period = await periods.get_period(
        app.database, period_id, actor=actor, owner_id=_optional_owner(request)
    )
    breadcrumb = await periods.period_breadcrumb(
        app.database, period.id, actor=actor, owner_id=period.owner_id
    )
    return {**periods.period_dict(period), "breadcrumb": breadcrumb}


@router.post("/periods/{period_id}/close")
async def close_period(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    return await periods.close_period(
        app.database,
        period_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.put("/boundary-decisions")
@router.post("/boundary-decisions")
async def set_boundary_decision(
    request: Request, payload: BoundaryDecisionCreate
) -> dict[str, object]:
    app = state(request)
    return await periods.set_boundary_decision(
        app.database,
        child_kind=payload.child_kind,
        child_key=payload.child_key,
        decision=payload.decision,
        parent_kind=payload.parent_kind,
        note=payload.note,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.get("/boundary-decisions")
async def list_boundary_decisions(
    request: Request, child_kind: str | None = None, owner_id: str | None = None
) -> dict[str, object]:
    app = state(request)
    items = await periods.list_boundary_decisions(
        app.database, actor=actor_of(request), owner_id=owner_id, child_kind=child_kind
    )
    return {"items": items, "total": len(items)}


@router.delete("/boundary-decisions/{decision_id}")
async def delete_boundary_decision(request: Request, decision_id: str) -> dict[str, object]:
    app = state(request)
    deleted = await periods.delete_boundary_decision_by_id(
        app.database,
        decision_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {"deleted": deleted, "id": decision_id}


@router.post("/boundary-decisions/reset")
async def reset_boundary_decision(
    request: Request, payload: BoundaryDecisionCreate
) -> dict[str, object]:
    app = state(request)
    deleted = await periods.delete_boundary_decision(
        app.database,
        child_kind=payload.child_kind,
        child_key=payload.child_key,
        parent_kind=payload.parent_kind,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {"reset": deleted, "child_kind": payload.child_kind, "child_key": payload.child_key}


@router.get("/periods/{period_id}/review")
async def get_period_review(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    summary = await reviews.get_review_for_period(
        app.database,
        period_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    process = await review_process.get_process_for_period(
        app.database,
        period_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {"review": summary, "summary": summary, "process": process}


@router.post("/periods/{period_id}/review", status_code=201)
async def start_period_review_api(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    result = await review_chat.start_or_resume(
        app.database,
        period_id,
        gateway=_gateway_for(request),
        config=app.config,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {
        "review": result.get("summary"),
        "summary": result.get("summary"),
        "process": result["process"],
        "state": result["state"],
        "started": result["started"],
    }


@router.get("/reviews/{review_id}")
async def get_review(request: Request, review_id: str) -> dict[str, object]:
    app = state(request)
    return await reviews.get_review(
        app.database, review_id, actor=actor_of(request), owner_id=_optional_owner(request)
    )


@router.patch("/reviews/{review_id}")
@router.put("/reviews/{review_id}")
async def save_review(request: Request, review_id: str, payload: ReviewSave) -> dict[str, object]:
    app = state(request)
    if payload.markdown is not None:
        return await reviews.edit_summary_markdown(
            app.database,
            review_id,
            payload.markdown,
            note=payload.note,
            actor=actor_of(request),
            owner_id=_optional_owner(request),
        )
    fields = payload.model_dump(exclude_none=True, exclude={"markdown", "note"})
    return await reviews.save_review(
        app.database,
        review_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
        fields=fields,
    )


@router.get("/reviews/{review_id}/revisions")
async def list_review_revisions(request: Request, review_id: str) -> dict[str, object]:
    app = state(request)
    items = await reviews.list_summary_revisions(
        app.database,
        review_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {"items": items, "total": len(items)}


@router.get("/reviews/{review_id}/revisions/{revision_id}")
async def get_review_revision(
    request: Request, review_id: str, revision_id: str
) -> dict[str, object]:
    app = state(request)
    revision = await reviews.get_summary_revision(
        app.database,
        revision_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    if revision["summary_id"] != review_id:
        from task_center.errors import NotFoundError

        raise NotFoundError("修改记录不存在", code="revision_not_found")
    return revision


@router.post("/reviews/{review_id}/evidence", status_code=201)
async def add_evidence(
    request: Request, review_id: str, payload: EvidenceCreate
) -> dict[str, object]:
    app = state(request)
    return await reviews.add_evidence(
        app.database,
        review_id=review_id,
        role=payload.role,
        source_type=payload.source_type,
        source_ref=payload.source_ref,
        text_snapshot=payload.text_snapshot,
        capture_id=payload.capture_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.get("/reviews/{review_id}/evidence")
async def list_evidence(
    request: Request, review_id: str, role: str | None = None
) -> dict[str, object]:
    app = state(request)
    items = await reviews.list_evidence(
        app.database,
        review_id,
        role=role,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {"items": items, "total": len(items)}


@router.delete("/evidence/{evidence_id}")
async def delete_evidence(request: Request, evidence_id: str) -> dict[str, object]:
    app = state(request)
    await reviews.delete_evidence(
        app.database, evidence_id, actor=actor_of(request), owner_id=_optional_owner(request)
    )
    return {"deleted": True, "id": evidence_id}


@router.post("/captures", status_code=201)
async def create_capture(request: Request, payload: CaptureCreate) -> dict[str, object]:
    app = state(request)
    return await captures.create_capture(
        app.database,
        title=payload.title,
        body=payload.body,
        source=payload.source,
        link=payload.link,
        occurred_at=payload.occurred_at,
        meta=payload.meta,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.get("/captures")
async def list_captures(
    request: Request,
    status: str | None = None,
    source: str | None = None,
    limit: int = 200,
    owner_id: str | None = None,
) -> dict[str, object]:
    app = state(request)
    items = await captures.list_captures(
        app.database,
        actor=actor_of(request),
        owner_id=owner_id,
        status=status,
        source=source,
        limit=limit,
    )
    return {"items": items, "total": len(items)}


@router.get("/captures/inbox")
async def capture_inbox(
    request: Request,
    source: str | None = None,
    limit: int = 200,
    owner_id: str | None = None,
) -> dict[str, object]:
    app = state(request)
    items = await captures.inbox(
        app.database,
        actor=actor_of(request),
        owner_id=owner_id,
        source=source,
        limit=limit,
    )
    return {"items": items, "total": len(items)}


@router.get("/captures/{capture_id}")
async def get_capture(request: Request, capture_id: str) -> dict[str, object]:
    app = state(request)
    capture = await captures.get_capture(
        app.database, capture_id, actor=actor_of(request), owner_id=_optional_owner(request)
    )
    return captures.capture_dict(capture)


@router.patch("/captures/{capture_id}")
async def update_capture(
    request: Request, capture_id: str, payload: CaptureUpdate
) -> dict[str, object]:
    app = state(request)
    actor = actor_of(request)
    owner = _optional_owner(request)
    result = await captures.update_capture(
        app.database,
        capture_id,
        title=payload.title,
        body=payload.body,
        link=payload.link,
        status=payload.status,
        meta=payload.meta,
        occurred_at=payload.occurred_at,
        actor=actor,
        owner_id=owner,
    )
    if payload.period_id is not None:
        result = await captures.link_capture(
            app.database, capture_id, period_id=payload.period_id, actor=actor, owner_id=owner
        )
    return result


@router.delete("/captures/{capture_id}")
async def delete_capture(request: Request, capture_id: str) -> dict[str, object]:
    app = state(request)
    await captures.delete_capture(
        app.database, capture_id, actor=actor_of(request), owner_id=_optional_owner(request)
    )
    return {"deleted": True, "id": capture_id}


@router.post("/plan-items", status_code=201)
async def create_plan_item(request: Request, payload: PlanItemCreate) -> dict[str, object]:
    app = state(request)
    return await captures.create_plan_item(
        app.database,
        title=payload.title,
        detail=payload.detail,
        period_id=payload.period_id,
        status=payload.status,
        source_capture_id=payload.source_capture_id,
        sort_order=payload.sort_order,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.get("/plan-items")
async def list_plan_items(
    request: Request,
    period_id: str | None = None,
    status: str | None = None,
    owner_id: str | None = None,
) -> dict[str, object]:
    app = state(request)
    items = await captures.list_plan_items(
        app.database,
        actor=actor_of(request),
        owner_id=owner_id,
        period_id=period_id,
        status=status,
    )
    return {"items": items, "total": len(items)}


@router.get("/plan-items/{item_id}")
async def get_plan_item(request: Request, item_id: str) -> dict[str, object]:
    app = state(request)
    item = await captures.get_plan_item(
        app.database, item_id, actor=actor_of(request), owner_id=_optional_owner(request)
    )
    return captures.plan_item_dict(item)


@router.patch("/plan-items/{item_id}")
async def update_plan_item(
    request: Request, item_id: str, payload: PlanItemUpdate
) -> dict[str, object]:
    app = state(request)
    return await captures.update_plan_item(
        app.database,
        item_id,
        title=payload.title,
        detail=payload.detail,
        status=payload.status,
        period_id=payload.period_id,
        sort_order=payload.sort_order,
        clear_period=payload.clear_period,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.delete("/plan-items/{item_id}")
async def delete_plan_item(request: Request, item_id: str) -> dict[str, object]:
    app = state(request)
    await captures.delete_plan_item(
        app.database, item_id, actor=actor_of(request), owner_id=_optional_owner(request)
    )
    return {"deleted": True, "id": item_id}


@router.get("/rollups/{period_id}")
async def rollup_plan(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    return await rollup.rollup_plan(
        app.database,
        period_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/rollups/{period_id}/regenerate")
async def regenerate_rollup(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    return await rollup.regenerate_rollup(
        app.database,
        period_id,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/adapt-legacy")
async def adapt_legacy(request: Request, payload: AdaptRequest) -> dict[str, object]:
    app = state(request)
    return await period_migration.adapt_legacy(
        app.database,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
        apply=payload.apply,
    )


# ---------------------------------------------------------------------------
# Issue #29: multi-turn review conversation, materials, philosophy, candidates


@router.get("/periods/{period_id}/materials")
async def get_period_materials(
    request: Request, period_id: str, include_raw: bool = False
) -> dict[str, object]:
    app = state(request)
    actor = actor_of(request)
    owner_id = _optional_owner(request) or actor.id
    period_row = await periods.get_period(app.database, period_id, actor=actor, owner_id=owner_id)
    period = periods.period_dict(period_row)
    process = await review_process.get_process_for_period(
        app.database, period_id, actor=actor, owner_id=owner_id
    )
    state_data = review_chat.chat_state(process)
    extras = list((state_data or {}).get("supplements") or [])
    materials = await review_materials.collect_materials(
        app.database,
        owner_id=owner_id,
        period=period,
        config=app.config,
        extras=extras,
        actor=actor,
        include_raw=include_raw,
        overrides={
            str(key): str(value)
            for key, value in ((state_data or {}).get("material_links") or {}).items()
        },
    )
    material_status = review_materials.material_state_status(state_data, materials)
    digest = review_materials.build_material_digest(
        materials, period=period, revision=material_status["revision_id"]
    )
    materials["digest"] = digest
    return {
        "period": period,
        "materials": materials,
        "material_digest": digest,
        "material_revision_id": material_status["revision_id"],
        "material_changed": bool(material_status["changed"] and material_status["has_outputs"]),
    }


@router.post("/periods/{period_id}/review/start")
async def start_period_review(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    result = await review_chat.start_or_resume(
        app.database,
        period_id,
        gateway=_gateway_for(request),
        config=app.config,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )
    return {
        "review": result.get("summary"),
        "summary": result.get("summary"),
        "process": result["process"],
        "state": result["state"],
        "started": result["started"],
    }


@router.post("/periods/{period_id}/review/messages")
async def post_period_review_message(
    request: Request, period_id: str, payload: ReviewMessage
) -> dict[str, object]:
    app = state(request)
    return await review_chat.send_message(
        app.database,
        period_id,
        payload.message,
        gateway=_gateway_for(request),
        config=app.config,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/{period_id}/review/summary/regenerate")
async def post_period_review_material_summary_regenerate(
    request: Request, period_id: str
) -> dict[str, object]:
    """Regenerate only the marked material summary; preserve chat history (issue #38)."""

    app = state(request)
    return await review_chat.regenerate_material_summary(
        app.database,
        period_id,
        gateway=_gateway_for(request),
        config=app.config,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/{period_id}/review/supplements", status_code=201)
async def post_period_review_supplement(
    request: Request, period_id: str, payload: ReviewSupplement
) -> dict[str, object]:
    app = state(request)
    return await review_chat.add_supplement(
        app.database,
        period_id,
        title=payload.title,
        text=payload.text,
        config=app.config,
        gateway=_gateway_for(request),
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/{period_id}/review/draft/append")
async def post_period_review_draft_append(
    request: Request, period_id: str, payload: ReviewDraftAppend
) -> dict[str, object]:
    app = state(request)
    return await review_chat.append_to_draft(
        app.database,
        period_id,
        content=payload.content,
        section_title=payload.section_title,
        config=app.config,
        gateway=_gateway_for(request),
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/{period_id}/review/gaps/{index}")
async def post_period_review_gap(
    request: Request, period_id: str, index: int, payload: ReviewGapAction
) -> dict[str, object]:
    app = state(request)
    return await review_chat.resolve_gap(
        app.database,
        period_id,
        index=index,
        action=payload.action,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/{period_id}/review/save")
async def save_period_review_summary(
    request: Request, period_id: str, payload: ReviewConfirmRequest | None = None
) -> dict[str, object]:
    app = state(request)
    keys = list(payload.selected_keys) if payload is not None else []
    return await review_chat.save_process_as_summary(
        app.database,
        period_id,
        selected_keys=keys,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.post("/periods/{period_id}/review/confirm")
async def confirm_period_review_with_candidates(
    request: Request, period_id: str, payload: ReviewConfirmRequest | None = None
) -> dict[str, object]:
    """Compatibility alias for the single-step save summary action."""
    app = state(request)
    keys = list(payload.selected_keys) if payload is not None else []
    return await review_chat.save_process_as_summary(
        app.database,
        period_id,
        selected_keys=keys,
        actor=actor_of(request),
        owner_id=_optional_owner(request),
    )


@router.get("/settings/review-philosophy")
async def get_review_philosophy(request: Request) -> dict[str, object]:
    app = state(request)
    actor = actor_of(request)
    if not actor.is_admin:
        from task_center.errors import ForbiddenError

        raise ForbiddenError("仅管理员可访问设置", code="admin_required")
    return {"items": review_philosophy.read_philosophy(app.config)}


@router.put("/settings/review-philosophy")
@router.post("/settings/review-philosophy")
async def save_review_philosophy(request: Request, payload: PhilosophySave) -> dict[str, object]:
    app = state(request)
    actor = actor_of(request)
    if not actor.is_admin:
        from task_center.errors import ForbiddenError

        raise ForbiddenError("仅管理员可访问设置", code="admin_required")
    from task_center.services import access

    await access.assert_can_write(app.database, actor, actor.id)
    items = review_philosophy.save_philosophy(
        app.config, [{"title": item.title} for item in payload.items]
    )
    return {"items": items}


@router.post("/settings/review-philosophy/reset")
async def reset_review_philosophy(request: Request) -> dict[str, object]:
    app = state(request)
    actor = actor_of(request)
    if not actor.is_admin:
        from task_center.errors import ForbiddenError

        raise ForbiddenError("仅管理员可访问设置", code="admin_required")
    return {"items": review_philosophy.reset_philosophy(app.config)}
