"""Built-in capture plugin shell (inbox / capture domain placeholder).

P2D deliberately ships only a scaffold so later phases can build on it without
conflicting with the kernel:

* placeholder page ``GET /capture`` ("捕获模型将在 P3 提供");
* UI nav entry (捕获);
* API info route ``GET /api/v1/plugins/capture/info``;
* placeholder ``CaptureSource`` interface and ``capture.poll`` JobHandler
  (returns a skipped JobResult; P3A/P3B add real sources, P4B adds AI
  classification).

Trusted in-process code (no sandbox).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from task_center.api.pages import build_context, create_templates
from task_center.jobs import JOB_STATUS_SKIPPED, JobContext, JobResult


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

        templates = create_templates(ctx.app_config)
        router = APIRouter()

        @router.get("/capture")
        async def capture_page(request: Request) -> Response:
            return templates.TemplateResponse(
                request,
                "capture.html",
                build_context(
                    request,
                    "capture",
                    source_id=self.source.source_id if self.source else "capture.placeholder",
                ),
            )

        @router.get("/api/v1/plugins/capture/info")
        async def capture_info() -> dict[str, Any]:
            return {
                "plugin": "capture",
                "status": "placeholder",
                "source_id": self.source.source_id if self.source else "capture.placeholder",
                "message": "capture 模型将在 P3 提供（P3A/P3B 捕获与收件箱，P4B AI 分类）",
            }

        self.router = router
        ctx.register_api_router(router)
        ctx.register_ui_slot("nav", {"title": "捕获", "href": "/capture"})

    def unload(self) -> None:
        self.source = None
        self.handler = None
        self.router = None
