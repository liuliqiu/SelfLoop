"""Review plugin server-rendered pages (weekly planner / summaries).

All planner and summary routes live here and are mounted only when the bundled
``review`` plugin is enabled.  The domain services remain in
``task_center.services.{planner,planner_metrics,planner_summaries}`` for
compatibility; this module is the UI entry point contributed by the plugin.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import form_text as _form_text
from task_center.api.state import AppState
from task_center.config import Config
from task_center.errors import AppError, ValidationError
from task_center.services import planner, planner_metrics, planner_summaries
from task_center.weekutil import (
    parse_date,
    parse_week_label,
    week_end,
    week_label,
    week_start,
)


def _build_parent_ai(config: Any) -> Any:
    """Resolve the parent-summary AI builder.

    The kernel app module keeps a compatibility alias that tests patch
    (``task_center.api.app.build_parent_ai``); prefer it when present.
    """

    from task_center.api import app as app_module

    override = getattr(app_module, "build_parent_ai", None)
    if callable(override):
        return override(config)
    from task_center.ai import build_parent_ai

    return build_parent_ai(config)


def _state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _planner_tag_from_form(form: FormData) -> str:
    try:
        return planner.validate_tag_filter(_form_text(form, "tag")) or ""
    except ValidationError:
        return ""


def _planner_tag_input(form: FormData) -> str:
    """Read the slash-separated tag field, falling back to legacy fields."""
    raw = form.get("tag_input")
    if raw is not None:
        return str(raw).strip()
    level = _form_text(form, "tag_level", "work").strip()
    subtag = _form_text(form, "subtag").strip()
    return level + (f"/{subtag}" if subtag else "")


def _planner_week_from_form(form: FormData, config: Config, fallback: str | None = None) -> date:
    raw_date = _form_text(form, "entry_date").strip()
    if raw_date:
        try:
            return week_start(parse_date(raw_date))
        except ValueError:
            pass
    raw_week = _form_text(form, "week").strip()
    if raw_week:
        try:
            return parse_week_label(raw_week)
        except ValueError:
            pass
    if fallback:
        try:
            return week_start(parse_date(fallback))
        except ValueError:
            pass
    return week_start(planner.local_today(config))


def _planner_return_url(form: FormData, config: Config, *, entry_date: str | None = None) -> str:
    if entry_date:
        start = week_start(parse_date(entry_date))
    else:
        start = _planner_week_from_form(form, config)
    tag = _planner_tag_from_form(form)
    suffix = f"&tag={quote(tag)}" if tag else ""
    return f"/planner?week={week_label(start)}{suffix}"


def _planner_editor(
    form: dict[str, str],
    *,
    mode: str,
    entry_id: str | None = None,
    error: str = "",
) -> dict[str, Any]:
    edit = mode == "edit" and entry_id is not None
    return {
        "mode": mode,
        "entry_id": entry_id,
        "error": error,
        "open": True,
        "title": "编辑卡片" if edit else "新建卡片",
        "action": f"/planner/entries/{entry_id}/edit" if edit else "/planner/entries",
        "delete_action": f"/planner/entries/{entry_id}/delete" if edit else "",
        "form": form,
    }


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/planner")
    async def planner_page(
        request: Request,
        week: str | None = None,
        date: str | None = None,
        tag: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        try:
            start = planner.resolve_week_label(week, date, state.config)
        except ValueError:
            start = planner.resolve_week_label(None, None, state.config)
        await planner_summaries.ensure_previous_week_summary(
            state.database, state.config, actor=actor
        )
        data = await planner.week_view(
            state.database, state.config, start=start, tag=tag, actor=actor
        )
        return templates.TemplateResponse(
            request, "planner.html", _context(request, "planner", data=data)
        )

    @router.post("/planner/metrics")
    async def planner_metrics_save(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        start = _planner_week_from_form(form, state.config)
        week = week_label(start)
        try:
            weight_kg = planner_metrics.parse_optional_metric(
                _form_text(form, "weight_kg"), field="体重", maximum=500
            )
            commute_km = planner_metrics.parse_optional_metric(
                _form_text(form, "commute_km"), field="上班行程", maximum=100000
            )
            workdays = planner_metrics.parse_optional_int_metric(
                _form_text(form, "workdays"), field="工作天数", minimum=0, maximum=7
            )
            await planner_metrics.save_week_metrics(
                state.database,
                week,
                weight_kg=weight_kg,
                commute_km=commute_km,
                workdays=workdays,
                actor=actor,
            )
        except ValidationError as exc:
            data = await planner.week_view(
                state.database,
                state.config,
                start=start,
                tag=_planner_tag_from_form(form) or None,
                actor=actor,
            )
            return templates.TemplateResponse(
                request,
                "planner.html",
                _context(request, "planner", data=data, metrics_error=exc.message),
                status_code=exc.status_code,
            )
        return RedirectResponse(
            _planner_return_url(form, state.config),
            status_code=303,
        )

    @router.get("/planner/entries/new")
    async def planner_entry_new(
        request: Request,
        date: str | None = None,
        week: str | None = None,
        tag: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        try:
            chosen = parse_date(date) if date else planner.local_today(state.config)
        except ValueError:
            chosen = planner.local_today(state.config)
        options = await planner.tag_options(state.database, actor=get_current_user(request))
        try:
            initial_tag = planner.validate_tag_filter(tag) or "work"
        except ValidationError:
            initial_tag = "work"
        form = {
            "entry_date": chosen.isoformat(),
            "tag_input": planner.tag_label(initial_tag),
            "start_time": "",
            "end_time": "",
            "content": "",
        }
        return templates.TemplateResponse(
            request,
            "planner_entry_form.html",
            _context(
                request,
                "planner",
                entry=None,
                form=form,
                tag_options=options,
                week=week or week_label(chosen),
                tag=tag or "",
                error="",
            ),
        )

    @router.post("/planner/entries")
    async def planner_entry_create(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        values = {
            "entry_date": _form_text(form, "entry_date"),
            "tag_input": _planner_tag_input(form),
            "start_time": _form_text(form, "start_time"),
            "end_time": _form_text(form, "end_time"),
            "content": _form_text(form, "content"),
        }
        tag = str(values["tag_input"])
        try:
            entry = await planner.create_entry(
                state.database,
                entry_date=str(values["entry_date"]),
                tag=tag,
                start_time=str(values["start_time"]),
                end_time=str(values["end_time"]),
                content=str(values["content"]),
                actor=actor,
            )
        except ValidationError as exc:
            start = _planner_week_from_form(form, state.config)
            tag = _planner_tag_from_form(form)
            data = await planner.week_view(
                state.database,
                state.config,
                start=start,
                tag=tag or None,
                actor=actor,
            )
            editor = _planner_editor(values, mode="create", error=exc.message)
            return templates.TemplateResponse(
                request,
                "planner.html",
                _context(request, "planner", data=data, editor=editor),
                status_code=exc.status_code,
            )
        return RedirectResponse(
            _planner_return_url(form, state.config, entry_date=str(entry["entry_date"])),
            status_code=303,
        )

    @router.get("/planner/entries/{entry_id}/edit")
    async def planner_entry_edit_page(
        request: Request,
        entry_id: str,
        week: str | None = None,
        tag: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        entry = await planner.get_entry(state.database, entry_id, actor=actor, for_write=True)
        options = await planner.tag_options(state.database, actor=actor)
        form = {
            "entry_date": entry.entry_date,
            "tag_input": planner.tag_label(entry.tag),
            "start_time": entry.start_time or "",
            "end_time": entry.end_time or "",
            "content": entry.content,
        }
        return templates.TemplateResponse(
            request,
            "planner_entry_form.html",
            _context(
                request,
                "planner",
                entry=entry,
                form=form,
                tag_options=options,
                week=week or week_label(parse_date(entry.entry_date)),
                tag=tag or "",
                error="",
            ),
        )

    @router.post("/planner/entries/{entry_id}/edit")
    async def planner_entry_edit_submit(request: Request, entry_id: str) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        entry = await planner.get_entry(state.database, entry_id, actor=actor, for_write=True)
        form = await request.form()
        values = {
            "entry_date": _form_text(form, "entry_date"),
            "tag_input": _planner_tag_input(form),
            "start_time": _form_text(form, "start_time"),
            "end_time": _form_text(form, "end_time"),
            "content": _form_text(form, "content"),
        }
        tag = str(values["tag_input"])
        try:
            updated = await planner.update_entry(
                state.database,
                entry_id,
                entry_date=str(values["entry_date"]),
                tag=tag,
                start_time=str(values["start_time"]),
                end_time=str(values["end_time"]),
                content=str(values["content"]),
                actor=actor,
            )
        except ValidationError as exc:
            start = _planner_week_from_form(form, state.config, fallback=entry.entry_date)
            tag = _planner_tag_from_form(form)
            data = await planner.week_view(
                state.database,
                state.config,
                start=start,
                tag=tag or None,
                actor=actor,
            )
            editor = _planner_editor(
                values,
                mode="edit",
                entry_id=entry_id,
                error=exc.message,
            )
            return templates.TemplateResponse(
                request,
                "planner.html",
                _context(request, "planner", data=data, editor=editor),
                status_code=exc.status_code,
            )
        return RedirectResponse(
            _planner_return_url(form, state.config, entry_date=str(updated["entry_date"])),
            status_code=303,
        )

    @router.post("/planner/entries/{entry_id}/delete")
    async def planner_entry_delete(request: Request, entry_id: str) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        entry_date = await planner.delete_entry(
            state.database, entry_id, actor=get_current_user(request)
        )
        return RedirectResponse(
            _planner_return_url(form, state.config, entry_date=entry_date),
            status_code=303,
        )

    @router.post("/planner/entries/{entry_id}/move")
    async def planner_entry_move(request: Request, entry_id: str) -> Response:
        state: AppState = request.app.state.tc
        content_type = request.headers.get("content-type", "")
        try:
            if "application/json" in content_type:
                payload = await request.json()
            else:
                form = await request.form()
                payload = {"entry_date": _form_text(form, "entry_date")}
        except ValueError:
            return JSONResponse(
                {"error": {"code": "invalid_json", "message": "请求体不是合法 JSON"}},
                status_code=400,
            )
        raw_date = payload.get("entry_date") if isinstance(payload, dict) else None
        try:
            entry = await planner.move_entry(
                state.database,
                entry_id,
                entry_date=str(raw_date or ""),
                actor=get_current_user(request),
            )
        except AppError as exc:
            return JSONResponse(
                {"error": {"code": exc.code, "message": exc.message}},
                status_code=exc.status_code,
            )
        return JSONResponse({"entry": entry})

    @router.get("/summaries")
    async def summaries_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        await planner_summaries.ensure_previous_week_summary(
            state.database, state.config, actor=actor
        )
        roots = await planner_summaries.list_root_summaries(state.database, actor=actor)
        suggestions = await planner_summaries.build_suggestions(
            state.database, state.config, actor=actor
        )
        return templates.TemplateResponse(
            request,
            "summaries.html",
            _context(request, "summaries", summaries=roots, suggestions=suggestions),
        )

    @router.get("/summaries/new")
    async def summary_new_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        today = planner.local_today(state.config)
        form = {
            "title": "",
            "period_start": (today - timedelta(days=6)).isoformat(),
            "period_end": today.isoformat(),
            "content": "",
        }
        return templates.TemplateResponse(
            request,
            "summary_new.html",
            _context(request, "summaries", form=form, error=""),
        )

    @router.post("/summaries/new")
    async def summary_new_submit(request: Request) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        values = {
            "title": _form_text(form, "title"),
            "period_start": _form_text(form, "period_start"),
            "period_end": _form_text(form, "period_end"),
            "content": _form_text(form, "content"),
        }
        try:
            summary = await planner_summaries.create_standalone_summary(
                state.database,
                title=str(values["title"]),
                period_start=str(values["period_start"]),
                period_end=str(values["period_end"]),
                content=str(values["content"]),
                actor=get_current_user(request),
            )
        except AppError as exc:
            return templates.TemplateResponse(
                request,
                "summary_new.html",
                _context(request, "summaries", form=values, error=exc.message),
                status_code=exc.status_code,
            )
        return RedirectResponse(f"/summaries/{summary['id']}", status_code=303)

    @router.post("/summaries/generate-week")
    async def summary_generate_week(request: Request) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        week = _form_text(form, "week").strip()
        today = planner.local_today(state.config)
        try:
            start = (
                planner.resolve_week_label(week, None, state.config)
                if week
                else week_start(today) - timedelta(days=7)
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if week_end(start) >= today:
            raise ValidationError("当前周尚未结束，不能生成周总结")
        summary = await planner_summaries.generate_weekly_summary(
            state.database, state.config, start, actor=get_current_user(request)
        )
        return RedirectResponse(f"/summaries/{summary['id']}", status_code=303)

    @router.get("/summaries/{summary_id}/create-parent")
    async def summary_create_parent_page(
        request: Request,
        summary_id: str,
        start_id: str | None = None,
        end_id: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        plan = await planner_summaries.parent_plan(
            state.database,
            state.config,
            summary_id,
            start_id=start_id,
            end_id=end_id,
            actor=get_current_user(request),
        )
        return templates.TemplateResponse(
            request,
            "summary_create_parent.html",
            _context(request, "summaries", plan=plan, error=""),
        )

    @router.post("/summaries/{summary_id}/create-parent")
    async def summary_create_parent_submit(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        start_id = _form_text(form, "start_id")
        end_id = _form_text(form, "end_id")
        ai = _build_parent_ai(state.config.ai)
        actor = get_current_user(request)
        try:
            summary = await planner_summaries.create_parent_summary(
                state.database,
                state.config,
                summary_id,
                start_id=start_id,
                end_id=end_id,
                ai=ai,
                actor=actor,
            )
        except AppError as exc:
            plan = await planner_summaries.parent_plan(
                state.database,
                state.config,
                summary_id,
                start_id=start_id,
                end_id=end_id,
                actor=actor,
            )
            return templates.TemplateResponse(
                request,
                "summary_create_parent.html",
                _context(request, "summaries", plan=plan, error=exc.message),
                status_code=exc.status_code,
            )
        return RedirectResponse(f"/summaries/{summary['id']}", status_code=303)

    @router.get("/summaries/{summary_id}/append")
    async def summary_append_page(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        plan = await planner_summaries.append_plan(
            state.database, state.config, summary_id, actor=get_current_user(request)
        )
        return templates.TemplateResponse(
            request,
            "summary_append.html",
            _context(request, "summaries", plan=plan, error=""),
        )

    @router.post("/summaries/{summary_id}/append")
    async def summary_append_submit(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        parent_id = _form_text(form, "parent_id")
        ai = _build_parent_ai(state.config.ai)
        actor = get_current_user(request)
        try:
            parent = await planner_summaries.append_summary(
                state.database,
                state.config,
                summary_id,
                parent_id=parent_id,
                ai=ai,
                actor=actor,
            )
        except AppError as exc:
            plan = await planner_summaries.append_plan(
                state.database, state.config, summary_id, actor=actor
            )
            return templates.TemplateResponse(
                request,
                "summary_append.html",
                _context(request, "summaries", plan=plan, error=exc.message),
                status_code=exc.status_code,
            )
        return RedirectResponse(f"/summaries/{parent['id']}", status_code=303)

    @router.get("/summaries/{summary_id}/edit")
    async def summary_edit_page(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        summary = await planner_summaries.get_summary(
            state.database, summary_id, actor=get_current_user(request), for_write=True
        )
        return templates.TemplateResponse(
            request,
            "summary_edit.html",
            _context(request, "summaries", summary=summary, error=""),
        )

    @router.post("/summaries/{summary_id}/edit")
    async def summary_edit_submit(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        title = _form_text(form, "title")
        content = _form_text(form, "content")
        try:
            await planner_summaries.update_summary(
                state.database, summary_id, title=title, content=content, actor=actor
            )
        except AppError as exc:
            summary = await planner_summaries.get_summary(state.database, summary_id, actor=actor)
            return templates.TemplateResponse(
                request,
                "summary_edit.html",
                _context(request, "summaries", summary=summary, error=exc.message),
                status_code=exc.status_code,
            )
        return RedirectResponse(f"/summaries/{summary_id}", status_code=303)

    @router.post("/summaries/{summary_id}/regenerate")
    async def summary_regenerate_submit(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        ai = _build_parent_ai(state.config.ai)
        await planner_summaries.regenerate_summary(
            state.database,
            state.config,
            summary_id,
            ai=ai,
            actor=get_current_user(request),
        )
        return RedirectResponse(f"/summaries/{summary_id}", status_code=303)

    @router.post("/summaries/{summary_id}/delete")
    async def summary_delete_submit(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        parent_id = await planner_summaries.delete_summary(
            state.database, summary_id, actor=get_current_user(request)
        )
        if parent_id:
            return RedirectResponse(f"/summaries/{parent_id}", status_code=303)
        return RedirectResponse("/summaries", status_code=303)

    @router.get("/summaries/{summary_id}")
    async def summary_detail_page(request: Request, summary_id: str) -> Response:
        state: AppState = request.app.state.tc
        data = await planner_summaries.summary_detail(
            state.database, summary_id, state.config, actor=get_current_user(request)
        )
        return templates.TemplateResponse(
            request, "summary_detail.html", _context(request, "summaries", summary=data)
        )

    return router


__all__ = ["create_router"]
