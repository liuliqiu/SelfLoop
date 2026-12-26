"""Built-in review plugin (weekly planner / summaries entry points).

Contributes through the plugin runtime:

* server-rendered pages ``/planner*`` and ``/summaries*`` (implemented in
  ``pages.py`` next to this module);
* CLI commands ``metrics`` (``metrics set``) and ``verify-week``;
* navigation UI slot entries (周计划 / 周总结).

Domain services stay in ``task_center.services.{planner,planner_metrics,
planner_summaries}`` for compatibility; the kernel app/CLI never register
these paths or commands unless this plugin is enabled.  Trusted in-process
code (no sandbox).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

from task_center.api.pages import create_templates
from task_center.services.review_material_providers import (
    CardsMaterialProvider,
    FilesMaterialProvider,
    PeriodContextMaterialProvider,
    SupplementsMaterialProvider,
    WeekMetricsMaterialProvider,
)


def _load_sibling(module_file: str, name: str) -> Any:
    path = Path(__file__).resolve().parent / module_file
    module_name = f"task_center_plugin_review_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 review 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering review pages, CLI commands and nav."""

    def __init__(self) -> None:
        self.router: Any = None
        self.period_router: Any = None
        self.settings_router: Any = None

    def register(self, ctx: Any) -> None:
        pages_module = _load_sibling("pages.py", "pages")
        period_module = _load_sibling("period_pages.py", "period_pages")
        settings_module = _load_sibling("settings_pages.py", "settings_pages")
        cli_module = _load_sibling("cli.py", "cli")

        templates = create_templates(ctx.app_config)
        self.router = pages_module.create_router(templates)
        ctx.register_api_router(self.router)
        self.period_router = period_module.create_router(templates)
        ctx.register_api_router(self.period_router)
        self.settings_router = settings_module.create_router(templates)
        ctx.register_api_router(self.settings_router)

        for provider in (
            CardsMaterialProvider(),
            FilesMaterialProvider(),
            PeriodContextMaterialProvider(),
            SupplementsMaterialProvider(),
            WeekMetricsMaterialProvider(),
        ):
            ctx.register_material_source(provider)

        ctx.register_cli_command(
            "metrics",
            cli_module.build_metrics_app(),
            help="管理周指标覆盖值。",
        )
        ctx.register_cli_command(
            "verify-week",
            cli_module.verify_week,
            help="核验周总结数值与指标一致性。",
        )
        ctx.register_cli_command(
            "review",
            cli_module.build_review_cli(),
            help="周期复盘周节奏：预备/补课/跳过/确认。",
        )

        ctx.register_ui_slot("nav", {"title": "周期", "href": "/periods"})
        ctx.register_ui_slot(
            "settings_section",
            {"title": "周期", "href": "/settings/periods", "widget": "tab"},
        )

    def unload(self) -> None:
        self.router = None
        self.period_router = None
        self.settings_router = None
