"""Built-in capture plugin shell (inbox / capture domain placeholder).

P2D deliberately ships only a scaffold so later phases can build on it without
conflicting with the kernel:

* inbox page ``GET /capture`` (rendered as the 收件箱 tab of the 智能体 group,
  no standalone sidebar nav entry);
* API info route ``GET /api/v1/plugins/capture/info``;
* placeholder ``CaptureSource`` interface and ``capture.poll`` JobHandler
  (returns a skipped JobResult; P3A/P3B add real sources, P4B adds AI
  classification).

Trusted in-process code (no sandbox).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from task_center.api.pages import create_templates
from task_center.jobs import JOB_STATUS_SKIPPED, JobContext, JobResult
from task_center.services.review_material_providers import CapturesMaterialProvider


def _load_sibling(module_file: str, name: str) -> Any:
    path = Path(__file__).resolve().parent / module_file
    module_name = f"task_center_plugin_capture_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 capture 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class CaptureItem:
    """Minimal placeholder item shape; real capture model arrives in P3A."""

    source: str
    external_id: str
    content: str = ""
    tags: tuple[str, ...] = ()


@dataclass
class CaptureSource:
    """Placeholder CaptureSource interface (real sources land in P3A/P3B)."""

    source_id: str = "capture.placeholder"
    items: list[CaptureItem] = field(default_factory=list)

    async def poll(self, ctx: Any = None) -> list[CaptureItem]:
        return []


class CapturePlaceholderJobHandler:
    """Placeholder ``capture.poll`` handler: no-op until P3A."""

    async def run(self, ctx: JobContext) -> JobResult:
        return JobResult(
            status=JOB_STATUS_SKIPPED,
            outcome="capture.poll",
            message="capture 模型将在 P3 提供（当前为占位 JobHandler）",
        )


class Plugin:
    """Lifecycle object registering the capture plugin shell."""

    def __init__(self) -> None:
        self.source: CaptureSource | None = None
        self.handler: CapturePlaceholderJobHandler | None = None
        self.router: Any = None

    def register(self, ctx: Any) -> None:
        self.source = CaptureSource()
        self.handler = CapturePlaceholderJobHandler()
        ctx.register_job_handler("capture.poll", self.handler)
        ctx.register_material_source(CapturesMaterialProvider())

        pages_module = _load_sibling("pages.py", "pages")
        templates = create_templates(ctx.app_config)
        router = pages_module.create_router(templates)

        @router.get("/api/v1/plugins/capture/info")
        async def capture_info() -> dict[str, Any]:
            return {
                "plugin": "capture",
                "status": "active",
                "source_id": self.source.source_id if self.source else "capture.placeholder",
                "message": "收件箱/捕获已启用；AI 分类建议 P4B 可用（不自动修改）",
            }

        self.router = router
        ctx.register_api_router(router)

    def unload(self) -> None:
        self.source = None
        self.handler = None
        self.router = None
