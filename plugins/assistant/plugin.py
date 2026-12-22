"""Built-in assistant plugin shell (AI gateway / assistant placeholder).

P2D ships only a scaffold; it never calls a real AI provider:

* placeholder page ``GET /assistant`` ("AI Gateway/助手将在 P4 实现");
* UI nav entry (助手);
* read-only info route ``GET /api/v1/plugins/assistant/info``.

P4A/P4B implement the AI Gateway and assistant flows on top of this plugin.
Trusted in-process code (no sandbox).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from task_center.api.pages import build_context, create_templates


class Plugin:
    """Lifecycle object registering the assistant plugin shell."""

    def __init__(self) -> None:
        self.router: Any = None

    def register(self, ctx: Any) -> None:
        templates = create_templates(ctx.app_config)
        router = APIRouter()

        @router.get("/assistant")
        async def assistant_page(request: Request) -> Response:
            return templates.TemplateResponse(
                request,
                "assistant.html",
                build_context(request, "assistant"),
            )

        @router.get("/api/v1/plugins/assistant/info")
        async def assistant_info() -> dict[str, Any]:
            return {
                "plugin": "assistant",
                "status": "placeholder",
                "message": "AI Gateway / 助手将在 P4 提供（P4A/P4B 实现，不调用真实 AI）",
            }

        self.router = router
        ctx.register_api_router(router)
        ctx.register_ui_slot("nav", {"title": "助手", "href": "/assistant"})

    def unload(self) -> None:
        self.router = None
