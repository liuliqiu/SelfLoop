"""Review plugin settings section pages (``/settings/periods*``).

Contributed through the plugin runtime as a ``settings_section`` UI slot tab.
The kernel ``GET /settings`` page is admin-only; these routes enforce the same
admin-only rule (non-admin -> 403).  Multi-year blocks and boundary decisions
are managed in the logged-in admin's own space (no ``owner_id`` override).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import form_text as _form_text
from task_center.errors import AppError, ForbiddenError, ValidationError
from task_center.services import (
    period_actions,
    period_home,
    periods,
    review_cadence,
    review_philosophy,
)
from task_center.services.planner import local_today
from task_center.weekutil import week_label, week_start

SETTINGS_HREF = "/settings/periods"


def _redirect(**params: Any) -> RedirectResponse:
    clean = {key: str(value) for key, value in params.items() if value not in (None, "")}
    suffix = "?" + urlencode(clean) if clean else ""
    return RedirectResponse(SETTINGS_HREF + suffix, status_code=303)


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    async def _require_admin(request: Request) -> Any:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return actor

    def _context(request: Request, **extra: Any) -> dict[str, Any]:
        from task_center.api.pages import build_context

        return build_context(request, "settings", active_settings_href=SETTINGS_HREF, **extra)

    async def _render(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        status_code: int = 200,
        boundary_kind: str = "week",
        boundary_key: str = "",
        boundary_decision: str = "prev",
        boundary_note: str = "",
    ) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        blocks = await periods.list_periods(state.database, actor=actor, kind="multi_year")
        blocks_sorted = sorted(blocks, key=lambda row: str(row["start_date"]), reverse=True)
        block_rows: list[dict[str, Any]] = []
        for row in blocks_sorted:
            block_rows.append(
                {
                    **row,
                    "status_label": period_home.PERIOD_STATUS_LABELS.get(
                        str(row.get("status")), str(row.get("status"))
                    ),
                }
            )
        decisions = await periods.list_boundary_decisions(state.database, actor=actor)
        today = local_today(state.config)
        current_week = week_label(week_start(today))
        rhythm_example = review_cadence.week_rhythm(current_week, today)
        philosophy_items = review_philosophy.read_philosophy(state.config)
        context = {
            "philosophy_items": philosophy_items,
            "default_philosophy": list(review_philosophy.DEFAULT_PHILOSOPHY),
            "multi_year_rows": block_rows,
            "multi_year_lengths": periods.MULTI_YEAR_LENGTHS,
            "default_start_year": today.year,
            "decisions": decisions,
            "boundary_kind": boundary_kind
            if boundary_kind in ("week", "month", "quarter")
            else "week",
            "boundary_key": boundary_key,
            "boundary_decision": boundary_decision
            if boundary_decision in ("prev", "next")
            else "prev",
            "boundary_note": boundary_note,
            "rhythm_constants": {
                "grace_days": review_cadence.GRACE_DAYS,
                "stages": [
                    {"key": key, "label": review_cadence.RHYTHM_LABELS[key]}
                    for key in review_cadence.RHYTHM_STAGES
                ],
            },
            "cycle_option": [f"{n} 年" for n in periods.MULTI_YEAR_LENGTHS],
            "current_week": current_week,
            "today": today.isoformat(),
            "rhythm_example": rhythm_example,
            "error": error or request.query_params.get("error", ""),
            "notice": notice or request.query_params.get("notice", ""),
        }
        return templates.TemplateResponse(
            request, "settings_periods.html", _context(request, **context), status_code=status_code
        )

    @router.get("/settings/periods")
    async def settings_periods_page(request: Request) -> Response:
        return await _render(request)

    @router.post("/settings/periods/multi-year")
    async def settings_multi_year_create(request: Request) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        form = await request.form()
        try:
            await period_actions.assert_write_space(state.database, actor=actor)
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
                length=length,
                start_year=start_year,
                anchor_date=anchor,
            )
        except AppError as exc:
            return _redirect(error=exc.message)
        return _redirect(notice=f"已创建多年块 {period['key']}")

    @router.post("/settings/periods/multi-year/{period_id}/delete")
    async def settings_multi_year_delete(request: Request, period_id: str) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        try:
            await period_actions.assert_write_space(state.database, actor=actor)
            deleted = await periods.delete_multi_year_period(state.database, period_id, actor=actor)
        except AppError as exc:
            return _redirect(error=exc.message)
        return _redirect(notice=f"已删除多年块 {deleted['key']}")

    @router.post("/settings/periods/boundary")
    async def settings_boundary_save(request: Request) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        form = await request.form()
        child_kind = _form_text(form, "child_kind").strip() or "week"
        child_key = _form_text(form, "child_key").strip()
        decision = _form_text(form, "decision").strip() or "prev"
        note = _form_text(form, "note").strip()
        try:
            await period_actions.assert_write_space(state.database, actor=actor)
            saved = await periods.set_boundary_decision(
                state.database,
                child_kind=child_kind,
                child_key=child_key,
                decision=decision,
                note=note,
                actor=actor,
            )
        except AppError as exc:
            return _redirect(
                error=exc.message,
                boundary_kind=child_kind,
                boundary_key=child_key,
                boundary_decision=decision,
                boundary_note=note,
            )
        return _redirect(
            notice=(
                f"已保存边界决定：{saved['child_kind']} {saved['child_key']} → "
                f"{saved['decision']}（父 {saved['parent_key']}）"
            ),
            boundary_kind=saved["child_kind"],
            boundary_key=saved["child_key"],
            boundary_decision=saved["decision"],
        )

    @router.post("/settings/periods/boundary/reset")
    async def settings_boundary_reset(request: Request) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        form = await request.form()
        child_kind = _form_text(form, "child_kind").strip() or "week"
        child_key = _form_text(form, "child_key").strip()
        try:
            await period_actions.assert_write_space(state.database, actor=actor)
            await periods.delete_boundary_decision(
                state.database,
                child_kind=child_kind,
                child_key=child_key,
                actor=actor,
            )
        except AppError as exc:
            return _redirect(error=exc.message, boundary_kind=child_kind, boundary_key=child_key)
        return _redirect(
            notice=f"已重置默认：{child_kind} {child_key}",
            boundary_kind=child_kind,
            boundary_key=child_key,
        )

    @router.post("/settings/periods/philosophy")
    async def settings_philosophy_save(request: Request) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        await period_actions.assert_write_space(state.database, actor=actor)
        form = await request.form()
        raw_titles = [str(value) for value in form.getlist("titles")]
        titles = [text.strip() for text in raw_titles if text.strip()]
        if not titles:
            # Support an explicit empty submission error rather than silently resetting.
            return _redirect(error="至少需要一项复盘理念")
        try:
            review_philosophy.save_philosophy(state.config, [{"title": title} for title in titles])
        except AppError as exc:
            return _redirect(error=exc.message)
        return _redirect(notice="已保存复盘理念（下一次新开始复盘生效，当前进行中的复盘不中断）")

    @router.post("/settings/periods/philosophy/reset")
    async def settings_philosophy_reset(request: Request) -> Response:
        state = request.app.state.tc
        actor = await _require_admin(request)
        await period_actions.assert_write_space(state.database, actor=actor)
        review_philosophy.reset_philosophy(state.config)
        return _redirect(notice="已恢复默认六方面复盘理念")

    return router


__all__ = ["create_router"]
