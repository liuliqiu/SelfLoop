"""Built-in radar plugin (personal/integration, optional; renamed from tech-radar).

Contributes through the plugin runtime:

* server-rendered page ``/results`` (implemented in ``pages.py`` next to this
  module);
* CLI group ``radar`` (``results`` shows the latest radar output) plus the
  legacy ``tech-radar`` CLI alias;
* navigation UI slot entry (最新结果).

Link proxy routes (``/links``, ``/l/{id}``, ``/api/v1/links``) live in the
separate ``link-proxy`` plugin (issue #10).  Domain services remain in
``task_center.services.{results,links,artifacts}`` for compatibility; the
kernel app never registers these routes unless this plugin is enabled.
Standalone scripts under ``scripts/tech_radar`` and ``scripts/fetch`` stay
external tools that this plugin reads results from; they are not imported by
the service core.  Trusted in-process code (no sandbox).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

from task_center.api.pages import create_templates


def _load_sibling(module_file: str, name: str) -> Any:
    path = Path(__file__).resolve().parent / module_file
    module_name = f"task_center_plugin_radar_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 radar 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering radar results page, CLI and nav."""

    def __init__(self) -> None:
        self.pages_router: Any = None
        self.cli: Any = None

    def register(self, ctx: Any) -> None:
        pages_module = _load_sibling("pages.py", "pages")
        cli_module = _load_sibling("cli.py", "cli")

        templates = create_templates(ctx.app_config)
        self.pages_router = pages_module.create_router(templates)
        ctx.register_api_router(self.pages_router)

        self.cli = cli_module.build_radar_app()
        ctx.register_cli_command("radar", self.cli, help="雷达结果。")
        # Legacy CLI alias (issue #11): `task-center tech-radar ...` still works.
        ctx.register_cli_command("tech-radar", self.cli, help="雷达结果（tech-radar 兼容别名）。")

        ctx.register_ui_slot("nav", {"title": "最新结果", "href": "/results"})

    def unload(self) -> None:
        self.pages_router = None
        self.cli = None
