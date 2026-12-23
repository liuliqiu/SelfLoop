"""Weekly-visuals consumer plugin pages: ``/visuals/weekly`` and ``/visuals/refresh``.

Migrated out of the old ``visuals`` plugin (issue #9): the generic
JSON -> image renderer lives in ``plugins/visuals/`` and serves
``/visuals``, ``POST /visuals/render`` and ``/visuals/image/{path}``.  This
consumer plugin keeps the weekly-metrics UI on ``/visuals/weekly`` and the
legacy ``POST /visuals/refresh`` compatibility route (303 back to
``/visuals/weekly``).  Rendering logic stays in
``task_center.services.{visuals_scenes,weekly_visuals}``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context, form_text
from task_center.api.state import AppState
from task_center.services import weekly_visuals
from task_center.services.visuals_scenes import MAX_WEEKS, MIN_WEEKS, VisualPlan, VisualSpec


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _visual_view(
    spec: VisualSpec,
    result: weekly_visuals.RenderResult,
) -> dict[str, Any]:
    return {
        "key": spec.key,
        "title": spec.title,
        "image_url": f"/visuals/image/{spec.image_relpath}" if result.ok else "",
        "cached": result.cached,
        "error": result.error,
    }


async def _visuals_plan(
    state: AppState,
    *,
    weeks_raw: str | None,
    end_raw: str | None,
    actor: Any,
) -> tuple[int, list[str], VisualPlan]:
    weeks_value, weeks_warning = weekly_visuals.normalize_weeks(weeks_raw)
    end, end_warning = weekly_visuals.resolve_end_week(end_raw, state.config)
    points = await weekly_visuals.collect_week_series(
        state.database,
        state.config,
        end=end,
        weeks=weeks_value,
        actor=actor,
    )
    plan = weekly_visuals.build_plan(points)
    warnings = [warning for warning in (weeks_warning, end_warning) if warning]
    return weeks_value, warnings, plan


async def _visuals_page_data(
    state: AppState,
    *,
    weeks_raw: str | None,
    end_raw: str | None,
    force_window: bool,
    actor: Any,
) -> dict[str, Any]:
    weeks_value, warnings, plan = await _visuals_plan(
        state,
        weeks_raw=weeks_raw,
        end_raw=end_raw,
        actor=actor,
    )
    result_by_key = {
        result.spec.key: result
        for result in await weekly_visuals.render_specs(
            state.config, plan.window_specs, force=force_window
        )
    }
    window_views = [
        _visual_view(spec, result_by_key.get(spec.key, weekly_visuals.RenderResult(spec=spec)))
        for spec in plan.window_specs
    ]
    errors = [f"{view['title']}：{view['error']}" for view in window_views if view["error"]]
    weeks = list(plan.weeks)
    week_rows = [weekly_visuals.week_display(week) for week in weeks]
    has_data = any(
        week.weight_kg is not None
        or week.run_km is not None
        or week.run_count is not None
        or week.strength_count is not None
        or week.commute_km is not None
        or week.work_days is not None
        for week in weeks
    )
    return {
        "weeks_value": weeks_value,
        "weeks_options": list(range(MIN_WEEKS, MAX_WEEKS + 1)),
        "end_week": plan.window,
        "window_start": weeks[0].start.isoformat(),
        "window_end": weeks[-1].end.isoformat(),
        "week_rows": week_rows,
        "has_data": has_data,
        "window_views": window_views,
        "window_visuals": {view["key"]: view for view in window_views},
        "warnings": warnings,
        "errors": errors,
    }


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/visuals/weekly")
    async def visuals_weekly_page(
        request: Request,
        weeks: str | None = None,
        end: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        data = await _visuals_page_data(
            state,
            weeks_raw=weeks,
            end_raw=end,
            force_window=False,
            actor=get_current_user(request),
        )
        return templates.TemplateResponse(
            request,
            "visuals.html",
            _context(request, "visuals_weekly", **data),
        )

    @router.post("/visuals/refresh")
    async def visuals_refresh(request: Request) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        data = await _visuals_page_data(
            state,
            weeks_raw=form_text(form, "weeks"),
            end_raw=form_text(form, "end"),
            force_window=True,
            actor=get_current_user(request),
        )
        target = f"/visuals/weekly?weeks={data['weeks_value']}&end={quote(str(data['end_week']))}"
        return RedirectResponse(target, status_code=303)

    return router
