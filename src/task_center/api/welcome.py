"""First-run onboarding page (``/welcome``) for admin users.

Issue #12/#17: every bundled plugin ships with ``enabled = false``.  New
admins can open ``/welcome`` (linked from the home onboarding card, the
settings plugins tab and ``self-loop init``, alias ``task-center init``) to tick
the features they want and hot-enable them in one step.  Only checked plugins are touched:
existing explicit ``true``/``false`` entries in ``plugins-state.json`` are
preserved and unchecked plugins are never force-disabled.  Enabling is done
through :meth:`PluginRuntime.enable_plugin` in dependency order with
per-plugin failure isolation.
"""

from __future__ import annotations

from typing import Any, cast
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.config import canonical_plugin_id, mark_onboarding_done
from task_center.errors import ForbiddenError, NotFoundError
from task_center.plugin_runtime import (
    PluginActionError,
    PluginNotFoundError,
    PluginRuntime,
)
from task_center.plugins import STATUS_ERROR

WELCOME_HREF = "/welcome"

# Curated Chinese copy for the bundled plugins (order = display order).
WELCOME_CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "review",
        "group": "核心功能",
        "title": "周期复盘",
        "description": "周计划 / 周总结、周期首页、时间线、补课与上卷（/periods）。",
    },
    {
        "id": "automation",
        "group": "核心功能",
        "title": "自动化",
        "description": "导入脚本、创建任务、定时运行并查看运行记录（/scripts /tasks /runs）。",
    },
    {
        "id": "capture",
        "group": "核心功能",
        "title": "捕获收件箱",
        "description": "快速捕获链接/文本/文件，整理收件箱并关联周期（/capture）。",
    },
    {
        "id": "assistant",
        "group": "核心功能",
        "title": "AI 助手",
        "description": "AI 助手对话页（/assistant）与 AI 状态、审计、反馈页；模型在设置中配置。",
    },
    {
        "id": "garmin",
        "group": "个人 / 集成",
        "title": "Garmin 健康",
        "description": "Garmin 健康/跑步 CLI 与周总结健康区块（与「Garmin 健康复盘区块」互斥）。",
    },
    {
        "id": "health-review",
        "group": "个人 / 集成",
        "title": "Garmin 健康复盘区块",
        "description": "独立的周总结健康区块；启用 garmin 时自动让位。",
    },
    {
        "id": "radar",
        "group": "个人 / 集成",
        "title": "雷达",
        "description": "雷达结果页与 CLI（/results）。",
    },
    {
        "id": "visuals",
        "group": "个人 / 集成",
        "title": "可视化",
        "description": "通用 JSON → 图片渲染（默认内置零依赖 svg 引擎，可选 imagekit）。",
    },
    {
        "id": "weekly-visuals",
        "group": "个人 / 集成",
        "title": "周可视化",
        "description": "周数据可视化页面（/visuals/weekly，需同时启用「可视化」）。",
    },
    {
        "id": "link-proxy",
        "group": "个人 / 集成",
        "title": "链接代理",
        "description": "报告外链的代理跳转与点击统计（/links）。",
    },
    {
        "id": "reader",
        "group": "个人 / 集成",
        "title": "阅读插件",
        "description": "文件中心 PDF/Markdown/HTML 阅读页、笔记与问答（不新增主导航）。",
    },
)

_GROUP_ORDER = ("核心功能", "个人 / 集成", "示例 / 模板", "其他")
_CATALOG_BY_ID = {entry["id"]: entry for entry in WELCOME_CATALOG}


def _require_admin(request: Request) -> Any:
    actor = get_current_user(request)
    if not actor.is_admin:
        raise ForbiddenError("仅管理员可访问首次运行引导", code="admin_required")
    return actor


def _runtime(request: Request) -> PluginRuntime:
    runtime = getattr(request.app.state, "plugin_runtime", None)
    if runtime is None:
        raise NotFoundError("插件运行时不可用", code="not_found")
    return cast(PluginRuntime, runtime)


