"""Built-in link-proxy plugin (personal/integration, optional).

Contributes through the plugin runtime:

* server-rendered link page ``/links`` and the public anonymous ``/l/{id}``
  link proxy redirect (implemented in ``pages.py`` next to this module);
* JSON API ``POST /api/v1/links`` and ``GET /api/v1/links`` (``api.py``);
* navigation UI slot entry (链接).

Domain services remain in ``task_center.services.links`` for compatibility;
the kernel app never registers these routes unless this plugin is enabled.
``radar`` still writes proxy links through ``services.links`` (or the
HTTP API when this plugin is enabled) and keeps its raw-URL fallback when the
link-proxy plugin is not enabled.  Trusted in-process code (no sandbox).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

from task_center.api.pages import create_templates
from task_center.services.review_material_providers import LinksMaterialProvider


def _load_sibling(module_file: str, name: str) -> Any:
    path = Path(__file__).resolve().parent / module_file
    module_name = f"task_center_plugin_link_proxy_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 link-proxy 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering link-proxy pages, API and nav."""

    def __init__(self) -> None:
        self.pages_router: Any = None
        self.api_router: Any = None

    def register(self, ctx: Any) -> None:
        pages_module = _load_sibling("pages.py", "pages")
        api_module = _load_sibling("api.py", "api")

        templates = create_templates(ctx.app_config)
        self.pages_router = pages_module.create_router(templates)
        ctx.register_api_router(self.pages_router)
        self.api_router = api_module.create_router()
        ctx.register_api_router(self.api_router)

        ctx.register_material_source(LinksMaterialProvider())
        ctx.register_ui_slot("nav", {"title": "链接", "href": "/links"})

    def unload(self) -> None:
        self.pages_router = None
        self.api_router = None
