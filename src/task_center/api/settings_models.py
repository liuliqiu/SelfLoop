"""Settings center "模型" tab: AI Gateway model/profile configuration (admin only).

Persists the AI section to ``<data_dir>/ai-config.json`` (the state file
overrides ``self-loop.toml [ai]``; legacy ``task-center.toml [ai]`` is still
read, and environment variables still take precedence) and hot-applies the new
:class:`~task_center.config.AiConfig` to the running app
(``app.state.tc.config``, plugin runtime config and injected AI gateway).

API key **values** are never accepted, rendered, logged or persisted: only the
name of the environment variable (``api_key_env``) is stored.  The page shows
key availability as a boolean derived from ``os.environ``.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.ai_gateway import AIGateway
from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import form_text as _form_text
from task_center.config import (
    SUPPORTED_AI_PROVIDERS,
    AiConfig,
    AiProfileConfig,
    ConfigError,
    _load_ai_config,
    _validate_ai_base_url,
    ai_config_to_state,
    save_ai_state_file,
)
from task_center.errors import ForbiddenError, NotFoundError

SETTINGS_MODELS_HREF = "/settings/models"

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_STATE_LABELS = {
    "disabled": "已关闭",
    "unconfigured": "未配置模型",
    "missing_key": "缺少 API Key",
    "ready": "就绪",
}
_STATE_BADGES = {
    "disabled": "status-muted",
    "unconfigured": "status-warn",
    "missing_key": "status-warn",
    "ready": "status-success",
}
_MAX_NAME_LEN = 64
_MAX_STR_LEN = 512


def _redirect(**params: Any) -> RedirectResponse:
    clean = {key: str(value) for key, value in params.items() if value not in (None, "")}
    suffix = "?" + urlencode(clean) if clean else ""
    return RedirectResponse(SETTINGS_MODELS_HREF + suffix, status_code=303)


def _parse_float(raw: str, label: str, default: float, errors: list[str]) -> float:
    text = raw.strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        errors.append(f"{label} 必须是数字")
        return default
    if not math.isfinite(value):
        errors.append(f"{label} 必须是有限数字")
        return default
    return value


def _parse_int(raw: str, label: str, default: int, errors: list[str]) -> int:
    text = raw.strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        errors.append(f"{label} 必须是整数")
        return default


def _clean_text(raw: str, label: str, errors: list[str]) -> str:
    value = raw.strip()
    if len(value) > _MAX_STR_LEN:
        errors.append(f"{label} 长度不能超过 {_MAX_STR_LEN} 字符")
        return value[:_MAX_STR_LEN]
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        errors.append(f"{label} 不能包含控制字符")
    return value


def validate_profile_name(name: str) -> str | None:
    """Return an error message when a profile name is invalid, else None."""

    clean = name.strip()
    if not clean:
        return "profile 名称不能为空"
    if len(clean) > _MAX_NAME_LEN:
        return f"profile 名称长度不能超过 {_MAX_NAME_LEN} 字符"
    if not PROFILE_NAME_RE.match(clean):
        return "profile 名称只能包含字母、数字、下划线和连字符（[A-Za-z0-9_-]+）"
    return None


def _parse_profile_form(
    form: Any,
    *,
    name: str,
    existing: AiProfileConfig | None,
    enabled_effective: bool,
) -> tuple[dict[str, Any], list[str]]:
    """Parse and validate the profile form into an ``ai-config.json`` profile dict."""

    errors: list[str] = []
    base = existing or AiProfileConfig(name=name)
    provider = (_form_text(form, "provider").strip() or base.provider).lower()
    if provider not in SUPPORTED_AI_PROVIDERS:
        errors.append("provider 目前只支持 openai 或 mock")
    base_url = _clean_text(_form_text(form, "base_url"), "base_url", errors) or base.base_url
    model = _clean_text(_form_text(form, "model"), "model", errors)
    api_key_env = _clean_text(_form_text(form, "api_key_env"), "api_key_env", errors)
    timeout_seconds = _parse_float(
        _form_text(form, "timeout_seconds"), "timeout_seconds", base.timeout_seconds, errors
    )
    max_input_chars = _parse_int(
        _form_text(form, "max_input_chars"), "max_input_chars", base.max_input_chars, errors
    )
    max_output_tokens = _parse_int(
        _form_text(form, "max_output_tokens"),
        "max_output_tokens",
        base.max_output_tokens,
        errors,
    )
    temperature = _parse_float(
        _form_text(form, "temperature"), "temperature", base.temperature, errors
    )
    max_retries = _parse_int(
        _form_text(form, "max_retries"), "max_retries", base.max_retries, errors
    )
    input_cost = _parse_float(
        _form_text(form, "input_cost_per_1k"),
        "input_cost_per_1k",
        base.input_cost_per_1k,
        errors,
    )
    output_cost = _parse_float(
        _form_text(form, "output_cost_per_1k"),
        "output_cost_per_1k",
        base.output_cost_per_1k,
        errors,
    )
    raw_budget = _form_text(form, "budget_usd").strip()
    budget_usd: float | None = base.budget_usd
    if not raw_budget:
        budget_usd = None
    else:
        try:
            budget_usd = float(raw_budget)
        except ValueError:
            errors.append("budget_usd 必须是数字（留空表示继承/无单独预算）")
            budget_usd = base.budget_usd
        else:
            if not math.isfinite(budget_usd):
                errors.append("budget_usd 必须是有限数字")
                budget_usd = base.budget_usd

    if not 1 <= timeout_seconds <= 600:
        errors.append("timeout_seconds 必须在 1-600 之间")
    if not 1000 <= max_input_chars <= 1_000_000:
        errors.append("max_input_chars 必须在 1000-1000000 之间")
    if not 100 <= max_output_tokens <= 100_000:
        errors.append("max_output_tokens 必须在 100-100000 之间")
    if not 0 <= temperature <= 2:
        errors.append("temperature 必须在 0-2 之间")
    if not 0 <= max_retries <= 5:
        errors.append("max_retries 必须在 0-5 之间")
    if input_cost < 0:
        errors.append("input_cost_per_1k 不能为负")
    if output_cost < 0:
        errors.append("output_cost_per_1k 不能为负")
    if budget_usd is not None and budget_usd < 0:
        errors.append("budget_usd 不能为负")
    if provider == "openai":
        try:
            _validate_ai_base_url(base_url, "base_url")
        except ConfigError as exc:
            errors.append(str(exc))
        if not api_key_env:
            errors.append("openai profile 的 api_key_env 不能为空（只填环境变量名）")
        if enabled_effective and not model:
            errors.append("启用 AI 时 openai profile 的 model 不能为空")

    profile: dict[str, Any] = {
        "provider": provider,
        "base_url": base_url,
        "base_url_env": base.base_url_env,
        "model": model,
        "api_key_env": api_key_env,
        "timeout_seconds": timeout_seconds,
        "max_input_chars": max_input_chars,
        "max_output_tokens": max_output_tokens,
        "temperature": temperature,
        "max_retries": max_retries,
        "input_cost_per_1k": input_cost,
        "output_cost_per_1k": output_cost,
        "budget_usd": budget_usd,
    }
    return profile, errors


def _effective_enabled(form_enabled: bool) -> bool:
    raw = os.environ.get("TASK_CENTER_AI_ENABLED")
    if raw is None:
        return form_enabled
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _profile_key_label(profile: AiProfileConfig) -> tuple[str, str]:
    if profile.provider == "mock":
        return "无需 Key（mock）", "status-muted"
    if profile.key_available():
        return "已设置", "status-success"
    return "未设置", "status-warn"


def _fix_hint(status: dict[str, Any]) -> str:
    """Return a user-facing fix hint for an unavailable AI status (issue #35)."""

    state = str(status.get("state") or "")
    if state == "disabled":
        return (
            "启用 AI：勾选下方「启用 AI」并保存，"
            "或检查环境变量 TASK_CENTER_AI_ENABLED 是否为 false。"
        )
    if state == "unconfigured":
        return "在下方「模型 Profile」中为默认 profile 填写模型名（model）并保存。"
    if state == "missing_key":
        reason = str(status.get("unavailable_reason") or "")
        match = re.search(r"环境变量 (.+?) 未设置", reason)
        env_name = match.group(1) if match else "api_key_env 指定的环境变量"
        return (
            f"在运行服务的环境中设置环境变量 {env_name}"
            f"（例如 export {env_name}=<your-api-key>）后重启/重新加载服务；"
            "不要在本页填写明文 key。"
        )
    if "api_key_env" in str(status.get("unavailable_reason") or ""):
        return "在下方「模型 Profile」中填写 API Key 的环境变量名（api_key_env）并保存。"
    return "检查默认 profile 的 provider / model / base_url / api_key_env 配置。"


def _hot_apply(request: Request, new_ai: AiConfig) -> None:
    from dataclasses import replace

    state = request.app.state.tc
    state.config = replace(state.config, ai=new_ai)
    runtime = getattr(request.app.state, "plugin_runtime", None)
    if runtime is not None:
        runtime.config = replace(runtime.config, ai=new_ai)
    if getattr(state, "ai_gateway", None) is not None:
        from task_center.ai_gateway import AIGateway as _Gateway

        state.ai_gateway = _Gateway(new_ai, db=state.database)


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    def _require_admin(request: Request) -> Any:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return actor

    def _state_section(request: Request) -> dict[str, Any]:
        state = request.app.state.tc
        return ai_config_to_state(state.config.ai)

    def _context(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        editing: str = "",
        form_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state = request.app.state.tc
        ai = state.config.ai
        gateway = AIGateway(ai)
        status = gateway.status()
        state_key = str(status.get("state") or "unconfigured")
        available = bool(status.get("available"))
        unavailable_reason = str(status.get("unavailable_reason") or "")
        resolved = ai.resolved_profiles()
        profiles: list[dict[str, Any]] = []
        for name, profile in resolved.items():
            key_label, key_badge = _profile_key_label(profile)
            profile_state = gateway.profile_status(profile)
            profile_available = bool(profile_state["available"])
            profiles.append(
                {
                    "name": name,
                    "provider": profile.provider,
                    "model": profile.model,
                    "base_url": profile.base_url,
                    "resolved_base_url": profile.resolved_base_url(),
                    "base_url_env": profile.base_url_env,
                    "api_key_env": profile.api_key_env,
                    "key_available": profile.key_available(),
                    "key_label": key_label,
                    "key_badge": key_badge,
                    "available": profile_available,
                    "unavailable_reason": str(profile_state["unavailable_reason"]),
                    "availability_label": "可用" if profile_available else "不可用",
                    "availability_badge": (
                        "status-success" if profile_available else "status-warn"
                    ),
                    "timeout_seconds": profile.timeout_seconds,
                    "max_input_chars": profile.max_input_chars,
                    "max_output_tokens": profile.max_output_tokens,
                    "temperature": profile.temperature,
                    "max_retries": profile.max_retries,
                    "input_cost_per_1k": profile.input_cost_per_1k,
                    "output_cost_per_1k": profile.output_cost_per_1k,
                    "budget_usd": profile.budget_usd,
                    "is_default": name == ai.default_profile,
                    "is_builtin_default": name == "default",
                }
            )
        edit_name = editing.strip()
        edit_profile: dict[str, Any] | None = None
        if edit_name and edit_name in resolved:
            edit_profile = next(row for row in profiles if row["name"] == edit_name)
        return {
            "models_status": status,
            "models_state": state_key,
            "models_state_label": _STATE_LABELS.get(state_key, state_key),
            "models_state_badge": _STATE_BADGES.get(state_key, "status-muted"),
            "models_available": available,
            "models_unavailable_reason": unavailable_reason,
            "models_fix_hint": "" if available else _fix_hint(status),
            "model_profiles": profiles,
            "providers": list(SUPPORTED_AI_PROVIDERS),
            "editing_profile": edit_profile or {},
            "editing_name": edit_profile["name"] if edit_profile else "",
            "profile_form": form_values or {},
            "error": error or request.query_params.get("error", ""),
            "notice": notice or request.query_params.get("notice", ""),
        }

    def _render(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        editing: str = "",
        form_values: dict[str, Any] | None = None,
        status_code: int = 200,
    ) -> Response:
        return templates.TemplateResponse(
            request,
            "settings_models.html",
            build_context(
                request,
                "settings",
                active_settings_href=SETTINGS_MODELS_HREF,
                **_context(
                    request,
                    error=error,
                    notice=notice,
                    editing=editing,
                    form_values=form_values,
                ),
            ),
            status_code=status_code,
        )

    def _persist_and_apply(
        request: Request, section: dict[str, Any]
    ) -> tuple[AiConfig | None, str]:
        """Validate state section, write ai-config.json and hot-apply."""

        try:
            new_ai = _load_ai_config({}, state_section=section)
        except ConfigError as exc:
            return None, str(exc)
        state = request.app.state.tc
        save_ai_state_file(state.config.data_dir, section)
        _hot_apply(request, new_ai)
        return new_ai, ""

    @router.get("/settings/models")
    async def settings_models_page(request: Request) -> Response:
        _require_admin(request)
        return _render(request, editing=request.query_params.get("edit", ""))

    @router.post("/settings/models/global")
    async def settings_models_global(request: Request) -> Response:
        _require_admin(request)
        form = await request.form()
        errors: list[str] = []
        section = _state_section(request)
        raw_enabled = _form_text(form, "enabled").strip().lower()
        enabled = raw_enabled in {"on", "1", "true", "yes"}
        default_profile = _clean_text(
            _form_text(form, "default_profile"), "default_profile", errors
        )
        default_profile = default_profile or "default"
        budget_usd = _parse_float(
            _form_text(form, "budget_usd"),
            "budget_usd",
            float(section.get("budget_usd", 10.0)),
            errors,
        )
        rate_limit = _parse_int(
            _form_text(form, "rate_limit_per_minute"),
            "rate_limit_per_minute",
            int(section.get("rate_limit_per_minute", 60)),
            errors,
        )
        if budget_usd < 0:
            errors.append("budget_usd 不能为负")
        if rate_limit < 0:
            errors.append("rate_limit_per_minute 不能为负")
        section["enabled"] = enabled
        section["default_profile"] = default_profile
        section["budget_usd"] = budget_usd
        section["rate_limit_per_minute"] = rate_limit
        resolved_names = set((section.get("profiles") or {}).keys()) | {"default"}
        if default_profile not in resolved_names:
            errors.append(f"default_profile 指向未知 profile: {default_profile}")
        if _effective_enabled(enabled) and not errors:
            profiles = section.get("profiles") or {}
            target = profiles.get(default_profile)
            if target is not None:
                provider = str(target.get("provider", "openai"))
                model = str(target.get("model", "")).strip()
                if provider == "openai" and not model:
                    errors.append("启用 AI 时默认 profile 的 model 不能为空")
        if errors:
            return _render(
                request,
                error="；".join(errors),
                form_values={
                    "enabled": enabled,
                    "default_profile": default_profile,
                    "budget_usd": budget_usd,
                    "rate_limit_per_minute": rate_limit,
                },
                status_code=400,
            )
        _new_ai, err = _persist_and_apply(request, section)
        if err:
            return _render(request, error=err, status_code=400)
        return _redirect(notice="已保存全局模型设置并热生效")

    @router.post("/settings/models/profiles")
    async def settings_models_create_profile(request: Request) -> Response:
        _require_admin(request)
        form = await request.form()
        raw_name = _form_text(form, "name").strip()
        errors: list[str] = []
        name_error = validate_profile_name(raw_name)
        if name_error:
            errors.append(name_error)
        section = _state_section(request)
        profiles = dict(section.get("profiles") or {})
        if not name_error and raw_name in profiles:
            errors.append(f"profile 名称已存在: {raw_name}")
        enabled = bool(section.get("enabled", True))
        # Effective enabled accounting for emergency env switch.
        enabled_effective = _effective_enabled(enabled)
        profile, form_errors = _parse_profile_form(
            form, name=raw_name or "new", existing=None, enabled_effective=enabled_effective
        )
        errors.extend(form_errors)
        if errors:
            return _render(
                request,
                error="；".join(errors),
                form_values={"name": raw_name, **_form_values(form)},
                status_code=400,
            )
        profiles[raw_name] = profile
        section["profiles"] = profiles
        _new_ai, err = _persist_and_apply(request, section)
        if err:
            return _render(request, error=err, status_code=400)
        return _redirect(notice=f"已创建 profile {raw_name} 并热生效")

    @router.post("/settings/models/profiles/{name}")
    async def settings_models_edit_profile(request: Request, name: str) -> Response:
        _require_admin(request)
        state = request.app.state.tc
        section = _state_section(request)
        profiles = dict(section.get("profiles") or {})
        resolved = state.config.ai.resolved_profiles()
        if name not in resolved and name not in profiles:
            raise NotFoundError(f"未找到 profile: {name}", code="profile_not_found")
        form = await request.form()
        errors: list[str] = []
        existing = resolved.get(name)
        enabled = bool(section.get("enabled", True))
        enabled_effective = _effective_enabled(enabled)
        profile, form_errors = _parse_profile_form(
            form, name=name, existing=existing, enabled_effective=enabled_effective
        )
        errors.extend(form_errors)
        if errors:
            return _render(
                request,
                error="；".join(errors),
                editing=name,
                form_values=_form_values(form),
                status_code=400,
            )
        if name == "default":
            # The default profile is the legacy [ai] section: update top-level
            # fields (and keep the profiles snapshot in sync).
            for key in (
                "provider",
                "base_url",
                "model",
                "api_key_env",
                "timeout_seconds",
                "max_input_chars",
                "max_output_tokens",
                "temperature",
                "max_retries",
            ):
                section[key] = profile[key]
        profiles[name] = profile
        section["profiles"] = profiles
        _new_ai, err = _persist_and_apply(request, section)
        if err:
            return _render(request, error=err, editing=name, status_code=400)
        return _redirect(notice=f"已保存 profile {name} 并热生效")

    @router.post("/settings/models/profiles/{name}/delete")
    async def settings_models_delete_profile(request: Request, name: str) -> Response:
        _require_admin(request)
        section = _state_section(request)
        profiles = dict(section.get("profiles") or {})
        if name == "default":
            return _render(request, error="内置 default profile 不可删除", status_code=400)
        if name not in profiles:
            raise NotFoundError(f"未找到 profile: {name}", code="profile_not_found")
        if name == section.get("default_profile"):
            return _render(
                request,
                error=f"profile {name} 是当前默认 profile，请先切换默认 profile 再删除",
                status_code=400,
            )
        profiles.pop(name)
        section["profiles"] = profiles
        _new_ai, err = _persist_and_apply(request, section)
        if err:
            return _render(request, error=err, status_code=400)
        return _redirect(notice=f"已删除 profile {name} 并热生效")

    @router.post("/settings/models/default")
    async def settings_models_set_default(request: Request) -> Response:
        _require_admin(request)
        form = await request.form()
        name = _form_text(form, "name").strip()
        section = _state_section(request)
        resolved_names = set((section.get("profiles") or {}).keys()) | {"default"}
        if not name or name not in resolved_names:
            return _render(
                request,
                error=f"default_profile 指向未知 profile: {name or '（空）'}",
                status_code=400,
            )
        section["default_profile"] = name
        _new_ai, err = _persist_and_apply(request, section)
        if err:
            return _render(request, error=err, status_code=400)
        return _redirect(notice=f"已将默认 profile 设为 {name} 并热生效")

    return router


def _form_values(form: Any) -> dict[str, Any]:
    keys = (
        "name",
        "provider",
        "base_url",
        "model",
        "api_key_env",
        "timeout_seconds",
        "max_input_chars",
        "max_output_tokens",
        "temperature",
        "max_retries",
        "input_cost_per_1k",
        "output_cost_per_1k",
        "budget_usd",
    )
    return {key: _form_text(form, key) for key in keys}
