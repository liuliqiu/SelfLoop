"""Built-in assistant plugin: AI chat page + AI audit/usage page.

* ``GET /assistant`` - chat UI (AI status hint, own conversation history,
  messages with AI-generated metadata, tool calls, proposed actions);
* ``POST /assistant/messages`` - run one assistant turn via the kernel
  :mod:`task_center.services.assistant` service (bounded read-only tool loop);
* ``POST /assistant/actions/{conversation_id}/{action_id}/adopt|reject`` -
  confirm or ignore a proposed write action (never auto-executed);
* ``POST /assistant/conversations/{conversation_id}/delete`` - delete an owned
  conversation;
* ``GET /ai/audit`` + ``POST /ai/feedback`` - AI usage/status/audit/feedback;
* ``GET /api/v1/plugins/assistant/info`` - read-only info route.

All data access is owner-scoped via the authenticated actor (conversation
files live under ``<data_dir>/spaces/<owner_id>/assistant/``).  AI calls go
through :class:`AIGateway`; AI disabled/unavailable/timeout degrades with a
clear error instead of a 500.  Trusted in-process code (no sandbox).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context, create_templates
from task_center.api.pages import form_text as _form_text
from task_center.errors import AppError, NotFoundError, ValidationError
from task_center.services import assistant

AI_STATE_LABELS = {
    "ready": "就绪",
    "disabled": "已关闭（应急开关）",
    "missing_key": "缺少 API Key",
    "unconfigured": "未配置模型",
}


class Plugin:
    """Lifecycle object registering the assistant plugin."""

    def __init__(self) -> None:
        self.router: Any = None

    def register(self, ctx: Any) -> None:
        templates = create_templates(ctx.app_config)
        router = APIRouter()

        def _state(request: Request) -> Any:
            return request.app.state.tc

        def _gateway(state: Any) -> Any:
            gateway = getattr(state, "ai_gateway", None)
            if gateway is not None:
                return gateway
            from task_center.ai_gateway import AIGateway

            return AIGateway(state.config.ai, db=state.database)

        def _conversation_href(conversation_id: str | None = None, **params: Any) -> str:
            query = {key: str(value) for key, value in params.items() if value}
            if conversation_id:
                query["c"] = conversation_id
            return "/assistant" + ("?" + urlencode(query) if query else "")

        @router.get("/assistant")
        async def assistant_page(request: Request) -> Response:
            state = _state(request)
            actor = get_current_user(request)
            conversation_id = (request.query_params.get("c") or "").strip()
            conversation: dict[str, Any] | None = None
            if conversation_id:
                try:
                    conversation = assistant.get_conversation(state.config, actor, conversation_id)
                except ValidationError as exc:
                    raise NotFoundError("会话不存在", code="conversation_not_found") from exc
            conversations = assistant.list_conversations(state.config, actor)
            gateway = _gateway(state)
            ai_status = gateway.status()
            context = build_context(
                request,
                "assistant",
                ai_status=ai_status,
                ai_state_label=AI_STATE_LABELS.get(
                    str(ai_status.get("state")), str(ai_status.get("state"))
                ),
                conversations=conversations,
                conversation=conversation,
                selected_id=conversation.get("id") if conversation else "",
                messages=list(conversation.get("messages") or []) if conversation else [],
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            )
            return templates.TemplateResponse(request, "assistant.html", context)

        @router.post("/assistant/messages")
        async def assistant_message_submit(request: Request) -> Response:
            state = _state(request)
            actor = get_current_user(request)
            form = await request.form()
            message = _form_text(form, "message").strip()
            conversation_id = _form_text(form, "conversation_id").strip() or None
            try:
                result = await assistant.run_turn(
                    state.database,
                    state.config,
                    actor,
                    message,
                    conversation_id,
                    gateway=_gateway(state),
                    plugin_runtime=getattr(request.app.state, "plugin_runtime", None),
                )
            except AppError as exc:
                if isinstance(exc, NotFoundError):
                    raise
                return RedirectResponse(
                    _conversation_href(conversation_id, error=exc.message), status_code=303
                )
            conversation = result.get("conversation") or {}
            target_id = str(conversation.get("id") or conversation_id or "")
            if result.get("ok"):
                return RedirectResponse(_conversation_href(target_id), status_code=303)
            error = str(result.get("error") or "")
            status = str(result.get("status") or "")
            if not error:
                error = {
                    "disabled": "AI 已关闭（ai.enabled=false），无法生成回复",
                    "unavailable": "AI 当前不可用，请检查模型与 API key 配置",
                    "timeout": "助手回合超时，请稍后重试",
                }.get(status, "AI 调用失败")
            return RedirectResponse(_conversation_href(target_id, error=error), status_code=303)

        @router.post("/assistant/actions/{conversation_id}/{action_id}/adopt")
        async def assistant_action_adopt(
            request: Request, conversation_id: str, action_id: str
        ) -> Response:
            state = _state(request)
            actor = get_current_user(request)
            try:
                result = await assistant.adopt_action(
                    state.database, state.config, actor, conversation_id, action_id
                )
            except NotFoundError:
                raise
            except AppError as exc:
                return RedirectResponse(
                    _conversation_href(conversation_id, error=exc.message), status_code=303
                )
            if result.get("ok"):
                status = str(result.get("status") or "")
                notice = (
                    "该建议已执行过，未重复创建"
                    if status == "already_adopted"
                    else "已确认执行建议操作"
                )
                return RedirectResponse(
                    _conversation_href(conversation_id, notice=notice), status_code=303
                )
            error = str(result.get("error") or "执行建议操作失败")
            return RedirectResponse(
                _conversation_href(conversation_id, error=error), status_code=303
            )

        @router.post("/assistant/actions/{conversation_id}/{action_id}/reject")
        async def assistant_action_reject(
            request: Request, conversation_id: str, action_id: str
        ) -> Response:
            state = _state(request)
            actor = get_current_user(request)
            try:
                result = assistant.reject_action(state.config, actor, conversation_id, action_id)
            except NotFoundError:
                raise
            except AppError as exc:
                return RedirectResponse(
                    _conversation_href(conversation_id, error=exc.message), status_code=303
                )
            joined = "已忽略建议操作"
            if result.get("status") == "already_rejected":
                joined = "该建议已忽略"
            return RedirectResponse(
                _conversation_href(conversation_id, notice=joined), status_code=303
            )

        @router.post("/assistant/conversations/{conversation_id}/delete")
        async def assistant_conversation_delete(request: Request, conversation_id: str) -> Response:
            state = _state(request)
            actor = get_current_user(request)
            try:
                assistant.delete_conversation(state.config, actor, conversation_id)
            except NotFoundError:
                raise
            except AppError as exc:
                return RedirectResponse(_conversation_href(error=exc.message), status_code=303)
            return RedirectResponse(_conversation_href(notice="已删除会话"), status_code=303)

        @router.get("/api/v1/plugins/assistant/info")
        async def assistant_info() -> dict[str, Any]:
            return {
                "plugin": "assistant",
                "status": "active",
                "message": "AI 助手已启用：/assistant 对话页与 /ai/audit 审计页",
            }

        @router.get("/ai/audit")
        async def ai_audit_page(request: Request) -> Response:
            from task_center import ai_gateway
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
            from task_center.services import ai_tool_audit

            tool_invocations = await ai_tool_audit.list_tool_invocations(
                state.database, actor=acting, owner_id=target, limit=100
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
                tool_invocations=tool_invocations,
                feedback=feedback,
                notice=request.query_params.get("notice", ""),
                error=request.query_params.get("error", ""),
            )
            return templates.TemplateResponse(request, "ai_audit.html", context)

        @router.post("/ai/feedback")
        async def ai_feedback_submit(request: Request) -> Response:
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
