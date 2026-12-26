"""P3B period/review/inbox/calendar/catch-up server-rendered pages.

Mounted by the bundled ``review`` plugin (``/periods*``).  All reads use the
logged-in account and support ``?owner_id=<agent_id>`` for read-only access to
AI spaces created by the human; every write goes through the core services
(``periods`` / ``reviews`` / ``captures`` / ``rollup`` / ``review_cadence``)
which enforce owner/write permissions.
"""

from __future__ import annotations

import contextlib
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
    review_process,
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
            default_parent = periods.default_parent_key("week", ws, we)
            rows.append(
                {
                    "id": "",
                    "kind": "week",
                    "key": selected_week,
                    "start_date": ws.isoformat(),
                    "end_date": we.isoformat(),
                    "parent_kind": default_parent[0] if default_parent else "month",
                    "parent_key": default_parent[1] if default_parent else None,
                    "status": "open",
                    "config": {},
                }
            )
        rows = list(reversed(rows))[:200]
        review_map = {
            item["period_id"]: item
            for item in await reviews.list_reviews(state.database, actor=acting, owner_id=target)
        }
        process_map = await review_process.list_processes_for_periods(
            state.database,
            [str(row.get("id") or "") for row in rows if row.get("id")],
            actor=acting,
            owner_id=target,
        )
        period_rows: list[dict[str, Any]] = []
        rollup_rows: list[dict[str, Any]] = []
        for row in rows:
            review = review_map.get(str(row.get("id") or ""))
            process = process_map.get(str(row.get("id") or ""))
            if review is not None:
                derived_status = "saved"
            elif process is not None and process.get("skipped_at"):
                derived_status = "skipped"
            elif process is not None:
                derived_status = "in_progress"
            else:
                derived_status = "missing"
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
                    "review_status": derived_status,
                    "review_status_label": review_cadence.review_status_label(derived_status),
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
            if entry["status"] in ("missing", "in_progress") and entry["week"] != current_week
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
            else:
                results = await review_cadence.skip_weeks(
                    state.database, week_keys, actor=actor, owner_id=owner_id, today=today
                )
        except AppError as exc:
            query = urlencode({"rhythm_error": exc.message, "owner_id": owner_id or ""})
            return RedirectResponse(f"/periods/catchup?{query}", status_code=303)
        labels = {"prepare": "已打开复盘过程", "skip": "已跳过"}
        names = ", ".join(str(item["week"]) for item in results)
        query = urlencode(
            {"notice": f"{labels.get(action, action)}: {names}", "owner_id": owner_id or ""}
        )
        return RedirectResponse(f"/periods/catchup?{query}", status_code=303)

    @router.post("/periods/catchup/prepare")
    async def periods_catchup_prepare(request: Request) -> Response:
        return await _catchup_action(request, templates, "prepare")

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
        status = "saved" if review else "missing"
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
        include_raw: bool = False,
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
            include_raw=include_raw,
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
        summary = data["summary"]
        view_state = data["view_state"]
        markdown_html = ""
        if data["draft_markdown"]:
            from task_center.markdown import render_markdown

            markdown_html = render_markdown(data["draft_markdown"])
        summary_html = ""
        if data["summary_markdown"]:
            from task_center.markdown import render_markdown

            summary_html = render_markdown(data["summary_markdown"])
        revisions: list[dict[str, Any]] = []
        if summary is not None:
            revisions = await reviews.list_summary_revisions(
                state.database, str(summary["id"]), actor=actor, owner_id=target
            )
        boundary_switch: dict[str, Any] | None = None
        if kind == "week":
            week_start_date, week_end_date = periods.key_bounds("week", str(period["key"]))
            if (week_start_date.year, week_start_date.month) != (
                week_end_date.year,
                week_end_date.month,
            ):
                start_month_key = periods.month_key(week_start_date)
                counts: dict[str, int] = {}
                first_dates: dict[str, Any] = {}
                last_dates: dict[str, Any] = {}
                cursor = week_start_date
                while cursor <= week_end_date:
                    mk = periods.month_key(cursor)
                    counts[mk] = counts.get(mk, 0) + 1
                    first_dates.setdefault(mk, cursor)
                    last_dates[mk] = cursor
                    cursor += timedelta(days=1)
                default_parent = periods.default_parent_key("week", week_start_date, week_end_date)
                default_key = default_parent[1] if default_parent else start_month_key
                decision_row = await periods.get_boundary_decision(
                    state.database,
                    child_kind="week",
                    child_key=str(period["key"]),
                    parent_kind="month",
                    owner_id=target,
                )
                decision = decision_row.decision if decision_row is not None else None
                current_key = (
                    periods.resolve_rollup_parent_key(
                        "week", week_start_date, week_end_date, decision
                    )
                    or default_key
                )
                options: list[dict[str, Any]] = []
                for mk in sorted(counts):
                    first_day = first_dates[mk].strftime("%m-%d")
                    last_day = last_dates[mk].strftime("%m-%d")
                    if mk == default_key:
                        label = f"{mk} 月（默认，{first_day} ~ {last_day} 共 {counts[mk]} 天）"
                    else:
                        label = f"{mk} 月（{first_day} ~ {last_day} 共 {counts[mk]} 天）"
                    options.append(
                        {
                            "key": mk,
                            "decision": "prev" if mk == start_month_key else "next",
                            "label": label,
                            "selected": mk == current_key,
                            "is_default": mk == default_key,
                        }
                    )
                boundary_switch = {
                    "options": options,
                    "default_key": default_key,
                    "current_key": current_key,
                    "decision": decision,
                    "explicit": decision is not None,
                    "save_action": f"/periods/week/{quote(str(period['key']))}/boundary"
                    + _owner_query(owner_id),
                    "reset_action": f"/periods/week/{quote(str(period['key']))}/boundary/reset"
                    + _owner_query(owner_id),
                }
        active_view = "markdown" if view == "markdown" else "card"
        workbench = {
            "period": period,
            "kind_label": period_home.kind_label(kind),
            "review": review,
            "summary": summary,
            "view_state": view_state,
            "status": view_state,
            "review_status_label": review_cadence.review_status_label(
                {"saved": "saved", "draft": "in_progress", "skipped": "skipped"}.get(
                    view_state, "missing"
                )
            ),
            "status_class": period_home.REVIEW_STATUS_CLASSES.get(
                {"saved": "saved", "draft": "in_progress", "skipped": "skipped"}.get(
                    view_state, "missing"
                ),
                "",
            ),
            "period_status_label": period_home.PERIOD_STATUS_LABELS.get(
                str(period.get("status")), str(period.get("status"))
            ),
            "rhythm": rhythm,
            "breadcrumb": breadcrumb,
            "boundary_switch": boundary_switch,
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
            "material_digest": data.get("material_digest"),
            "material_revision": data.get("material_revision"),
            "material_revision_id": data.get("material_revision_id", ""),
            "material_stale": data.get("material_stale", False),
            "material_diff": data.get("material_diff"),
            "outputs_stale": data.get("outputs_stale", False),
            "material_summary": data.get("material_summary", ""),
            "material_links": data.get("material_links", {}),
            "include_raw": include_raw,
            "philosophy": data["philosophy"],
            "draft": data["draft"],
            "draft_markdown": data["draft_markdown"],
            "draft_markdown_html": markdown_html,
            "summary_markdown": data["summary_markdown"],
            "summary_html": summary_html,
            "revisions": revisions,
            "messages": data["messages"],
            "source_map": data["source_map"],
            "supplements": data["supplements"],
            "skipped": data["skipped"],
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

    def _summaries_url(kind: str, key: str, owner_id: str | None, **params: Any) -> str:
        query: dict[str, Any] = {}
        if owner_id:
            query["owner_id"] = owner_id
        query["kind"] = kind
        query["key"] = key
        query.update({name: value for name, value in params.items() if value not in (None, "")})
        return "/periods/summaries?" + urlencode(query)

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

    async def _summary_period_context(
        state: AppState,
        *,
        acting: Any,
        target: str,
        can_write: bool,
        selected_kind: str,
        selected_key: str,
        owner_id: str | None,
        error: str = "",
        notice: str = "",
        summary_edit_open: bool = False,
    ) -> dict[str, Any]:
        period: dict[str, Any] | None = None
        review: dict[str, Any] | None = None
        markdown = ""
        resolved_error = ""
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
                if exc.code == "period_not_found":
                    try:
                        if selected_kind == "week":
                            ws, we = periods.key_bounds("week", selected_key)
                            syn_start, syn_end = ws.isoformat(), we.isoformat()
                        else:
                            periods.container_bounds(selected_kind, selected_key, {})
                            syn_start, syn_end = "", ""
                        period = {
                            "id": "",
                            "owner_id": target,
                            "actor_id": acting.id,
                            "kind": selected_kind,
                            "key": selected_key,
                            "start_date": syn_start,
                            "end_date": syn_end,
                            "parent_kind": None,
                            "parent_key": None,
                            "parent_id": None,
                            "status": "open",
                            "config": {},
                        }
                    except AppError as inner:
                        resolved_error = inner.message
                else:
                    resolved_error = exc.message
            if period is not None and str(period.get("id") or ""):
                review = await reviews.get_review_for_period(
                    state.database, str(period["id"]), actor=acting, owner_id=target
                )
                if review is not None:
                    markdown = review_chat.effective_review_markdown(review)
        revisions: list[dict[str, Any]] = []
        if review is not None:
            revisions = await reviews.list_summary_revisions(
                state.database, str(review["id"]), actor=acting, owner_id=target
            )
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
                link_mode="summaries",
            )
            if period is not None
            else []
        )
        legacy_coverage: dict[str, str] | None = None
        if review is not None and period is not None:
            meta = dict(review.get("ai_meta") or {})
            legacy = meta.get("legacy")
            if isinstance(legacy, dict):
                legacy_start = str(legacy.get("legacy_period_start") or "")
                legacy_end = str(legacy.get("legacy_period_end") or "")
                if (
                    legacy_start
                    and legacy_end
                    and (
                        legacy_start != str(period.get("start_date") or "")
                        or legacy_end != str(period.get("end_date") or "")
                    )
                ):
                    legacy_coverage = {"start": legacy_start, "end": legacy_end}
        summary_edit_action = ""
        if period is not None and review is not None:
            summary_edit_action = (
                f"/periods/{quote(str(period['kind']))}/{quote(str(period['key']))}/summary/edit"
                + _owner_query(owner_id)
            )
        review_page_href = (
            f"/periods/{quote(selected_kind)}/{quote(str(period['key']))}" + _owner_query(owner_id)
            if period is not None
            else "/periods/review" + _owner_query(owner_id)
        )
        return {
            "period": period,
            "review": review,
            "markdown": markdown,
            "markdown_html": markdown_html,
            "revisions": revisions,
            "summary_edit_action": summary_edit_action,
            "summary_edit_open": summary_edit_open,
            "breadcrumb": crumbs,
            "selected_kind": selected_kind,
            "selected_key": selected_key,
            "kind_label": period_home.kind_label(selected_kind),
            "can_write": can_write,
            "owner_id": owner_id,
            "owner_query": _owner_query(owner_id),
            "review_page_href": review_page_href,
            "legacy_summaries_href": "/summaries",
            "legacy_coverage": legacy_coverage,
            "error": error or resolved_error,
            "notice": notice,
        }

    def _span_label(start: str, end: str) -> str:
        if start and end:
            return f"{start} ~ {end}"
        return "暂无上卷子周期"

    @router.get("/periods/summaries")
    async def period_summaries_page(
        request: Request,
        kind: str | None = None,
        key: str | None = None,
        period_ref: str | None = None,
        owner_id: str | None = None,
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        today = local_today(state.config)
        selected_kind = kind if kind in KINDS else "week"
        selected_key = (key or "").strip()
        if period_ref and "|" in period_ref:
            raw_kind, raw_key = period_ref.split("|", 1)
            if raw_kind in KINDS:
                selected_kind = raw_kind
                selected_key = raw_key.strip()
        if not selected_key and selected_kind == "week":
            selected_key = week_label(week_start(today))
        acting, target, can_write = await period_actions.resolve_target(
            state.database, actor=actor, owner_id=owner_id
        )
        all_periods = await periods.list_periods(state.database, actor=acting, owner_id=target)
        review_map = {
            item["period_id"]: item
            for item in await reviews.list_reviews(state.database, actor=acting, owner_id=target)
        }
        process_map = await review_process.list_processes_for_periods(
            state.database,
            [str(item["id"]) for item in all_periods],
            actor=acting,
            owner_id=target,
        )
        if not selected_key and selected_kind != "week":
            candidates = sorted(
                (row for row in all_periods if row["kind"] == selected_kind),
                key=lambda row: (str(row.get("start_date") or ""), str(row.get("key") or "")),
            )
            if candidates:
                selected_key = str(candidates[-1]["key"])

        def _status_for(period_id: str | None) -> tuple[str, str]:
            if period_id and period_id in review_map:
                return "saved", "已有总结"
            process = process_map.get(period_id or "")
            if process is not None and process.get("skipped_at"):
                return "skipped", "已跳过"
            if process is not None:
                return "in_progress", "未确认草稿"
            return "missing", "尚未保存总结"

        option_rows: dict[str, list[dict[str, Any]]] = {item: [] for item in KINDS}
        seen: set[tuple[str, str]] = set()
        for row in all_periods:
            row_kind = str(row["kind"])
            row_key = str(row["key"])
            if row_kind not in option_rows:
                continue
            seen.add((row_kind, row_key))
            status, status_label = _status_for(str(row.get("id") or ""))
            option_rows[row_kind].append(
                {
                    "kind": row_kind,
                    "key": row_key,
                    "start_date": str(row.get("start_date") or ""),
                    "end_date": str(row.get("end_date") or ""),
                    "status": status,
                    "status_label": status_label,
                }
            )

        def _add_synthetic(option_kind: str, option_key: str) -> None:
            if (option_kind, option_key) in seen:
                return
            try:
                if option_kind == "week":
                    opt_start, opt_end = periods.key_bounds("week", option_key)
                    start_text, end_text = opt_start.isoformat(), opt_end.isoformat()
                else:
                    periods.container_bounds(option_kind, option_key, {})
                    start_text, end_text = "", ""
            except AppError:
                return
            seen.add((option_kind, option_key))
            option_rows[option_kind].append(
                {
                    "kind": option_kind,
                    "key": option_key,
                    "start_date": start_text,
                    "end_date": end_text,
                    "status": "missing",
                    "status_label": "尚未保存总结",
                }
            )

        _add_synthetic("week", week_label(week_start(today)))
        if selected_kind in option_rows and selected_key:
            _add_synthetic(selected_kind, selected_key)
        period_groups: list[dict[str, Any]] = []
        for option_kind in KINDS:
            rows = sorted(
                option_rows[option_kind],
                key=lambda item: (str(item["start_date"] or ""), str(item["key"])),
                reverse=True,
            )
            if not rows:
                continue
            options: list[dict[str, Any]] = []
            for item in rows:
                options.append(
                    {
                        **item,
                        "value": f"{item['kind']}|{item['key']}",
                        "label": (
                            f"{item['key']} · "
                            f"{_span_label(str(item['start_date']), str(item['end_date']))} · "
                            f"{item['status_label']}"
                        ),
                        "selected": item["kind"] == selected_kind and item["key"] == selected_key,
                    }
                )
            period_groups.append(
                {
                    "kind": option_kind,
                    "label": period_home.kind_label(option_kind),
                    "options": options,
                }
            )

        query_error = request.query_params.get("error", "")
        notice = request.query_params.get("notice", "")
        if request.query_params.get("summary_edited"):
            notice = "已更新总结 Markdown，旧版本已记入修改历史"
        panel_context = await _summary_period_context(
            state,
            acting=acting,
            target=target,
            can_write=can_write,
            selected_kind=selected_kind,
            selected_key=selected_key,
            owner_id=owner_id,
            error=query_error,
            notice=notice,
            summary_edit_open=bool(query_error),
        )
        context = {
            **panel_context,
            "period_groups": period_groups,
            "kinds": KINDS,
            "kind_labels": period_home.KIND_LABELS,
            "home_href": "/periods" + _owner_query(owner_id),
            "calendar_href": "/periods/calendar" + _owner_query(owner_id),
            "catchup_href": "/periods/catchup" + _owner_query(owner_id),
        }
        return templates.TemplateResponse(
            request,
            "period_summaries.html",
            _context(request, "periods", **context),
        )

    @router.get("/periods/summaries/panel")
    async def period_summaries_panel(
        request: Request,
        kind: str | None = None,
        key: str | None = None,
        owner_id: str | None = None,
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        today = local_today(state.config)
        acting, target, can_write = await period_actions.resolve_target(
            state.database, actor=actor, owner_id=owner_id
        )
        if kind not in KINDS:
            panel_context = await _summary_period_context(
                state,
                acting=acting,
                target=target,
                can_write=can_write,
                selected_kind="week",
                selected_key="",
                owner_id=owner_id,
                error=f"无效周期类型: {kind!r}",
            )
            status_code = 400
        else:
            selected_key = (key or "").strip()
            if not selected_key and kind == "week":
                selected_key = week_label(week_start(today))
            panel_context = await _summary_period_context(
                state,
                acting=acting,
                target=target,
                can_write=can_write,
                selected_kind=kind,
                selected_key=selected_key,
                owner_id=owner_id,
            )
            status_code = 200
        return templates.TemplateResponse(
            request,
            "_period_summary_panel.html",
            _context(request, "periods", **panel_context),
            status_code=status_code,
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
                materials={
                    "categories": [],
                    "groups": [],
                    "cards": [],
                    "unlinked": [],
                    "gaps": [],
                    "children": [],
                    "notes": [],
                    "total": 0,
                    "summary_text": "",
                },
                material_summary="",
                material_links={},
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
            "started": "已开始复盘：AI 已根据当前材料给出未确认草稿",
            "saved": "已保存静态总结：总结页已展示这份 Markdown",
            "summary_edited": "已更新总结 Markdown，旧版本已记入修改历史",
            "sent": "已发送并更新未确认草稿",
            "supplement": "已补充材料并加入当前周期材料列表",
            "draft_added": "已写入未确认草稿",
            "gap_now": "已标记为现在补充：请在对话中补充具体内容",
            "gap_next": "已标记为下周期加强，保存总结时会进入候选",
            "material_linked": "已更新材料关联",
            "summary_regenerated": "已重新汇总材料：仅替换材料汇总消息，普通对话历史与草稿保留",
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
                include_raw=request.query_params.get("raw") == "1",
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
                materials={
                    "categories": [],
                    "groups": [],
                    "cards": [],
                    "unlinked": [],
                    "gaps": [],
                    "children": [],
                    "notes": [],
                    "total": 0,
                    "summary_text": "",
                },
                material_summary="",
                material_links={},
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
        if request.query_params.get("saved"):
            context["notice"] = "已保存静态总结：总结页已展示这份 Markdown"
        elif request.query_params.get("summary_edited"):
            context["notice"] = "已更新总结 Markdown，旧版本已记入修改历史"
        elif request.query_params.get("skipped"):
            context["notice"] = "已跳过本周期复盘（无惩罚，下周期继续）"
        elif request.query_params.get("prepared"):
            context["notice"] = "已打开复盘过程，可继续讨论并保存总结"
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
        gap_index_text = _form_text(form, "gap_index").strip()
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
            if gap_index_text.isdigit():
                with contextlib.suppress(AppError):
                    await review_chat.resolve_gap(
                        state.database,
                        str(period["id"]),
                        index=int(gap_index_text),
                        action="now",
                        actor=actor,
                        owner_id=target,
                    )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="sent", view="card")

    @router.post("/periods/{kind}/{key}/review/summary/regenerate")
    async def period_review_regenerate_summary(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            result = await review_chat.regenerate_material_summary(
                state.database,
                str(period["id"]),
                gateway=_gateway(state),
                config=state.config,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        if result.get("fallback"):
            reason = str(result.get("error") or result.get("status") or "AI 不可用")
            return _redirect_to_review(
                kind,
                key,
                owner_id,
                ai_error=f"AI 不可用（{reason}）：已用最简规则汇总替换，可稍后重试",
            )
        return _redirect_to_review(kind, key, owner_id, done="summary_regenerated")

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

    @router.post("/periods/{kind}/{key}/review/material-links")
    async def period_review_material_link(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.set_material_link(
                state.database,
                str(period["id"]),
                material_source_id=_form_text(form, "material_source_id"),
                card_source_id=_form_text(form, "card_source_id"),
                config=state.config,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="material_linked", view="card")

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

    @router.post("/periods/{kind}/{key}/review/start")
    async def period_review_start(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            await review_chat.start_or_resume(
                state.database,
                str(period["id"]),
                gateway=_gateway(state),
                config=state.config,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, done="started")

    @router.post("/periods/{kind}/{key}/review/save")
    async def period_review_save_summary(request: Request, kind: str, key: str) -> Response:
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
            await review_chat.save_process_as_summary(
                state.database,
                str(period["id"]),
                selected_keys=raw_keys,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, saved=1)

    @router.post("/periods/{kind}/{key}/review/confirm")
    async def period_review_confirm_new(request: Request, kind: str, key: str) -> Response:
        return await period_review_save_summary(request, kind, key)

    @router.post("/periods/{kind}/{key}/summary/edit")
    async def period_summary_edit(request: Request, kind: str, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        markdown = _form_text(form, "markdown")
        note = _form_text(form, "note")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _cw = await period_home.resolve_period_view(
                state.database, actor=actor, kind=kind, key=key, owner_id=owner_id
            )
            summary = await reviews.get_review_for_period(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            if summary is None:
                raise ValidationError("该周期还没有静态总结", code="summary_missing")
            await reviews.edit_summary_markdown(
                state.database,
                str(summary["id"]),
                markdown,
                note=note,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return RedirectResponse(
                _summaries_url(kind, key, owner_id, error=exc.message), status_code=303
            )
        return RedirectResponse(
            _summaries_url(kind, key, owner_id, summary_edited=1), status_code=303
        )

    @router.post("/periods/week/{key}/boundary")
    async def period_week_boundary(request: Request, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        form = await request.form()
        month = _form_text(form, "month").strip()
        decision = _form_text(form, "decision").strip()
        note = _form_text(form, "note").strip()
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind="week", key=key, owner_id=owner_id
            )
            week_start_date, week_end_date = periods.key_bounds("week", str(period["key"]))
            start_month_key = periods.month_key(week_start_date)
            end_month_key = periods.month_key(week_end_date)
            if month:
                if month == start_month_key:
                    decision = "prev"
                elif month == end_month_key:
                    decision = "next"
                else:
                    raise ValidationError(
                        "归属月份必须是本周覆盖的两个月份之一", code="invalid_boundary_decision"
                    )
            if decision not in periods.DECISIONS:
                raise ValidationError(
                    "归属决定必须为 prev 或 next", code="invalid_boundary_decision"
                )
            saved = await periods.set_boundary_decision(
                state.database,
                child_kind="week",
                child_key=str(period["key"]),
                decision=decision,
                note=note,
                actor=actor,
                owner_id=target,
            )
        except AppError as exc:
            return _redirect_to_review("week", key, owner_id, error=exc.message)
        return _redirect_to_review(
            "week", key, owner_id, notice=f"已更新跨月周归属：{saved['parent_key']} 月"
        )

    @router.post("/periods/week/{key}/boundary/reset")
    async def period_week_boundary_reset(request: Request, key: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        owner_id = request.query_params.get("owner_id")
        try:
            await period_actions.assert_write_space(state.database, actor=actor, owner_id=owner_id)
            period, target, _can_write = await period_home.resolve_period_view(
                state.database, actor=actor, kind="week", key=key, owner_id=owner_id
            )
            await periods.delete_boundary_decision(
                state.database,
                child_kind="week",
                child_key=str(period["key"]),
                parent_kind="month",
                actor=actor,
                owner_id=target,
            )
            week_start_date, week_end_date = periods.key_bounds("week", str(period["key"]))
            default_parent = periods.default_parent_key("week", week_start_date, week_end_date)
            default_key = default_parent[1] if default_parent else ""
        except AppError as exc:
            return _redirect_to_review("week", key, owner_id, error=exc.message)
        return _redirect_to_review(
            "week", key, owner_id, notice=f"已恢复默认归属：{default_key} 月"
        )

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
                await review_chat.start_or_resume(
                    state.database,
                    str(period["id"]),
                    gateway=_gateway(state),
                    config=state.config,
                    actor=actor,
                    owner_id=target,
                )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, prepared=1)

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
            await review_chat.skip_period_review(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
        except AppError as exc:
            return _redirect_to_review(kind, key, owner_id, error=exc.message)
        return _redirect_to_review(kind, key, owner_id, skipped=1)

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
            notice = "AI 未确认草稿已生成（只写入复盘过程，不写静态总结）"
        elif status == "disabled":
            notice = "AI 已关闭：已生成规则降级草稿"
        elif status == "unchanged":
            notice = "周期已有静态总结或已跳过，未修改"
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
            chosen = [str(value) for value in form.getlist("fields") if str(value)]
            await review_chat.decide_process_ai_draft(
                state.database,
                str(period["id"]),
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
            review = await reviews.get_review_for_period(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            if review is None:
                raise ValidationError("该周期还没有静态总结", code="summary_missing")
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
        elif result.get("reason") == "summary_exists":
            notice = f"父周期 {parent_kind} {parent_key} 已有静态总结，未覆盖（可能过期）"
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
            review = await reviews.get_review_for_period(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            if review is None:
                raise ValidationError("该周期还没有静态总结", code="summary_missing")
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
            review = await reviews.get_review_for_period(
                state.database, str(period["id"]), actor=actor, owner_id=target
            )
            if review is None:
                raise ValidationError("该周期还没有静态总结", code="summary_missing")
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
