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

import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

from task_center.api.pages import create_templates
from task_center.services import results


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


async def _latest_result_section(_context: Any) -> dict[str, Any] | None:
    """Structured recent section for the file center (issue #39)."""

    config = _context.config
    data = await asyncio.to_thread(results.latest_result, config)
    result = data.get("result")
    if not result:
        return None
    files = list(result.get("files") or [])
    entries: list[dict[str, Any]] = []
    for item in files:
        meta_lines = [line for line in str(item.get("meta") or "").splitlines() if line.strip()]
        entries.append(
            {
                "title": str(item.get("title") or item.get("name") or ""),
                "summary": meta_lines[0] if meta_lines else "",
                "mtime": item.get("mtime"),
                "size": item.get("size"),
                "artifact_path": str(item.get("path") or ""),
            }
        )
    actions: list[dict[str, Any]] = []
    if result.get("folder"):
        actions.append(
            {
                "title": "查看文件夹",
                "artifact_path": str(result["folder"]),
                "action": "browse",
            }
        )
    current_week = str(data.get("current_week") or "")
    week = str(result.get("week") or "")
    warning = ""
    if not result.get("is_current") and week:
        warning = f"当前周（{current_week}）没有可用结果，展示最近一周：{week}。"
    badges = ["技术雷达周报", f"{len(files)} 个分类分册"]
    if result.get("kind") == "summary":
        badges = ["技术雷达周报", "周报总览"]
    return {
        "title": f"最新结果 · {week}",
        "warning": warning,
        "badges": badges,
        "entries": entries,
        "actions": actions,
    }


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
        # Legacy CLI alias (issue #11): `self-loop tech-radar ...` still works.
        ctx.register_cli_command("tech-radar", self.cli, help="雷达结果（tech-radar 兼容别名）。")

        ctx.register_ui_slot("nav", {"title": "最新结果", "href": "/results"})

        roots = tuple(ctx.app_config.artifact_roots)
        radar_root = next(
            (root for root in roots if root.name in {"radar", "tech-radar", "radar-server"}),
            roots[0] if roots else None,
        )
        if radar_root is not None:
            ctx.register_file_source(
                {
                    "id": "radar",
                    "root": str(radar_root),
                    "views": [
                        {
                            "id": "output",
                            "title": "报告结果",
                            "description": "最新周报与分类分册",
                            "group": "result",
                            "base_path": "output",
                            "include_in_recent": True,
                            "show_in_quick": True,
                            "order": 10,
                            "icon": "file",
                        },
                        {
                            "id": "markdown",
                            "title": "抓取正文",
                            "description": "清洗后的文章正文",
                            "group": "document",
                            "base_path": "markdown",
                            "include_in_recent": False,
                            "show_in_quick": True,
                            "order": 20,
                            "icon": "md",
                        },
                        {
                            "id": "inputs",
                            "title": "报告输入",
                            "description": "每周报告的结构化输入",
                            "group": "document",
                            "base_path": "inputs",
                            "include_in_recent": False,
                            "show_in_quick": True,
                            "order": 30,
                            "icon": "layers",
                        },
                        {
                            "id": "raw",
                            "title": "原始数据",
                            "description": "采集流水线原始响应（高级）",
                            "group": "raw",
                            "base_path": "raw",
                            "include_in_recent": False,
                            "show_in_quick": True,
                            "order": 90,
                            "icon": "database",
                        },
                    ],
                }
            )
            ctx.register_file_center_section(
                {
                    "slot": "recent",
                    "id": "radar.latest",
                    "title": "最新结果",
                    "order": 10,
                    "provider": _latest_result_section,
                }
            )

    def unload(self) -> None:
        self.pages_router = None
        self.cli = None
