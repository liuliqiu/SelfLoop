"""Capture plugin pages: inbox list, create/edit/archive/link/convert (P3B)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import form_text as _form_text
from task_center.api.state import AppState
from task_center.errors import AppError
from task_center.services import captures, period_actions, period_home, periods, reviews
from task_center.services.captures import CAPTURE_SOURCES, CAPTURE_STATUSES

CAPTURE_PAGE = "capture"


def _state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _owner_query(owner_id: str | None) -> str:
    return "?" + urlencode({"owner_id": owner_id}) if owner_id else ""


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    async def _render_inbox(
        request: Request,
        *,
        actor: Any,
        state: AppState,
        owner_id: str | None,
        status_filter: str | None,
        source_filter: str | None,
        form: dict[str, str] | None = None,
        error: str = "",
        status_code: int = 200,
    ) -> Response:
        acting, target, can_write = await period_actions.resolve_target(
            state.database, actor=actor, owner_id=owner_id
        )
        status = status_filter if status_filter in CAPTURE_STATUSES else None
        source = source_filter if source_filter in CAPTURE_SOURCES else None
        items = await captures.list_captures(
            state.database,
            actor=acting,
            owner_id=target,
            status=status,
            source=source,
            limit=200,
        )
        all_periods = await periods.list_periods(state.database, actor=acting, owner_id=target)
        review_rows = await period_actions.review_items_for_capture(
            state.database, actor=acting, owner_id=target
        )
        period_map = {str(p["id"]): p for p in all_periods}
        context = {
            "captures": items,
            "periods": list(reversed(all_periods))[:100],
            "period_map": period_map,
            "reviews": review_rows,
            "filters": {"status": status or "", "source": source or ""},
            "status_labels_items": [
                (value, period_home.CAPTURE_STATUS_LABELS.get(value, value))
                for value in CAPTURE_STATUSES
            ],
            "capture_status_labels": period_home.CAPTURE_STATUS_LABELS,
            "capture_sources": CAPTURE_SOURCES,
            "source_labels": period_home.CAPTURE_SOURCE_LABELS,
            "form": form or {"title": "", "body": "", "link": "", "source": ""},
            "can_write": can_write,
            "owner_id": owner_id,
            "owner_query": _owner_query(owner_id),
            "home_href": "/periods" + _owner_query(owner_id),
            "calendar_href": "/periods/calendar" + _owner_query(owner_id),
            "error": error,
        }
        return templates.TemplateResponse(
            request,
            "period_inbox.html",
            _context(request, CAPTURE_PAGE, **context),
            status_code=status_code,
        )

    @router.get("/capture")
    async def capture_page(
        request: Request,
        status: str | None = None,
        source: str | None = None,
        owner_id: str | None = None,
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        return await _render_inbox(
            request,
            actor=actor,
            state=state,
            owner_id=owner_id,
            status_filter=status,
            source_filter=source,
        )

    @router.post("/periods/captures/capture")
    async def capture_create_legacy(request: Request) -> Response:
        """Alias used by inbox forms when posted from the capture page."""
        return await _capture_create(request)

    async def _capture_create(request: Request) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        values = {
            "title": _form_text(form, "title"),
            "body": _form_text(form, "body"),
            "link": _form_text(form, "link"),
            "source": _form_text(form, "source"),
        }
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            capture = await period_actions.create_capture_from_form(
                state.database, form, actor=actor, owner_id=owner_id
            )
            period_id = _form_text(form, "period_id").strip()
            if period_id:
                await captures.link_capture(
                    state.database,
                    str(capture["id"]),
                    period_id=period_id,
                    actor=actor,
                    owner_id=owner_id,
                )
        except AppError as exc:
            return await _render_inbox(
                request,
                actor=actor,
                state=state,
                owner_id=owner_id,
                status_filter=None,
                source_filter=None,
                form=values,
                error=exc.message,
                status_code=exc.status_code,
            )
        return RedirectResponse("/capture" + _owner_query(owner_id), status_code=303)

    @router.post("/capture")
    async def capture_create(request: Request) -> Response:
        return await _capture_create(request)

    @router.post("/capture/{capture_id}/edit")
    async def capture_edit(request: Request, capture_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            await captures.update_capture(
                state.database,
                capture_id,
                title=_form_text(form, "title"),
                body=_form_text(form, "body"),
                link=_form_text(form, "link"),
                actor=actor,
                owner_id=owner_id,
            )
        except AppError as exc:
            return await _render_inbox(
                request,
                actor=actor,
                state=state,
                owner_id=owner_id,
                status_filter=None,
                source_filter=None,
                error=exc.message,
                status_code=exc.status_code,
            )
        return RedirectResponse("/capture" + _owner_query(owner_id), status_code=303)

    @router.post("/capture/{capture_id}/archive")
    async def capture_archive(request: Request, capture_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            await captures.archive_capture(
                state.database, capture_id, actor=actor, owner_id=owner_id
            )
        except AppError as exc:
            return await _render_inbox(
                request,
                actor=actor,
                state=state,
                owner_id=owner_id,
                status_filter=None,
                source_filter=None,
                error=exc.message,
                status_code=exc.status_code,
            )
        return RedirectResponse("/capture" + _owner_query(owner_id), status_code=303)

    @router.post("/capture/{capture_id}/link")
    async def capture_link(request: Request, capture_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        period_id = _form_text(form, "period_id").strip() or None
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            await captures.link_capture(
                state.database,
                capture_id,
                period_id=period_id,
                actor=actor,
                owner_id=owner_id,
            )
        except AppError as exc:
            return await _render_inbox(
                request,
                actor=actor,
                state=state,
                owner_id=owner_id,
                status_filter=None,
                source_filter=None,
                error=exc.message,
                status_code=exc.status_code,
            )
        return RedirectResponse("/capture" + _owner_query(owner_id), status_code=303)

    @router.post("/capture/{capture_id}/evidence")
    async def capture_to_evidence(request: Request, capture_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        review_id = _form_text(form, "review_id").strip()
        role = _form_text(form, "role", "input").strip() or "input"
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            if not review_id:
                raise AppError("请选择目标复盘", code="invalid_evidence", status_code=422)
            await reviews.add_evidence(
                state.database,
                review_id=review_id,
                role=role,
                source_type="capture",
                capture_id=capture_id,
                actor=actor,
                owner_id=owner_id,
            )
        except AppError as exc:
            return await _render_inbox(
                request,
                actor=actor,
                state=state,
                owner_id=owner_id,
                status_filter=None,
                source_filter=None,
                error=exc.message,
                status_code=exc.status_code,
            )
        return RedirectResponse("/capture" + _owner_query(owner_id), status_code=303)

    return router


__all__ = ["create_router"]