def _option(record: Any) -> dict[str, Any]:
    plugin_id = str(record.id)
    manifest = record.manifest
    catalog = _CATALOG_BY_ID.get(plugin_id)
    group = catalog["group"] if catalog else "其他"
    if catalog is None and plugin_id in {"example", "template"}:
        group = "示例 / 模板"
    title = catalog["title"] if catalog else (manifest.name if manifest else plugin_id)
    description = catalog["description"] if catalog else (manifest.description if manifest else "")
    return {
        "id": plugin_id,
        "group": group,
        "title": title,
        "description": description,
        "enabled": bool(record.enabled or record.loaded or record.status == "enabled"),
        "loaded": bool(record.loaded),
        "error": record.error or "",
        "conflict_reason": record.conflict_reason or "",
        "requires": list(manifest.requires) if manifest is not None else [],
        "conflicts_with": list(manifest.conflicts_with) if manifest is not None else [],
    }


def _options(runtime: PluginRuntime) -> list[dict[str, Any]]:
    options = [_option(record) for record in runtime.list() if record.manifest is not None]
    group_rank = {name: index for index, name in enumerate(_GROUP_ORDER)}
    catalog_rank = {entry["id"]: index for index, entry in enumerate(WELCOME_CATALOG)}
    options.sort(
        key=lambda item: (
            group_rank.get(str(item["group"]), len(_GROUP_ORDER)),
            catalog_rank.get(str(item["id"]), len(WELCOME_CATALOG)),
            str(item["id"]),
        )
    )
    return options


def _loaded_steps(runtime: PluginRuntime) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in runtime.ui_slot_entries("nav"):
        href = str(entry.get("href") or "")
        if not href or href in seen:
            continue
        seen.add(href)
        steps.append({"href": href, "title": str(entry.get("title") or href)})
    return steps


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get(WELCOME_HREF)
    async def welcome_page(request: Request, done: str | None = None) -> Response:
        _require_admin(request)
        runtime = _runtime(request)
        rows = _options(runtime)
        groups: list[dict[str, Any]] = []
        for group in _GROUP_ORDER:
            items = [row for row in rows if row["group"] == group]
            if items:
                groups.append({"name": group, "items": items})
        loaded_ids = [str(plugin_id) for plugin_id in runtime.loaded_ids()]
        loaded_titles = {row["id"]: row["title"] for row in rows if row["id"] in set(loaded_ids)}
        context = build_context(
            request,
            "welcome",
            groups=groups,
            options=rows,
            done_plugins=[
                {"id": plugin_id, "title": loaded_titles.get(plugin_id, plugin_id)}
                for plugin_id in loaded_ids
            ],
            next_steps=_loaded_steps(runtime),
            done=done == "1",
            error=request.query_params.get("error", ""),
            notice=request.query_params.get("notice", ""),
            any_loaded=bool(loaded_ids),
        )
        return templates.TemplateResponse(request, "welcome.html", context)

    @router.post(WELCOME_HREF)
    async def welcome_submit(request: Request) -> Response:
        _require_admin(request)
        runtime = _runtime(request)
        form = await request.form()
        values = form.getlist("plugins") if hasattr(form, "getlist") else []
        selected = {canonical_plugin_id(str(value)) for value in values if str(value).strip()}
        # Runtime order is dependency-first, so dependencies ticked together are
        # enabled before their consumers; failures are isolated per plugin.
        known = [record for record in runtime.list() if record.manifest is not None]
        chosen = [str(record.id) for record in known if str(record.id) in selected]
        errors: list[str] = []
        for plugin_id in chosen:
            try:
                record = runtime.enable_plugin(plugin_id)
            except (PluginNotFoundError, PluginActionError) as exc:
                errors.append(f"{plugin_id}: {exc}")
                continue
            if record.status == STATUS_ERROR:
                errors.append(f"{plugin_id}: {record.error or '加载失败'}")
            elif record.conflict_reason:
                errors.append(f"{plugin_id}: 已记录启用但让位（{record.conflict_reason}）")
        mark_onboarding_done(request.app.state.tc.config.data_dir)
        location = f"{WELCOME_HREF}?done=1"
        if errors:
            location = f"{location}&error={quote('；'.join(errors))}"
        return RedirectResponse(location, status_code=303)

    @router.post(f"{WELCOME_HREF}/skip")
    async def welcome_skip(request: Request) -> Response:
        """Skip onboarding without touching plugin state; banner stays hidden."""

        _require_admin(request)
        mark_onboarding_done(request.app.state.tc.config.data_dir)
        return RedirectResponse("/", status_code=303)

    return router
