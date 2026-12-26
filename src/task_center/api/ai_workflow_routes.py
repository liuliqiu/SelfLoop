"""JSON API routes for P4B AI-native workflows (owner-scoped, CSRF via middleware).

Endpoints:

* ``POST /reviews/{id_or_period}/ai/prepare`` and ``POST /periods/{id}/ai/prepare``
* ``POST /reviews/{id}/ai/coach`` (audience: logged-in owner; read-only AI spaces rejected)
* ``POST /reviews/{id}/ai/draft`` (adopt / ignore the stored AI draft)
* ``POST /periods/{id}/ai/rollup``
* ``POST /periods/{id}/ai/plan-suggest``
* ``GET /ai/suggestions``, ``POST /ai/suggestions/{id}/adopt|ignore``
* ``POST /captures/ai/classify``, ``POST /captures/{id}/ai/suggestion``
* ``POST /ai/maintenance/scan``
* ``GET|POST /ai/feedback``

AI is best-effort: responses always carry status/disabled/fallback/error fields
and never require a provider/key.  Tests inject a mock gateway on
``app.state.tc.ai_gateway`` (or configure ``provider = "mock"``).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from task_center.ai_gateway import AIGateway
from task_center.api.deps import get_current_user
from task_center.api.state import AppState
from task_center.errors import NotFoundError
from task_center.services import ai_workflows, review_chat, reviews

router = APIRouter(prefix="/api/v1")


def state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def actor_of(request: Request) -> Any:
    return get_current_user(request)


def gateway_for(request: Request) -> AIGateway | None:
    """Return the injected/test gateway or build one from app config."""

    app_state = state(request)
    injected = getattr(app_state, "ai_gateway", None)
    if injected is not None:
        return injected  # type: ignore[no-any-return]
    return AIGateway(app_state.config.ai, db=app_state.database)


def _owner(request: Request) -> str | None:
    return request.query_params.get("owner_id") or None


class PrepareRequest(BaseModel):
    force: bool = False


class CoachRequest(BaseModel):
    message: str = ""
    history: list[dict[str, str]] = Field(default_factory=list)


class DraftDecision(BaseModel):
    action: str = "adopt"
    fields: list[str] | None = None


class RollupRequest(BaseModel):
    force: bool = False


class ClassifyRequest(BaseModel):
    capture_ids: list[str] | None = None
    limit: int = 20


class CaptureSuggestionDecision(BaseModel):
    action: str = "accept"
    index: int = 0


class AdoptSuggestions(BaseModel):
    indexes: list[int] | None = None


class FeedbackRequest(BaseModel):
    verdict: str
    invocation_id: str | None = None
    target_type: str = ""
    target_ref: str = ""
    note: str = ""


async def _resolve_period_id(request: Request, ref: str, owner: str | None) -> str:
    app = state(request)
    actor = actor_of(request)
    try:
        existing = await reviews.get_review(app.database, ref, actor=actor, owner_id=owner)
        return str(existing["period_id"])
    except NotFoundError:
        pass
    try:
        period = await _period(request, ref, owner)
        return str(period["id"])
    except NotFoundError:
        raise NotFoundError("周期不存在", code="period_not_found") from None


async def _resolve_review_id(request: Request, ref: str, owner: str | None) -> str:
    app = state(request)
    actor = actor_of(request)
    try:
        existing = await reviews.get_review(app.database, ref, actor=actor, owner_id=owner)
        return str(existing["id"])
    except NotFoundError:
        pass
    period_id = await _resolve_period_id(request, ref, owner)
    summary = await reviews.get_review_for_period(
        app.database, period_id, actor=actor, owner_id=owner
    )
    if summary is None:
        raise NotFoundError("总结不存在", code="review_not_found")
    return str(summary["id"])


async def _period(request: Request, period_id: str, owner: str | None) -> dict[str, Any]:
    from task_center.services import periods

    app = state(request)
    period = await periods.get_period(
        app.database, period_id, actor=actor_of(request), owner_id=owner
    )
    return periods.period_dict(period)


@router.post("/periods/{period_id}/ai/prepare")
async def prepare_period_ai(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    return await ai_workflows.prepare_review_draft(
        app.database,
        period_id,
        gateway_for(request),
        actor=actor_of(request),
        owner_id=_owner(request),
    )


@router.post("/reviews/{review_ref}/ai/prepare")
async def prepare_review_ai(request: Request, review_ref: str) -> dict[str, object]:
    app = state(request)
    owner = _owner(request)
    period_id = await _resolve_period_id(request, review_ref, owner)
    return await ai_workflows.prepare_review_draft(
        app.database,
        period_id,
        gateway_for(request),
        actor=actor_of(request),
        owner_id=owner,
    )


@router.post("/periods/{period_id}/ai/weekly-draft")
async def ensure_weekly_draft_api(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    owner = _owner(request)
    period = await _period(request, period_id, owner)
    if period["kind"] != "week":
        return {"action": "not_week", "week": period["key"], "status": "skipped"}
    return await ai_workflows.ensure_weekly_draft(
        app.database,
        gateway_for(request),
        actor=actor_of(request),
        owner_id=owner,
        today=date.fromisoformat(period["end_date"]),
    )


@router.post("/reviews/{review_id}/ai/coach")
async def coach_review(
    request: Request, review_id: str, payload: CoachRequest
) -> dict[str, object]:
    app = state(request)
    return await ai_workflows.coach(
        app.database,
        review_id,
        payload.message,
        gateway_for(request),
        history=payload.history,
        actor=actor_of(request),
        owner_id=_owner(request),
    )


@router.post("/reviews/{review_id}/ai/draft")
async def decide_review_ai_draft(
    request: Request, review_id: str, payload: DraftDecision
) -> dict[str, object]:
    app = state(request)
    owner = _owner(request)
    period_id = await _resolve_period_id(request, review_id, owner)
    result = await review_chat.decide_process_ai_draft(
        app.database,
        period_id,
        action=payload.action,
        fields=payload.fields,
        actor=actor_of(request),
        owner_id=owner,
    )
    return {
        "review": None,
        "process": result,
        "ai_draft": result.get("ai_draft"),
        "action": payload.action,
    }


@router.post("/periods/{period_id}/ai/rollup")
async def rollup_ai(
    request: Request, period_id: str, payload: RollupRequest | None = None
) -> dict[str, object]:
    app = state(request)
    force = bool(payload.force) if payload is not None else False
    return await ai_workflows.generate_rollup_draft(
        app.database,
        period_id,
        gateway_for(request),
        actor=actor_of(request),
        owner_id=_owner(request),
        force=force,
    )


@router.post("/periods/{period_id}/ai/plan-suggest")
async def plan_suggest(request: Request, period_id: str) -> dict[str, object]:
    app = state(request)
    return await ai_workflows.suggest_plan(
        app.database,
        period_id,
        gateway_for(request),
        actor=actor_of(request),
        owner_id=_owner(request),
    )


@router.get("/ai/suggestions")
async def get_suggestions(
    request: Request,
    kind: str | None = None,
    period_id: str | None = None,
    status: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    app = state(request)
    items = await ai_workflows.list_suggestions(
        app.database,
        kind=kind,
        period_id=period_id,
        status=status,
        actor=actor_of(request),
        owner_id=_owner(request),
        limit=limit,
    )
    return {"items": items, "total": len(items)}


@router.post("/ai/suggestions/{suggestion_id}/adopt")
async def adopt_suggestion(
    request: Request, suggestion_id: str, payload: AdoptSuggestions | None = None
) -> dict[str, object]:
    app = state(request)
    indexes = payload.indexes if payload is not None else None
    return await ai_workflows.adopt_plan_suggestions(
        app.database,
        suggestion_id,
        indexes=indexes,
        actor=actor_of(request),
        owner_id=_owner(request),
    )


@router.post("/ai/suggestions/{suggestion_id}/ignore")
async def ignore_suggestion(request: Request, suggestion_id: str) -> dict[str, object]:
    app = state(request)
    return await ai_workflows.ignore_suggestion(
        app.database, suggestion_id, actor=actor_of(request), owner_id=_owner(request)
    )


@router.post("/captures/ai/classify")
async def classify_captures_api(
    request: Request, payload: ClassifyRequest | None = None
) -> dict[str, object]:
    app = state(request)
    ids = payload.capture_ids if payload is not None else None
    limit = payload.limit if payload is not None else 20
    return await ai_workflows.classify_captures(
        app.database,
        gateway_for(request),
        capture_ids=ids,
        actor=actor_of(request),
        owner_id=_owner(request),
        limit=limit,
    )


@router.post("/captures/{capture_id}/ai/suggestion")
async def decide_capture_suggestion_api(
    request: Request, capture_id: str, payload: CaptureSuggestionDecision
) -> dict[str, object]:
    app = state(request)
    return await ai_workflows.decide_capture_suggestion(
        app.database,
        capture_id,
        action=payload.action,
        index=payload.index,
        actor=actor_of(request),
        owner_id=_owner(request),
    )


@router.post("/ai/maintenance/scan")
async def maintenance_scan_api(request: Request) -> dict[str, object]:
    app = state(request)
    return await ai_workflows.maintenance_scan(
        app.database,
        gateway_for(request),
        actor=actor_of(request),
        owner_id=_owner(request),
    )


@router.get("/ai/feedback")
async def get_feedback(
    request: Request,
    invocation_id: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    app = state(request)
    items = await ai_workflows.list_feedback(
        app.database,
        invocation_id=invocation_id,
        actor=actor_of(request),
        owner_id=_owner(request),
        limit=limit,
    )
    return {"items": items, "total": len(items)}


@router.post("/ai/feedback", status_code=201)
async def post_feedback(request: Request, payload: FeedbackRequest) -> dict[str, object]:
    app = state(request)
    row = await ai_workflows.record_feedback(
        app.database,
        verdict=payload.verdict,
        invocation_id=payload.invocation_id,
        target_type=payload.target_type,
        target_ref=payload.target_ref,
        note=payload.note,
        actor=actor_of(request),
        owner_id=_owner(request),
    )
    return dict(row)


@router.get("/ai/review-sections")
async def review_sections_placeholder(request: Request) -> dict[str, object]:
    """Minimal read-only AI status endpoint for pages (enabled + provider state)."""

    gateway = gateway_for(request)
    status = gateway.status() if gateway is not None else {"enabled": False, "state": "disabled"}
    return {"ai": status}


__all__ = ["gateway_for", "router"]
