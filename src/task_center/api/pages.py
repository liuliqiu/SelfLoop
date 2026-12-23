"""Generic server-rendered page helpers shared by kernel and plugins.

This module knows nothing about the automation domain: it only provides the
Jinja2 template environment, template filters, the request page context and
form utilities.  Plugins (such as the bundled ``automation`` plugin) import
these helpers to render pages with the same layout/navigation as the kernel.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from task_center import __version__
from task_center.config import Config
from task_center.markdown import render_markdown
from task_center.services import planner
from task_center.timeutil import human_bytes, human_duration, local_time, utcnow

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

STATUS_LABELS = {
    "queued": "排队中",
    "running": "运行中",
    "success": "成功",
    "failed": "失败",
    "timed_out": "超时",
    "cancelled": "已取消",
    "interrupted": "中断",
}
STATUS_CLASSES = {
    "queued": "status-queued",
    "running": "status-running",
    "success": "status-success",
    "failed": "status-failed",
    "timed_out": "status-warn",
    "cancelled": "status-muted",
    "interrupted": "status-warn",
}
REQUESTED_LABELS = {
    "web": "手动",
    "schedule": "定时",
    "cli": "CLI",
    "api": "API",
}


def default_text(param: dict[str, Any]) -> str:
    default = param.get("default")
    if param.get("multiple"):
        return json.dumps(default or [], ensure_ascii=False)
    if default is None:
        return ""
    return str(default)


def register_filters(templates: Jinja2Templates, config: Config) -> None:
    templates.env.filters["local"] = lambda value: local_time(value, config.timezone)
    templates.env.filters["duration"] = lambda ms: human_duration((ms or 0) / 1000)
    templates.env.filters["bytes"] = human_bytes
    templates.env.filters["status_label"] = lambda value: STATUS_LABELS.get(str(value), str(value))
    templates.env.filters["status_class"] = lambda value: STATUS_CLASSES.get(str(value), "")
    templates.env.filters["trigger_label"] = lambda value: REQUESTED_LABELS.get(
        str(value), str(value)
    )
    templates.env.filters["pretty"] = lambda value: json.dumps(value, ensure_ascii=False, indent=2)
    templates.env.filters["markdown"] = render_markdown
    templates.env.filters["default_text"] = default_text
    templates.env.filters["choices_text"] = lambda value: ", ".join(
        str(item) for item in (value or [])
    )
    templates.env.globals["app_version"] = __version__


def create_templates(config: Config) -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    register_filters(templates, config)
    return templates


def form_text(form: FormData, key: str, default: str = "") -> str:
    value = form.get(key, default)
    return str(value) if value is not None else default


def plugin_nav_entries(state: Any) -> list[dict[str, Any]]:
    runtime = getattr(state, "plugin_runtime", None)
    if runtime is None:
        return []
    try:
        entries: list[dict[str, Any]] = runtime.ui_slot_entries("nav")
    except Exception:  # pragma: no cover - defensive
        return []
    return entries


def plugin_settings_entries(state: Any) -> list[dict[str, Any]]:
    runtime = getattr(state, "plugin_runtime", None)
    if runtime is None:
        return []
    try:
        entries: list[dict[str, Any]] = runtime.ui_slot_entries("settings_section")
    except Exception:  # pragma: no cover - defensive
        return []
    return entries


def loaded_plugin_ids(state: Any) -> set[str]:
    """Return ids of plugins loaded in the running app (empty when none)."""

    runtime = getattr(state, "plugin_runtime", None)
    if runtime is None:
        return set()
    try:
        return set(runtime.loaded_ids())
    except Exception:  # pragma: no cover - defensive
        return set()


def onboarding_needed(state: Any, actor: Any) -> bool:
    """True for an admin with no enabled plugin who has not skipped onboarding."""

    if actor is None or not getattr(actor, "is_admin", False):
        return False
    runtime = getattr(state, "plugin_runtime", None)
    if runtime is None:
        return False
    try:
        if runtime.loaded_ids():
            return False
        records = runtime.list()
    except Exception:  # pragma: no cover - defensive
        return False
    if not records:
        return False
    if any(
        getattr(record, "enabled", False) or getattr(record, "loaded", False) for record in records
    ):
        return False
    from task_center.config import onboarding_done

    return not onboarding_done(state.config.data_dir)


def ai_state_summary(state: Any) -> dict[str, Any]:
    """Lightweight AI readiness summary (no DB access) for page hints."""

    try:
        from task_center.ai_gateway import AIGateway

        status = AIGateway(state.config.ai).status()
        return {"enabled": bool(status.get("enabled")), "state": str(status.get("state", ""))}
    except Exception:  # pragma: no cover - defensive
        return {"enabled": False, "state": ""}


def build_context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    from task_center.navigation import effective_nav

    state = request.app.state.tc
    actor = getattr(request.state, "current_user", None)
    nav = effective_nav(state, actor, page)
    context: dict[str, Any] = {
        "request": request,
        "page": page,
        "app_version": __version__,
        "config": state.config,
        "status_labels": STATUS_LABELS,
        "status_classes": STATUS_CLASSES,
        "now": utcnow(),
        "today": planner.local_today(state.config).isoformat(),
        "current_user": actor,
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "sidebar_nav": nav["sidebar_nav"],
        "nav_preferences": nav["nav_preferences"],
        "plugin_nav_entries": nav["plugin_nav_entries"],
        "plugin_settings_entries": plugin_settings_entries(state),
        "loaded_plugins": loaded_plugin_ids(state),
        "ai_state": ai_state_summary(state),
        "show_onboarding": onboarding_needed(state, actor),
        "week_home": getattr(request.state, "week_home", None),
    }
    context.update(extra)
    return context
