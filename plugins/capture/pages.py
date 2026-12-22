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
from task_center.services import (
    ai_workflows,
    captures,
    period_actions,
    period_home,
    periods,
    reviews,
)
from task_center.services.captures import CAPTURE_SOURCES, CAPTURE_STATUSES

CAPTURE_PAGE = "capture"


def _state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _owner_query(owner_id: str | None) -> str:
    return "?" + urlencode({"owner_id": owner_id}) if owner_id else ""


def _gateway(state: AppState) -> Any:
    injected = getattr(state, "ai_gateway", None)
    if injected is not None:
        return injected
    from task_center.ai_gateway import AIGateway

    return AIGateway(state.config.ai, db=state.database)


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
            "notice": request.query_params.get("notice", ""),
            "error_query": request.query_params.get("ai_error", ""),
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

    @router.post("/capture/ai/classify")
    async def capture_ai_classify(request: Request) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            result = await ai_workflows.classify_captures(
                state.database, _gateway(state), actor=actor, owner_id=owner_id
            )
        except AppError as exc:
            return RedirectResponse(
                "/capture"
                + "?"
                + urlencode(
                    {"ai_error": exc.message, **({"owner_id": owner_id} if owner_id else {})}
                ),
                status_code=303,
            )
        status = str(result.get("status") or "")
        if status == "ok":
            notice = f"已生成 {len(result.get('suggestions') or [])} 条捕获整理建议（未自动修改）"
        elif status == "disabled":
            notice = "AI 已关闭：已跳过捕获分类"
        else:
            notice = f"AI 不可用（{result.get('error') or status}）：已跳过捕获分类"
        query = {"notice": notice}
        if owner_id:
            query["owner_id"] = owner_id
        return RedirectResponse("/capture?" + urlencode(query), status_code=303)

    @router.post("/capture/{capture_id}/ai/suggestion")
    async def capture_ai_suggestion(request: Request, capture_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        action = _form_text(form, "action", "accept").strip() or "accept"
        raw_index = _form_text(form, "index", "0").strip()
        index = int(raw_index) if raw_index.isdigit() else 0
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            await ai_workflows.decide_capture_suggestion(
                state.database,
                capture_id,
                action=action,
                index=index,
                actor=actor,
                owner_id=owner_id,
            )
        except AppError as exc:
            query = {"ai_error": exc.message}
            if owner_id:
                query["owner_id"] = owner_id
            return RedirectResponse("/capture?" + urlencode(query), status_code=303)
        notice = (
            "已采纳捕获整理建议（仅写入 meta，未自动归档/合并）"
            if action == "accept"
            else "已忽略捕获建议"
        )
        query = {"notice": notice}
        if owner_id:
            query["owner_id"] = owner_id
        return RedirectResponse("/capture?" + urlencode(query), status_code=303)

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
