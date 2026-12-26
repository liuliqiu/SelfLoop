"""Settings center "账号" tab: human + agent accounts and API token management.

Admin only.  All business logic is delegated to ``task_center.services.auth``;
this module only renders pages and maps service errors onto user-facing
messages.  Token plaintext is shown once in the POST response page and is
never persisted, logged, or placed in a redirect URL.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import form_text as _form_text
from task_center.errors import AppError, ForbiddenError
from task_center.services import auth

SETTINGS_ACCOUNTS_HREF = "/settings/accounts"
HUMAN_ROLES = ("admin", "member")


def _redirect(**params: Any) -> RedirectResponse:
    clean = {key: str(value) for key, value in params.items() if value not in (None, "")}
    suffix = "?" + urlencode(clean) if clean else ""
    return RedirectResponse(SETTINGS_ACCOUNTS_HREF + suffix, status_code=303)


def _token_status(token: dict[str, Any]) -> tuple[str, str, str]:
    """Return ``(status, label, badge_class)`` for an API token row."""
    if token.get("revoked_at"):
        return "revoked", "已撤销", "status-muted"
    if not token.get("active"):
        return "expired", "已过期", "status-warn"
    return "active", "有效", "status-success"


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    def _require_admin(request: Request) -> Any:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return actor

    async def _accounts_context(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        new_token: str = "",
        new_token_user: str = "",
        new_token_name: str = "",
        open_dialog: str = "",
        reset_target: str = "",
    ) -> dict[str, Any]:
        state = request.app.state.tc
        database = state.database
        actor = _require_admin(request)
        users = await auth.list_users(database)
        names = {str(user["id"]): str(user["name"]) for user in users}
        humans = [user for user in users if user["type"] == "human"]
        human_ids = [str(user["id"]) for user in humans]
        default_creator = actor.id if actor.id in human_ids else (human_ids[0] if human_ids else "")
        rows: list[dict[str, Any]] = []
        for user in users:
            tokens = await auth.list_api_tokens(database, str(user["id"]))
            token_rows: list[dict[str, Any]] = []
            for token in tokens:
                status, label, badge = _token_status(token)
                token_rows.append(
                    {**token, "status": status, "status_label": label, "badge": badge}
                )
            created_by = user.get("created_by")
            creator_label = names.get(str(created_by)) or str(created_by) if created_by else "—"
            rows.append(
                {
                    **user,
                    "type_label": "人类" if user["type"] == "human" else "智能体",
                    "creator_label": creator_label,
                    "tokens": token_rows,
                }
            )
        return {
            "accounts": rows,
            "human_accounts": humans,
            "default_creator": default_creator,
            "human_roles": HUMAN_ROLES,
            "error": error or request.query_params.get("error", ""),
            "notice": notice or request.query_params.get("notice", ""),
            "new_token": new_token,
            "new_token_user": new_token_user,
            "new_token_name": new_token_name,
            "open_dialog": open_dialog or request.query_params.get("dialog", ""),
            "reset_target": reset_target or request.query_params.get("reset", ""),
        }

    async def _render(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        new_token: str = "",
        new_token_user: str = "",
        new_token_name: str = "",
        open_dialog: str = "",
        reset_target: str = "",
        status_code: int = 200,
    ) -> Response:
        context = await _accounts_context(
            request,
            error=error,
            notice=notice,
            new_token=new_token,
            new_token_user=new_token_user,
            new_token_name=new_token_name,
            open_dialog=open_dialog,
            reset_target=reset_target,
        )
        return templates.TemplateResponse(
            request,
            "settings_accounts.html",
            build_context(
                request,
                "settings",
                active_settings_href=SETTINGS_ACCOUNTS_HREF,
                **context,
            ),
            status_code=status_code,
        )

    @router.get("/settings/accounts")
    async def settings_accounts_page(request: Request) -> Response:
        _require_admin(request)
        return await _render(request)

    @router.post("/settings/accounts")
    async def settings_accounts_create_human(request: Request) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        form = await request.form()
        name = _form_text(form, "name")
        password = _form_text(form, "password")
        role_raw = _form_text(form, "role").strip()
        if role_raw and role_raw not in HUMAN_ROLES:
            return _redirect(
                dialog="create-human", error="角色无效：人类账号角色必须是 admin 或 member"
            )
        try:
            created = await auth.create_user(
                state.database,
                name=name,
                user_type="human",
                password=password,
                role=role_raw or None,
            )
        except AppError as exc:
            return _redirect(dialog="create-human", error=exc.message)
        return _redirect(notice=f"已创建人类账号 {created['name']}（{created['role']}）")

    @router.post("/settings/accounts/agents")
    async def settings_accounts_create_agent(request: Request) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        form = await request.form()
        name = _form_text(form, "name")
        creator = _form_text(form, "created_by").strip()
        token_name = _form_text(form, "token_name").strip()
        if not creator:
            return await _render(
                request,
                error="请选择人类创建者（created_by）",
                open_dialog="create-agent",
            )
        try:
            agent = await auth.create_user(
                state.database,
                name=name,
                user_type="agent",
                created_by=creator,
            )
        except AppError as exc:
            return await _render(request, error=exc.message, open_dialog="create-agent")
        if token_name:
            try:
                _record, plaintext = await auth.create_api_token(
                    state.database, user=str(agent["id"]), name=token_name
                )
            except AppError as exc:
                return await _render(
                    request,
                    error=f"已创建智能体 {agent['name']}，但创建 token 失败：{exc.message}",
                    notice=f"已创建智能体 {agent['name']}",
                )
            return await _render(
                request,
                notice=f"已创建智能体 {agent['name']} 并生成 token {token_name}",
                new_token=plaintext,
                new_token_user=str(agent["name"]),
                new_token_name=token_name,
            )
        return _redirect(notice=f"已创建智能体 {agent['name']}")

    @router.post("/settings/accounts/tokens/{token_id}/revoke")
    async def settings_accounts_revoke_token(request: Request, token_id: str) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        token = await auth.revoke_api_token(state.database, token_id)
        return _redirect(notice=f"已撤销 token {token['name']}（{token['id']}）")

    @router.post("/settings/accounts/{user_id}/profile")
    async def settings_accounts_update_profile(request: Request, user_id: str) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        user = await auth.get_user(state.database, user_id)
        form = await request.form()
        github_username = _form_text(form, "github_username")
        git_emails = _form_text(form, "git_emails")
        try:
            await auth.update_user_profile(
                state.database,
                user_id,
                github_username=github_username,
                git_emails=git_emails,
            )
        except AppError as exc:
            return _redirect(error=exc.message)
        return _redirect(notice=f"已保存 {user.name} 的基本信息")

    @router.post("/settings/accounts/{user_id}/password")
    async def settings_accounts_set_password(request: Request, user_id: str) -> Response:
        actor = _require_admin(request)
        state = request.app.state.tc
        user = await auth.get_user(state.database, user_id)
        form = await request.form()
        new_password = _form_text(form, "new_password")
        if user.type != "human":
            return _redirect(
                dialog="reset-password",
                reset=user.id,
                error="只有人类账号可以设置密码",
            )
        try:
            await auth.set_password(state.database, user.name, new_password)
        except AppError as exc:
            return _redirect(dialog="reset-password", reset=user.id, error=exc.message)
        if user.id == actor.id:
            return RedirectResponse(f"/login?next={quote(SETTINGS_ACCOUNTS_HREF)}", status_code=303)
        return _redirect(notice=f"已重置 {user.name} 的密码（旧会话已失效）")

    @router.post("/settings/accounts/{user_id}/tokens")
    async def settings_accounts_create_token(request: Request, user_id: str) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        user = await auth.get_user(state.database, user_id)
        form = await request.form()
        token_name = _form_text(form, "name").strip()
        try:
            _record, plaintext = await auth.create_api_token(
                state.database, user=user.id, name=token_name
            )
        except AppError as exc:
            return await _render(request, error=exc.message)
        return await _render(
            request,
            notice=f"已为 {user.name} 创建 token {token_name}",
            new_token=plaintext,
            new_token_user=user.name,
            new_token_name=token_name,
        )

    return router
