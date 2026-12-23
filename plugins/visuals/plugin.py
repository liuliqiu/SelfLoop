"""Thin generic visuals plugin (personal, optional): JSON -> image renderer.

Contributes through the plugin runtime:

* server-rendered pages ``/visuals``, ``POST /visuals/render`` and
  ``/visuals/image/{path}`` (implemented in ``pages.py`` next to this module);
* navigation UI slot entry (可视化).

This plugin is domain-agnostic: it only imports the kernel generic renderer
``task_center.services.visual_render`` (pure-Python SVG default engine, optional
imagekit engine) and knows nothing about weekly metrics/Garmin.  Weekly data
visualization is the separate consumer plugin ``weekly-visuals`` which requires
this plugin.  Trusted in-process code (no sandbox).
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
    module_name = f"task_center_plugin_visuals_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 visuals 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering generic visuals pages and navigation."""

    def __init__(self) -> None:
        self.router: Any = None

    def register(self, ctx: Any) -> None:
        pages_module = _load_sibling("pages.py", "pages")
        templates = create_templates(ctx.app_config)
        self.router = pages_module.create_router(templates, dict(ctx.config))
        ctx.register_api_router(self.router)
        ctx.register_ui_slot("nav", {"title": "可视化", "href": "/visuals"})

    def unload(self) -> None:
        self.router = None
