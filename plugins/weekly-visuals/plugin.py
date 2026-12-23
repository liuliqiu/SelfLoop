"""Built-in weekly-visuals consumer plugin (personal, optional).

Depends on the thin generic renderer plugin ``visuals`` (``requires`` in the
manifest): contributes the weekly-metrics page ``/visuals/weekly`` and the
legacy ``POST /visuals/refresh`` compatibility route.  Images are still served
by the ``visuals`` plugin's ``/visuals/image/{path}`` route from the shared
output directory.

Rendering/scene logic stays in kernel services
``task_center.services.{visuals_scenes,weekly_visuals}`` for compatibility; the
kernel app never registers these routes unless this plugin is enabled.
Trusted in-process code (no sandbox).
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
    module_name = f"task_center_plugin_weekly_visuals_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 weekly-visuals 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering the weekly data visualization pages."""

    def __init__(self) -> None:
        self.router: Any = None

    def register(self, ctx: Any) -> None:
        pages_module = _load_sibling("pages.py", "pages")
        templates = create_templates(ctx.app_config)
        self.router = pages_module.create_router(templates)
        ctx.register_api_router(self.router)

    def unload(self) -> None:
        self.router = None
