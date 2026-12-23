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
                "status": "active",
                "message": "AI Gateway P4A + 工作流 P4B 已启用（预备/陪练/上卷/分类/计划/维护）",
            }

        @router.get("/ai/audit")
        async def ai_audit_page(request: Request) -> Response:
            from task_center import ai_gateway
            from task_center.api.deps import get_current_user
            from task_center.services import ai_usage, ai_workflows, period_actions

            state = request.app.state.tc
            actor = get_current_user(request)
            owner_id = request.query_params.get("owner_id")
            acting, target, can_write = await period_actions.resolve_target(
                state.database, actor=actor, owner_id=owner_id
            )
            gateway = getattr(state, "ai_gateway", None)
            if gateway is None:
                gateway = ai_gateway.AIGateway(state.config.ai, db=state.database)
            status = gateway.status()
            month = request.query_params.get("month") or None
            usage = await ai_usage.ai_usage(
                state.database,
                actor=acting,
                owner_id=target,
                month=month,
                config=state.config,
            )
            invocations = await ai_gateway.list_ai_invocations(
                state.database, actor=acting, owner_id=target, limit=50
            )
            feedback = await ai_workflows.list_feedback(
                state.database, actor=acting, owner_id=target, limit=50
            )
            context = build_context(
                request,
                "ai_audit",
                owner_id=owner_id,
                actor=actor,
                can_write=can_write,
                ai_status=status,
                ai_usage=usage,
                month=month or usage["month"],
                invocations=invocations,
                feedback=feedback,
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            )
            return templates.TemplateResponse(request, "ai_audit.html", context)

        @router.post("/ai/feedback")
        async def ai_feedback_submit(request: Request) -> Response:
            from urllib.parse import urlencode

            from fastapi.responses import RedirectResponse

            from task_center.api.deps import get_current_user
            from task_center.api.pages import form_text as _form_text
            from task_center.errors import AppError
            from task_center.services import ai_workflows, period_actions

            state = request.app.state.tc
            actor = get_current_user(request)
            owner_id = request.query_params.get("owner_id")
            form = await request.form()
            try:
                await period_actions.assert_write_space(
                    state.database, actor=actor, owner_id=owner_id
                )
                await ai_workflows.record_feedback(
                    state.database,
                    verdict=_form_text(form, "verdict").strip(),
                    invocation_id=_form_text(form, "invocation_id").strip() or None,
                    target_type=_form_text(form, "target_type").strip(),
                    target_ref=_form_text(form, "target_ref").strip(),
                    note=_form_text(form, "note").strip(),
                    actor=actor,
                    owner_id=owner_id,
                )
            except AppError as exc:
                query = {"error": exc.message}
                if owner_id:
                    query["owner_id"] = owner_id
                return RedirectResponse("/ai/audit?" + urlencode(query), status_code=303)
            query = {"notice": "反馈已记录"}
            if owner_id:
                query["owner_id"] = owner_id
            return RedirectResponse("/ai/audit?" + urlencode(query), status_code=303)

        self.router = router
        ctx.register_api_router(router)
        ctx.register_ui_slot("nav", {"title": "助手", "href": "/assistant"})

    def unload(self) -> None:
        self.router = None
