"""P3B period/review/inbox/calendar/catch-up server-rendered pages.

Mounted by the bundled ``review`` plugin (``/periods*``).  All reads use the
logged-in account and support ``?owner_id=<agent_id>`` for read-only access to
AI spaces created by the human; every write goes through the core services
(``periods`` / ``reviews`` / ``captures`` / ``rollup`` / ``review_cadence``)
which enforce owner/write permissions.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import form_text as _form_text
from task_center.api.state import AppState
from task_center.errors import AppError, ValidationError
from task_center.services import (
    ai_workflows,
    captures,
    period_actions,
    period_home,
    periods,
    review_cadence,
    review_chat,
    review_materials,
    reviews,
    rollup,
)
from task_center.services.planner import local_today
from task_center.weekutil import parse_week_label, week_label, week_start

KINDS = ("week", "month", "quarter", "year", "multi_year")
CALENDAR_ROLLUP_KINDS = ("month", "quarter", "year", "multi_year")


def _state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _owner_query(owner_id: str | None) -> str:
    return "?" + urlencode({"owner_id": owner_id}) if owner_id else ""


def _empty_home_context(owner_id: str | None = None) -> dict[str, Any]:
    """Minimal safe home context for error branches (never raises UndefinedError)."""
    return {
        "week": "",
        "rhythm": {
            "stage": "",
            "label": "",
            "needs_attention": False,
            "prepare_date": "",
            "grace_until": "",
        },
        "owner_id": owner_id,
        "owner_query": _owner_query(owner_id),
        "can_write": False,
        "recent_captures": [],
        "recent_requests": [],
        "requests_total": 0,
        "deliveries_total": 0,
        "ai_state": {"enabled": False, "state": "disabled"},
        "breadcrumb": [],
    }


def _gateway(state: AppState) -> Any:
    injected = getattr(state, "ai_gateway", None)
    if injected is not None:
        return injected
    from task_center.ai_gateway import AIGateway

    return AIGateway(state.config.ai, db=state.database)


def _error_page(
    templates: Jinja2Templates,
    request: Request,
    *,
    template: str,
    page: str,
    status_code: int,
    message: str,
    **extra: Any,
) -> Response:
    return templates.TemplateResponse(
        request,
        template,
        _context(request, page, error=message, **extra),
        status_code=status_code,
    )


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # Home / period list page
    @router.get("/periods")
    async def periods_home(
        request: Request, owner_id: str | None = None, tab: str | None = None
    ) -> Response:
        tab_targets = {
            "timeline": "/periods/calendar",
            "catchup": "/periods/catchup",
            "planner": "/planner",
            "summaries": "/periods/summaries",
        }
        if tab in tab_targets:
            target = tab_targets[tab]
            return RedirectResponse(target + _owner_query(owner_id), status_code=303)
        state = _state(request)
        actor = get_current_user(request)
        today = local_today(state.config)
        try:
            home = await period_home.build_home_context(
                state.database,
                actor=actor,
                today=today,
                owner_id=owner_id,
                gateway=_gateway(state),
            )
        except AppError as exc:
            return _error_page(
                templates,
                request,
                template="period_home.html",
                page="periods",
                status_code=exc.status_code,
                message=exc.message,
                home=_empty_home_context(owner_id),
                owner_id=owner_id,
            )
        return templates.TemplateResponse(
            request,
            "period_home.html",
            _context(request, "periods", home=home, owner_id=owner_id, error=""),
        )

    # ------------------------------------------------------------------
    # Quick capture from home page
    @router.post("/periods/captures")
    async def periods_capture_create(request: Request) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            await period_actions.create_capture_from_form(
                state.database, form, actor=actor, owner_id=owner_id
            )
        except AppError as exc:
            try:
                home = await period_home.build_home_context(
                    state.database,
                    actor=actor,
                    today=local_today(state.config),
                    owner_id=owner_id,
                    gateway=_gateway(state),
                )
            except AppError:
                home = _empty_home_context(owner_id)
            return _error_page(
                templates,
                request,
                template="period_home.html",
                page="periods",
                status_code=exc.status_code,
                message=exc.message,
                home=home,
                owner_id=owner_id,
            )
        return RedirectResponse("/periods" + _owner_query(owner_id) + "#capture", status_code=303)

    # ------------------------------------------------------------------
    # Calendar / timeline page
    @router.get("/periods/calendar")
    async def periods_calendar(
        request: Request,
        kind: str | None = None,
        week: str | None = None,
        owner_id: str | None = None,
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        today = local_today(state.config)
        active_kind = kind if kind in KINDS else "week"
        current_week = week_label(week_start(today))
        selected_week = current_week
        if week:
            try:
                selected_week = week_label(parse_week_label(week))
            except ValueError:
                selected_week = current_week
        acting, target, can_write = await period_actions.resolve_target(
            state.database, actor=actor, owner_id=owner_id
        )
        if can_write and selected_week:
            await review_cadence.ensure_period_chain(
                state.database, "week", selected_week, actor=acting, owner_id=target
            )
        rows = await periods.list_periods(
            state.database, actor=acting, owner_id=target, kind=active_kind
        )
        if active_kind == "week" and selected_week not in {row["key"] for row in rows}:
            ws = parse_week_label(selected_week)
            we = ws + timedelta(days=6)
            rows.append(
                {
                    "id": "",
                    "kind": "week",
                    "key": selected_week,
                    "start_date": ws.isoformat(),
                    "end_date": we.isoformat(),
                    "parent_kind": "month",
                    "parent_key": selected_week[:4],
                    "status": "open",
                    "config": {},
                }
            )
        rows = list(reversed(rows))[:200]
        review_map = {
            item["period_id"]: item
            for item in await reviews.list_reviews(state.database, actor=acting, owner_id=target)
        }
        period_rows: list[dict[str, Any]] = []
        rollup_rows: list[dict[str, Any]] = []
        for row in rows:
            review = review_map.get(str(row.get("id") or ""))
            cov = None
            stale = False
            if row.get("id") and row["kind"] in CALENDAR_ROLLUP_KINDS:
                try:
                    plan = await rollup.rollup_plan(
                        state.database, str(row["id"]), actor=acting, owner_id=target
                    )
                    cov = plan["coverage"]
                    stale = bool(plan["stale"])
                    if active_kind == row["kind"]:
                        rollup_rows.append(plan)
                except AppError:
                    cov = None
            period_rows.append(
                {
                    **row,
                    "kind_label": period_home.kind_label(str(row["kind"])),
                    "status_label": period_home.PERIOD_STATUS_LABELS.get(
                        str(row.get("status")), str(row.get("status"))
                    ),
                    "status_class": "status-success"
                    if row.get("status") == "open"
                    else "status-muted",
                    "review_id": review["id"] if review else None,
                    "review_status_label": review_cadence.review_status_label(
                        str(review["status"]) if review else None
                    ),
                    "coverage": cov,
                    "stale": stale,
                }
            )
        decisions = await periods.list_boundary_decisions(
            state.database, actor=acting, owner_id=target
        )
        boundary_error = ""
        if request.query_params.get("boundary_error"):
            boundary_error = request.query_params.get("boundary_error", "")
        saved_kind = request.query_params.get("saved_kind", "")
        saved_key = request.query_params.get("saved_key", "")
        saved_decision = request.query_params.get("saved_decision", "")
        boundary_saved = (
            {"child_kind": saved_kind, "child_key": saved_key, "decision": saved_decision}
            if saved_kind and saved_key
            else None
        )
        if boundary_saved is not None:
            for decision in decisions:
                if decision["child_kind"] == saved_kind and decision["child_key"] == saved_key:
                    boundary_saved = decision
                    break
        prev_week = week_label(parse_week_label(selected_week) - timedelta(days=7))
        next_week = week_label(parse_week_label(selected_week) + timedelta(days=7))
        context = {
            "kinds": KINDS,
            "kind_labels": period_home.KIND_LABELS,
            "active_kind": active_kind,
            "selected_week": selected_week,
            "current_week": current_week,
            "prev_week": prev_week,
            "next_week": next_week,
            "period_rows": period_rows,
            "rollup_rows": rollup_rows,
            "decisions": decisions,
            "boundary_error": boundary_error,
            "boundary_saved": boundary_saved,
            "boundary_kind": request.query_params.get("boundary_kind", "week"),
            "boundary_key": request.query_params.get("boundary_key", ""),
            "boundary_decision": request.query_params.get("boundary_decision", "prev"),
            "multi_year_lengths": periods.MULTI_YEAR_LENGTHS,
            "default_start_year": today.year,
            "can_write": can_write,
            "owner_id": owner_id,
            "owner_query": _owner_query(owner_id),
            "home_href": "/periods" + _owner_query(owner_id),
            "catchup_href": "/periods/catchup" + _owner_query(owner_id),
            "error": request.query_params.get("error", ""),
        }
        return templates.TemplateResponse(
            request, "period_calendar.html", _context(request, "periods", **context)
        )

    @router.post("/periods/calendar/multi-year")
    async def periods_calendar_multi_year(request: Request) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            raw_length = _form_text(form, "length").strip() or "5"
            raw_year = _form_text(form, "start_year").strip()
            anchor = _form_text(form, "anchor_date").strip() or None
            try:
                length = int(raw_length)
                start_year = int(raw_year) if raw_year else None
            except ValueError as exc:
                raise ValidationError("多年块长度/起始年必须为数字", code="invalid_period") from exc
            if length not in periods.MULTI_YEAR_LENGTHS:
                raise ValidationError("多年块长度必须为 3、4 或 5 年", code="invalid_period")
            period = await periods.ensure_period(
                state.database,
                "multi_year",
                actor=actor,
                owner_id=owner_id,
                length=length,
                start_year=start_year,
                anchor_date=anchor,
            )
        except AppError as exc:
            query = urlencode(
                {"kind": "multi_year", "error": exc.message, "owner_id": owner_id or ""}
            )
            return RedirectResponse(f"/periods/calendar?{query}", status_code=303)
        query = urlencode(
            {"kind": "multi_year", "saved_key": period["key"], "owner_id": owner_id or ""}
        )
        return RedirectResponse(f"/periods/calendar?{query}", status_code=303)

    @router.post("/periods/calendar/boundary")
    async def periods_calendar_boundary(request: Request) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            child_kind = _form_text(form, "child_kind").strip() or "week"
            child_key = _form_text(form, "child_key").strip()
            decision = _form_text(form, "decision").strip() or "prev"
            note = _form_text(form, "note").strip()
            saved = await periods.set_boundary_decision(
                state.database,
                child_kind=child_kind,
                child_key=child_key,
                decision=decision,
                note=note,
                actor=actor,
                owner_id=owner_id,
            )
        except AppError as exc:
            query = urlencode({"error": exc.message, "owner_id": owner_id or ""})
            return RedirectResponse(f"/periods/calendar?{query}", status_code=303)
        query = urlencode(
            {
                "boundary_kind": child_kind,
                "boundary_key": child_key,
                "saved_kind": saved["child_kind"],
                "saved_key": saved["child_key"],
                "saved_decision": saved["decision"],
                "owner_id": owner_id or "",
            }
        )
        return RedirectResponse(f"/periods/calendar?{query}", status_code=303)

    @router.post("/periods/calendar/boundary/reset")
    async def periods_calendar_boundary_reset(request: Request) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            child_kind = _form_text(form, "child_kind").strip() or "week"
            child_key = _form_text(form, "child_key").strip()
            await periods.delete_boundary_decision(
                state.database,
                child_kind=child_kind,
                child_key=child_key,
                actor=actor,
                owner_id=owner_id,
            )
        except AppError as exc:
            query = urlencode({"error": exc.message, "owner_id": owner_id or ""})
            return RedirectResponse(f"/periods/calendar?{query}", status_code=303)
        query = urlencode(
            {"boundary_kind": child_kind, "boundary_key": child_key, "owner_id": owner_id or ""}
        )
        return RedirectResponse(f"/periods/calendar?{query}", status_code=303)

    # ------------------------------------------------------------------
    # Catch-up page
    @router.get("/periods/catchup")
    async def periods_catchup(request: Request, owner_id: str | None = None) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        today = local_today(state.config)
        acting, target, can_write = await period_actions.resolve_target(
            state.database, actor=actor, owner_id=owner_id
        )
        entries = await review_cadence.week_catchup_entries(
            state.database, actor=acting, owner_id=target, today=today, weeks=6
        )
        current_week = week_label(week_start(today))
        for entry in entries:
            entry["rhythm"] = {
                **entry["rhythm"],
                "badge_class": "status-failed"
                if entry["rhythm"]["is_overdue"]
                else ("status-warn" if entry["rhythm"]["needs_attention"] else "status-muted"),
            }
        pending_weeks = [
            entry["week"]
            for entry in entries
            if entry["status"] in ("missing", "draft") and entry["week"] != current_week
        ]
        context = {
            "entries": entries,
            "today": today.isoformat(),
            "current_week": current_week,
            "current_week_kind": "week",
            "current_rhythm": review_cadence.week_rhythm(current_week, today),
            "past_weeks_csv": ",".join(pending_weeks),
            "owner_id": owner_id,
            "owner_query": _owner_query(owner_id),
            "can_write": can_write,
            "home_href": "/periods" + _owner_query(owner_id),
            "calendar_href": "/periods/calendar" + _owner_query(owner_id),
            "review_href": "/periods/review" + _owner_query(owner_id),
            "summaries_href": "/periods/summaries" + _owner_query(owner_id),
            "catchup_filter": request.query_params.get("filter", ""),
            "notice": request.query_params.get("notice", ""),
            "rhythm_error": request.query_params.get("rhythm_error", ""),
            "error": "",
        }
        # Optional pending-review filter: ?filter=pending keeps only weeks needing action.
        if context["catchup_filter"] == "pending":
            context["entries"] = [entry for entry in entries if entry["needs_action"]]
        return templates.TemplateResponse(
            request, "period_catchup.html", _context(request, "periods", **context)
        )

    async def _catchup_action(
        request: Request, templates: Jinja2Templates, action: str
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        today = local_today(state.config)
        form = await request.form()
        raw_weeks = form.getlist("weeks")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            raw_list = [str(item) for item in raw_weeks]
            week_field = _form_text(form, "week").strip()
            if week_field:
                raw_list.append(week_field)
            week_keys = period_actions.validate_week_keys(raw_list)
            if action == "prepare":
                results = await review_cadence.prepare_weeks(
                    state.database, week_keys, actor=actor, owner_id=owner_id, today=today
                )
            elif action == "confirm":
                results = await review_cadence.confirm_weeks(
                    state.database, week_keys, actor=actor, owner_id=owner_id, today=today
                )
            else:
                results = await review_cadence.skip_weeks(
                    state.database, week_keys, actor=actor, owner_id=owner_id, today=today
                )
        except AppError as exc:
            query = urlencode({"rhythm_error": exc.message, "owner_id": owner_id or ""})
            return RedirectResponse(f"/periods/catchup?{query}", status_code=303)
        labels = {"prepare": "已预备", "confirm": "已确认", "skip": "已跳过"}
        names = ", ".join(str(item["week"]) for item in results)
        query = urlencode(
            {"notice": f"{labels.get(action, action)}: {names}", "owner_id": owner_id or ""}
        )
        return RedirectResponse(f"/periods/catchup?{query}", status_code=303)

    @router.post("/periods/catchup/prepare")
    async def periods_catchup_prepare(request: Request) -> Response:
        return await _catchup_action(request, templates, "prepare")

    @router.post("/periods/catchup/confirm")
    async def periods_catchup_confirm(request: Request) -> Response:
        return await _catchup_action(request, templates, "confirm")

    @router.post("/periods/catchup/skip")
    async def periods_catchup_skip(request: Request) -> Response:
        return await _catchup_action(request, templates, "skip")

    # ------------------------------------------------------------------
    # Period review detail/edit page
    async def _build_review_context(
        state: AppState,
        *,
        actor: Any,
        kind: str,
        key: str,
        owner_id: str | None,
        ensure: bool = True,
        ai_notice: str = "",
        ai_error: str = "",
    ) -> dict[str, Any]:
        period, target, can_write = await period_home.resolve_period_view(
            state.database, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=ensure
        )
        review = await reviews.get_review_for_period(
            state.database, str(period["id"]), actor=actor, owner_id=target
        )
        evidence = (
            await reviews.list_evidence(
                state.database, str(review["id"]), actor=actor, owner_id=target
            )
            if review
            else []
        )
        captures_rows = await period_actions.list_period_captures(
            state.database, actor=actor, owner_id=target, limit=100
        )
        plan_items = await captures.list_plan_items(
            state.database, actor=actor, owner_id=target, period_id=str(period["id"])
        )
        rollup_data = None
        if kind in CALENDAR_ROLLUP_KINDS:
            try:
                rollup_data = await rollup.rollup_plan(
                    state.database, str(period["id"]), actor=actor, owner_id=target
                )
            except AppError:
                rollup_data = None
        breadcrumb = await period_home.breadcrumb_for(
            state.database,
            kind=kind,
            key=str(period["key"]),
            owner_id=target,
            href_owner=owner_id,
            actor=actor,
        )
        rhythm = None
        if kind == "week":
            rhythm = review_cadence.week_rhythm(str(period["key"]), local_today(state.config))
        parent_info = None
        if period.get("parent_kind") and period.get("parent_key"):
            parent_info = {"kind": period["parent_kind"], "key": period["parent_key"]}
        status = str(review["status"]) if review else "missing"
        context = period_actions.period_review_context(
            period=period,
            review=review,
            evidence=evidence,
            captures_rows=captures_rows,
            plan_items=plan_items,
            rollup_data=rollup_data,
            breadcrumb=breadcrumb,
            rhythm=rhythm,
            can_write=can_write,
            owner_id=owner_id,
        )
        from task_center.services import ai_workflows

        ai_suggestions: list[dict[str, Any]] = []
        try:
            ai_suggestions = await ai_workflows.list_suggestions(
                state.database,
                kind="plan",
                period_id=str(period["id"]),
                actor=actor,
                owner_id=target,
                limit=5,
            )
        except AppError:
            ai_suggestions = []
        coach_messages = list(context.get("coach_messages") or [])
        context.update(
            {
                "ai_suggestions": ai_suggestions,
                "coach_messages": coach_messages,
                "ai_notice": ai_notice,
                "ai_error": ai_error,
                "kind_label": period_home.kind_label(kind),
                "review_status_label": review_cadence.review_status_label(status),
                "status": status,
                "status_class": period_home.REVIEW_STATUS_CLASSES.get(status, ""),
                "period_status_label": period_home.PERIOD_STATUS_LABELS.get(
                    str(period.get("status")), str(period.get("status"))
                ),
                "role_labels": period_home.ROLE_LABELS,
                "source_labels": period_home.EVIDENCE_SOURCE_LABELS,
                "plan_labels": period_home.PLAN_STATUS_LABELS,
                "parent": parent_info,
                "owner_query": _owner_query(owner_id),
                "home_href": "/periods" + _owner_query(owner_id),
                "calendar_href": "/periods/calendar" + _owner_query(owner_id),
                "error": "",
                "notice": "",
            }
        )
        return context

    def _review_url(kind: str, key: str, owner_id: str | None, **params: Any) -> str:
        query_parts = {}
        if owner_id:
            query_parts["owner_id"] = owner_id
        query_parts.update(params)
        suffix = "?" + urlencode(query_parts) if query_parts else ""
        return f"/periods/{kind}/{quote(key)}{suffix}"

    async def _workbench_context(
        state: AppState,
        *,
        actor: Any,
        kind: str,
        key: str,
        owner_id: str | None,
        view: str = "card",
        notice: str = "",
        error: str = "",
        ai_error: str = "",
    ) -> dict[str, Any]:
        period, target, can_write = await period_home.resolve_period_view(
            state.database, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=True
        )
        gateway = _gateway(state) if can_write else None
        data = await review_chat.build_review_view(
            state.database,
            period=period,
            owner_id=target,
            config=state.config,
            can_write=can_write,
            gateway=gateway,
            actor=actor,
        )
        breadcrumb = await period_home.breadcrumb_for(
            state.database,
            kind=kind,
            key=str(period["key"]),
            owner_id=target,
            href_owner=owner_id,
            actor=actor,
        )
        rhythm = (
            review_cadence.week_rhythm(str(period["key"]), local_today(state.config))
            if kind == "week"
            else None
        )
        review = data["review"]
        status = str(review["status"]) if review else "missing"
        markdown_html = ""
        if data["draft_markdown"]:
            from task_center.markdown import render_markdown

            markdown_html = render_markdown(data["draft_markdown"])
        active_view = "markdown" if view == "markdown" else "card"
        workbench = {
            "period": period,
            "kind_label": period_home.kind_label(kind),
            "review": review,
            "status": status,
            "review_status_label": review_cadence.review_status_label(status),
            "status_class": period_home.REVIEW_STATUS_CLASSES.get(status, ""),
            "period_status_label": period_home.PERIOD_STATUS_LABELS.get(
                str(period.get("status")), str(period.get("status"))
            ),
            "rhythm": rhythm,
            "breadcrumb": breadcrumb,
            "can_write": can_write,
            "owner_id": owner_id,
            "owner_query": _owner_query(owner_id),
            "home_href": "/periods" + _owner_query(owner_id),
            "calendar_href": "/periods/calendar" + _owner_query(owner_id),
            "catchup_href": "/periods/catchup" + _owner_query(owner_id),
            "review_href": "/periods/review" + _owner_query(owner_id),
            "summaries_href": "/periods/summaries" + _owner_query(owner_id),
            "summary_href": "/periods/summaries?kind="
            + quote(kind)
            + "&key="
            + quote(key)
            + ("&owner_id=" + quote(owner_id) if owner_id else ""),
            "planner_href": "/planner",
            "materials": data["materials"],
            "philosophy": data["philosophy"],
            "draft": data["draft"],
            "draft_markdown": data["draft_markdown"],
            "draft_markdown_html": markdown_html,
            "messages": data["messages"],
            "source_map": data["source_map"],
            "supplements": data["supplements"],
            "ended": data["ended"],
            "candidates": data["candidates"],
            "created_candidates": data["created_candidates"],
            "draft_view": active_view,
            "notice": notice,
            "error": error,
            "ai_error": ai_error,
            "current_kind": kind,
            "current_key": key,
            "kinds": KINDS,
            "kind_labels": period_home.KIND_LABELS,
            "category_labels": review_materials.CATEGORY_LABELS,
        }
        return workbench

    def _workbench_url(kind: str, key: str, owner_id: str | None, **params: Any) -> str:
        query: dict[str, Any] = {}
        if owner_id:
            query["owner_id"] = owner_id
        query.update({name: value for name, value in params.items() if value not in (None, "")})
        suffix = "?" + urlencode(query) if query else ""
        return f"/periods/{quote(kind)}/{quote(key)}{suffix}"

    def _redirect_to_review(
        kind: str, key: str, owner_id: str | None, **params: Any
    ) -> RedirectResponse:
        return RedirectResponse(_workbench_url(kind, key, owner_id, **params), status_code=303)

    @router.get("/periods/review")
    async def period_review_current(request: Request, owner_id: str | None = None) -> Response:
        state = _state(request)
        today = local_today(state.config)
        week = week_label(week_start(today))
        return RedirectResponse(_workbench_url("week", week, owner_id), status_code=303)

    @router.get("/periods/summaries")
    async def period_summaries_page(
        request: Request,
        kind: str | None = None,
        key: str | None = None,
        owner_id: str | None = None,
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        today = local_today(state.config)
        selected_kind = kind if kind in KINDS else "week"
        selected_key = (key or "").strip() or (
            week_label(week_start(today)) if selected_kind == "week" else ""
        )
        acting, target, can_write = await period_actions.resolve_target(
            state.database, actor=actor, owner_id=owner_id
        )
        period: dict[str, Any] | None = None
        review: dict[str, Any] | None = None
        markdown = ""
        error = ""
        if selected_key:
            try:
                period, _target, _cw = await period_home.resolve_period_view(
                    state.database,
                    actor=acting,
                    kind=selected_kind,
                    key=selected_key,
                    owner_id=owner_id,
                    ensure=False,
                )
            except AppError as exc:
                error = exc.message
            if period is not None:
                review = await reviews.get_review_for_period(
                    state.database, str(period["id"]), actor=acting, owner_id=target
                )
                if review is not None and review.get("status") == "confirmed":
                    markdown = review_chat.effective_review_markdown(review)
        markdown_html = ""
        if markdown:
            from task_center.markdown import render_markdown

            markdown_html = render_markdown(markdown)
        crumbs = (
            await period_home.breadcrumb_for(
                state.database,
                kind=selected_kind,
                key=str(period["key"]),
                owner_id=target,
                href_owner=owner_id,
                actor=acting,
            )
            if period is not None
            else []
        )
        context = {
            "period": period,
            "review": review,
            "markdown": markdown,
            "markdown_html": markdown_html,
            "breadcrumb": crumbs,
            "selected_kind": selected_kind,
            "selected_key": selected_key,
            "kinds": KINDS,
            "kind_labels": period_home.KIND_LABELS,
            "kind_label": period_home.kind_label(selected_kind),
            "can_write": can_write,
            "owner_id": owner_id,
            "owner_query": _owner_query(owner_id),
            "home_href": "/periods" + _owner_query(owner_id),
            "calenda_href": "/periods/calendar" + _owner_query(owner_id),
            "calendar_href": "/periods/calendar" + _owner_query(owner_id),
            "catchup_href": "/periods/catchup" + _owner_query(owner_id),
            "review_page_href": (
                f"/periods/{quote(selected_kind)}/{quote(str(period['key']))}"
                + _owner_query(owner_id)
                if period is not None
                else "/periods/review" + _owner_query(owner_id)
            ),
            "legacy_summaries_href": "/summaries",
            "error": error,
            "notice": request.query_params.get("notice", ""),
        }
        return templates.TemplateResponse(
            request,
            "period_summaries.html",
            _context(request, "periods", **context),
        )

    @router.get("/periods/{kind}/{key}")
    async def period_review_page(
        request: Request,
        kind: str,
        key: str,
        owner_id: str | None = None,
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        if kind not in periods.PERIOD_KINDS:
            return _error_page(
                templates,
                request,
                template="review_workbench.html",
                page="periods",
                status_code=404,
                message="周期不存在",
                period={
                    "kind": kind,
                    "key": key,
                    "start_date": "",
                    "end_date": "",
                    "status": "open",
                },
                kind_label=period_home.kind_label(kind),
                review=None,
                status="missing",
                review_status_label="未准备",
                status_class="",
                period_status_label="",
                rhythm=None,
                breadcrumb=[],
                can_write=False,
                owner_id=owner_id,
                owner_query=_owner_query(owner_id),
                home_href="/periods" + _owner_query(owner_id),
                calendar_href="/periods/calendar" + _owner_query(owner_id),
                catchup_href="/periods/catchup" + _owner_query(owner_id),
                review_href="/periods/review" + _owner_query(owner_id),
                summaries_href="/periods/summaries" + _owner_query(owner_id),
                summary_href="/periods/summaries" + _owner_query(owner_id),
                planner_href="/planner",
                materials={"categories": [], "gaps": [], "children": [], "notes": [], "total": 0},
                philosophy=[],
                draft=None,
                draft_markdown="",
                draft_markdown_html="",
                messages=[],
                source_map={},
                supplements=[],
                ended=False,
                candidates=[],
                created_candidates={},
                draft_view="card",
                current_kind=kind,
                current_key=key,
                kinds=KINDS,
                kind_labels=period_home.KIND_LABELS,
                category_labels={},
                notice="",
                error="",
                ai_error="",
            )
        view = "markdown" if request.query_params.get("view") == "markdown" else "card"
        done_map = {
            "started": "已开始复盘：AI 已根据当前材料给出草稿",
            "ended": "已结束复盘：当前为 Markdown 定稿，可继续讨论或确认",
            "confirmed": "复盘已确认：总结页已展示这份 Markdown",
            "continued": "已回到草稿继续讨论",
            "sent": "已发送并更新当前草稿",
            "supplement": "已补充材料并加入当前周期材料列表",
            "draft_added": "已写入当前草稿",
            "gap_now": "已标记为现在补充：请在对话中补充具体内容",
            "gap_next": "已标记为下周期加强，结束复盘时会进入候选",
        }
        request_notice = request.query_params.get("notice", "") or done_map.get(
            request.query_params.get("done", ""), ""
        )
        try:
            context = await _workbench_context(
                state,
                actor=actor,
                kind=kind,
                key=key,
                owner_id=owner_id,
                view=view,
                notice=request_notice,
                error=request.query_params.get("error", ""),
                ai_error=request.query_params.get("ai_error", ""),
            )
        except AppError as exc:
            return _error_page(
                templates,
                request,
                template="review_workbench.html",
                page="periods",
                status_code=exc.status_code,
                message=exc.message,
                period={
                    "kind": kind,
                    "key": key,
                    "start_date": "",
                    "end_date": "",
                    "status": "open",
                },
                kind_label=period_home.kind_label(kind),
                review=None,
                status="missing",
                review_status_label="未准备",
                status_class="",
                period_status_label="",
                rhythm=None,
                breadcrumb=[],
                can_write=False,
                owner_id=owner_id,
                owner_query=_owner_query(owner_id),
                home_href="/periods" + _owner_query(owner_id),
                calendar_href="/periods/calendar" + _owner_query(owner_id),
                catchup_href="/periods/catchup" + _owner_query(owner_id),
                review_href="/periods/review" + _owner_query(owner_id),
                summaries_href="/periods/summaries" + _owner_query(owner_id),
                summary_href="/periods/summaries" + _owner_query(owner_id),
                planner_href="/planner",
                materials={"categories": [], "gaps": [], "children": [], "notes": [], "total": 0},
                philosophy=[],
                draft=None,
                draft_markdown="",
                draft_markdown_html="",
                messages=[],
                source_map={},
                supplements=[],
                ended=False,
                candidates=[],
                created_candidates={},
                draft_view="card",
                current_kind=kind,
                current_key=key,
                kinds=KINDS,
                kind_labels=period_home.KIND_LABELS,
                category_labels={},
                notice="",
                error="",
                ai_error="",
            )
        if request.query_params.get("confirmed"):
            context["notice"] = "复盘已确认：总结页已展示这份 Markdown"
        elif request.query_params.get("skipped"):
            context["notice"] = "已跳过本周期复盘（无惩罚，下周期继续）"
        elif request.query_params.get("prepared"):
            context["notice"] = "已预备复盘草稿"
        return templates.TemplateResponse(
            request, "review_workbench.html", _context(request, "periods", **context)
        )

    @router.post("/periods/{kind}/{key}/review/messages")
    async def period_review_message(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        message = _form_text(form, "message")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.send_message(
                state.database,
                str(period["id"]),
                message,
                gateway=_gateway(state),
                config=state.config,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="sent", view="card")

    @router.post("/periods/{kind}/{key}/review/supplements")
    async def period_review_supplement(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.add_supplement(
                state.database,
                str(period["id"]),
                title=_form_text(form, "title"),
                text=_form_text(form, "text"),
                config=state.config,
                gateway=_gateway(state),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="supplement", view="card")

    @router.post("/periods/{kind}/{key}/review/draft")
    async def period_review_draft_append(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.append_to_draft(
                state.database,
                str(period["id"]),
                content=_form_text(form, "content"),
                section_title=_form_text(form, "section_title"),
                config=state.config,
                gateway=_gateway(state),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="draft_added", view="card")

    @router.post("/periods/{kind}/{key}/review/gaps/{index}")
    async def period_review_gap(request: Request, kind: str, key: str, index: int) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        action = _form_text(form, "action").strip() or "now"
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.resolve_gap(
                state.database,
                str(period["id"]),
                index=index,
                action=action,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        done = "gap_next" if action == "next_cycle" else "gap_now"
        return _redirect_to_review(kind, key, owner_id, done=done, view="card")

    @router.post("/periods/{kind}/{key}/review/end")
    async def period_review_end(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.end_review(
                state.database,
                str(period["id"]),
                config=state.config,
                gateway=_gateway(state),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="ended")

    @router.post("/periods/{kind}/{key}/review/continue")
    async def period_review_continue(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.continue_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="continued", view="card")

    @router.post("/periods/{kind}/{key}/review/confirm")
    async def period_review_confirm_new(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        raw_keys = [str(value) for value in form.getlist("keys") if str(value)]
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            existing = await reviews.get_review_for_period(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            if existing is not None and existing["status"] == "confirmed":
                return _redirect_to_review(kind, key, owner_id, confirmed=1)
            await review_chat.confirm_review_with_candidates(
                state.database,
                str(period["id"]),
                selected_keys=raw_keys,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, confirmed=1)

    @router.post("/periods/{kind}/{key}/prepare")
    async def period_prepare(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            if kind == "week":
                await review_cadence.prepare_week_review(
                    state.database,
                    key,
                    actor=actor,
                    owner_id=owner_id,
                    today=local_today(state.config),
                )
            else:
                period, target, _can_write = await period_home.resolve_period_view(
                    state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
                )
                await reviews.get_or_create_review(
                    state.database, str(period["id"]), actor=actor, owner_id=target
                )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, prepared=1), status_code=303)

    @router.post("/periods/{kind}/{key}/review/save")
    async def period_review_save(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        fields = {
            name: _form_text(form, name)
            for name in (
                "intent",
                "input_summary",
                "output_text",
                "change_did",
                "change_self",
                "next_steps",
            )
        }
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            await reviews.save_review(
                state.database, str(review["id"]), actor=actor, owner_id=target, fields=fields
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["form"] = {**context.get("form", {}), **fields}
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, saved=1), status_code=303)

    @router.post("/periods/{kind}/{key}/confirm")
    async def period_review_confirm(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            await reviews.confirm_review(
                state.database, str(review["id"]), actor=actor, owner_id=target
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, confirmed=1), status_code=303)

    @router.post("/periods/{kind}/{key}/skip")
    async def period_review_skip(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            await reviews.skip_review(
                state.database, str(review["id"]), actor=actor, owner_id=target
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, skipped=1), status_code=303)

    @router.post("/periods/{kind}/{key}/ai/prepare")
    async def period_ai_prepare(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            gateway = _gateway(state)
            if kind == "week":
                result = await ai_workflows.prepare_weekly_review(
                    state.database,
                    str(period["key"]),
                    gateway,
                    actor=actor,
                    owner_id=target,
                    today=local_today(state.config),
                )
            else:
                result = await ai_workflows.prepare_review_draft(
                    state.database,
                    str(period["id"]),
                    gateway,
                    actor=actor,
                    owner_id=target,
                    kind=f"{kind}_review",
                )
        except AppError as exc:
            return RedirectResponse(
                _review_url(kind, key, owner_id, ai_error=exc.message), status_code=303
            )
        status = str(result.get("status") or "")
        if status == "ok":
            notice = "AI 草稿已生成（未采纳，不会覆盖人工内容）"
        elif status == "disabled":
            notice = "AI 已关闭：已生成规则降级草稿"
        elif status == "unchanged":
            notice = "复盘已确认/跳过，未修改"
        else:
            notice = f"AI 不可用（{result.get('error') or status}）：已生成规则降级草稿"
        return RedirectResponse(_review_url(kind, key, owner_id, ai_notice=notice), status_code=303)

    @router.post("/periods/{kind}/{key}/ai/draft/{action}")
    async def period_ai_draft_decision(
        request: Request, kind: str, key: str, action: str
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            chosen = [str(value) for value in form.getlist("fields") if str(value)]
            await reviews.decide_ai_draft(
                state.database,
                str(review["id"]),
                action=action,
                fields=chosen or None,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return RedirectResponse(
                _review_url(kind, key, owner_id, ai_error=exc.message), status_code=303
            )
        notice = "已采纳 AI 草稿字段到人工字段" if action == "adopt" else "已忽略 AI 草稿"
        return RedirectResponse(_review_url(kind, key, owner_id, ai_notice=notice), status_code=303)

    @router.post("/periods/{kind}/{key}/ai/coach")
    async def period_ai_coach(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        message = _form_text(form, "message").strip()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            result = await ai_workflows.coach(
                state.database,
                str(review["id"]),
                message,
                _gateway(state),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return RedirectResponse(
                _review_url(kind, key, owner_id, ai_error=exc.message), status_code=303
            )
        if not result.get("ok"):
            error = str(result.get("error") or result.get("status") or "AI 不可用")
            return RedirectResponse(
                _review_url(kind, key, owner_id, ai_error=f"陪练不可用：{error}"), status_code=303
            )
        return RedirectResponse(
            _review_url(kind, key, owner_id, ai_notice="陪练已回复（AI 生成，仅建议不写入输出）"),
            status_code=303,
        )

    @router.post("/periods/{kind}/{key}/ai/plan-suggest")
    async def period_ai_plan_suggest(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await ai_workflows.suggest_plan(
                state.database,
                str(period["id"]),
                _gateway(state),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return RedirectResponse(
                _review_url(kind, key, owner_id, ai_error=exc.message), status_code=303
            )
        return RedirectResponse(
            _review_url(kind, key, owner_id, ai_notice="已生成计划建议（仅建议，需人工采纳创建）"),
            status_code=303,
        )

    @router.post("/periods/{kind}/{key}/ai/suggestion/{suggestion_id}/{action}")
    async def period_ai_suggestion_decision(
        request: Request, kind: str, key: str, suggestion_id: str, action: str
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            _p, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            if action == "adopt":
                raw_indexes = [
                    int(value) for value in form.getlist("indexes") if str(value).strip().isdigit()
                ]
                await ai_workflows.adopt_plan_suggestions(
                    state.database,
                    suggestion_id,
                    indexes=raw_indexes or None,
                    actor=actor,
                    owner_id=target,
                )
                notice = "已采纳 AI 计划建议并创建计划项"
            else:
                await ai_workflows.ignore_suggestion(
                    state.database, suggestion_id, actor=actor, owner_id=target
                )
                notice = "已忽略 AI 计划建议"
        except AppError as exc:
            return RedirectResponse(
                _review_url(kind, key, owner_id, ai_error=exc.message), status_code=303
            )
        return RedirectResponse(_review_url(kind, key, owner_id, ai_notice=notice), status_code=303)

    @router.post("/periods/{kind}/{key}/rollup")
    async def period_rollup(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, _target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            parent_kind = period.get("parent_kind")
            parent_key = period.get("parent_key")
            if not parent_kind or not parent_key:
                raise ValidationError("该周期没有可上卷的父周期", code="invalid_rollup")
            parent, parent_target, _ = await period_home.resolve_period_view(
                state.database,
                actor=actor,
                kind=str(parent_kind),
                key=str(parent_key),
                owner_id=owner_id,
            )
            result = await ai_workflows.generate_rollup_draft(
                state.database,
                str(parent["id"]),
                _gateway(state),
                actor=actor,
                owner_id=parent_target,
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        if result.get("generated"):
            notice = f"已生成上卷草稿：{parent_kind} {parent_key}"
        elif result.get("reason") == "parent_confirmed":
            notice = f"父周期 {parent_kind} {parent_key} 已确认，未覆盖人工内容（可能过期）"
        else:
            notice = f"上卷已刷新：{parent_kind} {parent_key}"
        return RedirectResponse(_review_url(kind, key, owner_id, rollup=notice), status_code=303)

    @router.post("/periods/{kind}/{key}/evidence")
    async def period_evidence_add(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            await reviews.add_evidence(
                state.database,
                review_id=str(review["id"]),
                role=_form_text(form, "role", "input"),
                source_type=_form_text(form, "source_type", "other"),
                source_ref=_form_text(form, "source_ref"),
                text_snapshot=_form_text(form, "text_snapshot"),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, saved=1), status_code=303)

    @router.post("/periods/{kind}/{key}/evidence/capture")
    async def period_evidence_capture(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        capture_id = _form_text(form, "capture_id").strip()
        role = _form_text(form, "role", "input")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            if not capture_id:
                raise ValidationError("请选择要关联的捕获项", code="invalid_evidence")
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            review = await reviews.get_or_create_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            await reviews.add_evidence(
                state.database,
                review_id=str(review["id"]),
                role=role,
                source_type="capture",
                capture_id=capture_id,
                actor=actor,
                owner_id=target,
            )
            await captures.link_capture(
                state.database,
                capture_id,
                period_id=str(period["id"]),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, saved=1), status_code=303)

    @router.post("/periods/{kind}/{key}/evidence/{evidence_id}/delete")
    async def period_evidence_delete(
        request: Request, kind: str, key: str, evidence_id: str
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            await reviews.delete_evidence(
                state.database, evidence_id, actor=actor, owner_id=owner_id
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, saved=1), status_code=303)

    @router.post("/periods/{kind}/{key}/plan-items")
    async def period_plan_item_create(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await captures.create_plan_item(
                state.database,
                title=_form_text(form, "title"),
                detail=_form_text(form, "detail"),
                period_id=str(period["id"]),
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, saved=1), status_code=303)

    @router.post("/periods/{kind}/{key}/plan-items/{item_id}")
    async def period_plan_item_update(
        request: Request, kind: str, key: str, item_id: str
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        action = _form_text(form, "action").strip()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            if action == "delete":
                await captures.delete_plan_item(
                    state.database, item_id, actor=actor, owner_id=owner_id
                )
            else:
                status = _form_text(form, "status").strip() or "open"
                await captures.update_plan_item(
                    state.database,
                    item_id,
                    status=status,
                    actor=actor,
                    owner_id=owner_id,
                )
        except AppError as exc:
            context = await _build_review_context(
                state, actor=actor, kind=kind, key=key, owner_id=owner_id, ensure=False
            )
            context["error"] = exc.message
            return templates.TemplateResponse(
                request,
                "period_review.html",
                _context(request, "periods", **context),
                status_code=exc.status_code,
            )
        return RedirectResponse(_review_url(kind, key, owner_id, saved=1), status_code=303)

    return router


__all__ = ["create_router"]
