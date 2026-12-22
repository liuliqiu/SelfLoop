"""Built-in automation plugin (scripts / tasks / runs / schedules).

Contributes through the P2A plugin runtime:

* JSON API router: ``/api/v1/scripts/*``, ``/api/v1/tasks/*``, ``/api/v1/runs/*``;
* server-rendered pages: ``/scripts*``, ``/tasks*``, ``/runs*`` and the dashboard;
* the ``automation.argv`` JobHandler used by Task cron schedules;
* navigation UI slot entries (脚本 / 任务 / 运行记录).

Services remain in ``task_center.services.{scripts,tasks,runs,schedules}`` and
are imported by the plugin; the kernel app/routes never register these paths
unless this plugin is enabled.  Trusted in-process code (no sandbox).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

from task_center.api.pages import create_templates
from task_center.services.automation_jobs import AutomationArgvJobHandler


def _load_sibling(module_file: str, name: str) -> Any:
    path = Path(__file__).resolve().parent / module_file
    module_name = f"task_center_plugin_automation_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 automation 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering automation contributions."""

    def __init__(self) -> None:
        self.router: Any = None
        self.pages: Any = None

    def register(self, ctx: Any) -> None:
        api_module = _load_sibling("api.py", "api")
        pages_module = _load_sibling("pages.py", "pages")

        ctx.register_job_handler("automation.argv", AutomationArgvJobHandler())

        self.router = api_module.create_router()
        ctx.register_api_router(self.router)

        templates = create_templates(ctx.app_config)
        self.pages = pages_module.create_router(templates)
        ctx.register_api_router(self.pages)

        ctx.register_ui_slot("nav", {"title": "脚本", "href": "/scripts"})
        ctx.register_ui_slot("nav", {"title": "任务", "href": "/tasks"})
        ctx.register_ui_slot("nav", {"title": "运行记录", "href": "/runs"})

    def unload(self) -> None:
        self.router = None
        self.pages = None
