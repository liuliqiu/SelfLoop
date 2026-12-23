"""Settings center "导航" tab: sidebar navigation visibility and ordering (#15).

Admin only.  Preferences are stored globally under the ``nav`` key of
``<data_dir>/plugins-state.json`` (``plugins`` enable/disable state and
``configs`` are preserved).  Hiding an entry only removes it from the sidebar
(and command palette); the page, plugin routes, API, CLI and settings tab keep
working.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.errors import ForbiddenError
from task_center.navigation import nav_management_items, nav_preferences
from task_center.plugins import set_nav_preferences

SETTINGS_NAV_HREF = "/settings/nav"


def _redirect(**params: Any) -> RedirectResponse:
    clean = {key: str(value) for key, value in params.items() if value not in (None, "")}
    suffix = "?" + urlencode(clean) if clean else ""
    return RedirectResponse(SETTINGS_NAV_HREF + suffix, status_code=303)


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    def _require_admin(request: Request) -> Any:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return actor

    def _render(request: Request, *, notice: str = "", error: str = "") -> Response:
        state = request.app.state.tc
        items = nav_management_items(state)
        rows = []
        for index, item in enumerate(items):
            order_value = index + 1 if not item["fixed"] else 0
            rows.append({**item, "order_value": order_value})
        context = {
            "nav_rows": rows,
            "nav_hidden_count": sum(1 for row in rows if row["hidden"]),
            "nav_preferences": nav_preferences(state),
            "notice": notice or request.query_params.get("notice", ""),
            "error": error or request.query_params.get("error", ""),
        }
        return templates.TemplateResponse(
            request,
            "settings_nav.html",
            build_context(
                request,
                "settings",
                active_settings_href=SETTINGS_NAV_HREF,
                **context,
            ),
        )

    @router.get("/settings/nav")
    async def settings_nav_page(request: Request) -> Response:
        _require_admin(request)
        return _render(request)

    @router.post("/settings/nav")
    async def settings_nav_submit(request: Request) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        form = await request.form()
        known_keys = {row["key"] for row in nav_management_items(state) if not row["fixed"]}
        hidden: list[str] = []
        order_pairs: list[tuple[float, int, str]] = []
        for index, key in enumerate(sorted(known_keys)):
            visible_flag = str(form.get(f"visible:{key}", "")).strip().lower()
            if visible_flag in {"", "0", "off", "false"}:
                hidden.append(key)
            elif visible_flag not in {"1", "on", "true"}:
                return _redirect(error=f"无效的显示状态: {key}")
            raw_order = str(form.get(f"order:{key}", "")).strip()
            if raw_order:
                try:
                    order_value = float(raw_order)
                except ValueError:
                    return _redirect(error=f"排序值必须是数字: {key}")
                order_pairs.append((order_value, index, key))
        order_pairs.sort(key=lambda pair: (pair[0], pair[1]))
        order = [key for _value, _index, key in order_pairs]
        set_nav_preferences(state.config, hidden=hidden, order=order)
        message = "已保存导航偏好（侧边栏即时生效）"
        if hidden:
            message += f"；已隐藏 {len(hidden)} 项"
        return _redirect(notice=message)

    @router.post("/settings/nav/reset")
    async def settings_nav_reset(request: Request) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        set_nav_preferences(state.config, hidden=[], order=[])
        return _redirect(notice="已恢复默认导航显示与顺序")

    return router
