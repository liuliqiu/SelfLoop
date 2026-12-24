"""Settings center "配置" tab: manifest-schema plugin config forms (admin only).

Renders key/value configuration forms from each plugin's
``[plugin.config_schema.<key>]`` declarations, validates submissions, persists
them to ``<data_dir>/plugins-state.json`` under ``configs`` and hot-applies the
new values to the running runtime (enabled plugins are reloaded; disabled
plugins are only re-configured).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import form_text as _form_text
from task_center.config import DEFAULT_CONFIG_NAME, read_plugin_configs
from task_center.errors import ForbiddenError, NotFoundError
from task_center.plugins import set_plugin_config

SETTINGS_CONFIG_HREF = "/settings/config"

_MAX_STRING_LEN = 4096
_MAX_TEXT_LEN = 20000
_TRUE_VALUES = {"true", "on", "1"}
_FALSE_VALUES = {"false", "off", "0", ""}


def _status_label(record: Any) -> str:
    if record.status == "error":
        return "加载错误"
    if record.loaded:
        return "已启用（已加载）"
    if record.status == "enabled":
        return "已启用（仅元数据）"
    if record.status == "disabled":
        return "已禁用"
    return str(record.status)


def _redirect(**params: Any) -> RedirectResponse:
    clean = {key: str(value) for key, value in params.items() if value not in (None, "")}
    suffix = "?" + urlencode(clean) if clean else ""
    return RedirectResponse(SETTINGS_CONFIG_HREF + suffix, status_code=303)


def _has_control_chars(value: str, *, allow_whitespace: bool) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127:
            if allow_whitespace and ch in "\n\r\t":
                continue
            return True
    return False


def validate_plugin_config(
    schema: Mapping[str, Any], form: Mapping[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Parse/validate submitted form values against a manifest config schema.

    Unknown form fields are ignored.  Returns ``(values, errors)``; when
    ``errors`` is non-empty ``values`` must not be persisted.
    """

    values: dict[str, Any] = {}
    errors: list[str] = []
    for key, spec in schema.items():
        field_type = str(spec.get("type", "string"))
        label = str(spec.get("label") or key)
        required = bool(spec.get("required", False))
        raw_present = key in form
        raw = form.get(key) if raw_present else None

        if field_type == "boolean":
            if raw is None or raw == "":
                values[key] = False
                continue
            if isinstance(raw, bool):
                values[key] = raw
                continue
            text = str(raw).strip().lower()
            if text in _TRUE_VALUES:
                values[key] = True
            elif text in _FALSE_VALUES:
                values[key] = False
            else:
                errors.append(f"{label}（{key}）: 布尔值无效（支持 true/false/on/off/1/0）")
            continue

        text = "" if raw is None else str(raw)
        if field_type == "text":
            stripped = text.strip()
            if not stripped:
                if required:
                    errors.append(f"{label}（{key}）: 必填，不能为空")
                    continue
                values[key] = ""
                continue
            if _has_control_chars(stripped, allow_whitespace=True):
                errors.append(f"{label}（{key}）: 不能包含控制字符")
                continue
            if len(stripped) > _MAX_TEXT_LEN:
                errors.append(f"{label}（{key}）: 长度不能超过 {_MAX_TEXT_LEN} 字符")
                continue
            values[key] = stripped
            continue

        if field_type in {"integer", "number"}:
            stripped = text.strip()
            if not stripped:
                if required:
                    errors.append(f"{label}（{key}）: 必填，不能为空")
                elif "default" in spec:
                    values[key] = spec["default"]
                continue
            if field_type == "integer":
                try:
                    values[key] = int(stripped)
                except ValueError:
                    errors.append(f"{label}（{key}）: 必须是整数")
                    continue
                continue
            try:
                number = float(stripped)
            except ValueError:
                errors.append(f"{label}（{key}）: 必须是数字")
                continue
            if not math.isfinite(number):
                errors.append(f"{label}（{key}）: 必须是有限数字")
                continue
            if number.is_integer() and "." not in stripped and "e" not in stripped.lower():
                values[key] = int(number)
            else:
                values[key] = number
            continue

        if field_type == "select":
            stripped = text.strip()
            options = [str(option) for option in spec.get("options", [])]
            if not stripped:
                if required:
                    errors.append(f"{label}（{key}）: 必填，请选择一个选项")
                elif "default" in spec:
                    values[key] = spec["default"]
                continue
            if stripped not in options:
                errors.append(f"{label}（{key}）: 无效选项（可选: {', '.join(options)}）")
                continue
            values[key] = stripped
            continue

        # string / path
        stripped = text.strip() if field_type == "path" else text
        if not stripped.strip():
            if required:
                errors.append(f"{label}（{key}）: 必填，不能为空")
                continue
            values[key] = ""
            continue
        if _has_control_chars(stripped, allow_whitespace=False):
            errors.append(f"{label}（{key}）: 不能包含控制字符")
            continue
        if len(stripped) > _MAX_STRING_LEN:
            errors.append(f"{label}（{key}）: 长度不能超过 {_MAX_STRING_LEN} 字符")
            continue
        values[key] = stripped
    return values, errors


def _display_value(field_type: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    def _require_admin(request: Request) -> Any:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return actor

    def _runtime(request: Request) -> Any:
        runtime = getattr(request.app.state, "plugin_runtime", None)
        if runtime is None:
            raise NotFoundError("插件运行时不可用", code="not_found")
        return runtime

    def _context(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        warn: str = "",
    ) -> dict[str, Any]:
        runtime = _runtime(request)
        config = runtime.config
        state_configs = read_plugin_configs(config.data_dir)
        focus = (request.query_params.get("plugin") or "").strip()
        cards: list[dict[str, Any]] = []
        for record in runtime.list():
            manifest = record.manifest
            if manifest is None or not manifest.config_schema:
                continue
            state_values = state_configs.get(record.id, {})
            effective = dict(config.plugins.configs.get(record.id, {}))
            effective.update(state_values)
            fields: list[dict[str, Any]] = []
            for key, spec in manifest.config_schema.items():
                field_type = str(spec.get("type", "string"))
                if key in state_values:
                    value = state_values[key]
                    source_label = "设置已保存"
                elif key in effective:
                    value = effective[key]
                    source_label = (
                        config.config_path.name
                        if config.config_path is not None
                        else DEFAULT_CONFIG_NAME
                    )
                elif "default" in spec:
                    value = spec["default"]
                    source_label = "默认值"
                else:
                    value = None
                    source_label = "未设置"
                effective_value = effective.get(key, spec.get("default"))
                fields.append(
                    {
                        "key": key,
                        "label": spec.get("label") or key,
                        "type": field_type,
                        "help": spec.get("help", ""),
                        "placeholder": spec.get("placeholder", ""),
                        "required": bool(spec.get("required", False)),
                        "restart_required": bool(spec.get("restart_required", False)),
                        "options": list(spec.get("options", [])),
                        "default": spec.get("default"),
                        "default_text": _display_value(field_type, spec.get("default")),
                        "value": value,
                        "value_text": _display_value(field_type, value),
                        "value_bool": bool(value) if field_type == "boolean" else False,
                        "source_label": source_label,
                        "effective_text": _display_value(field_type, effective_value),
                    }
                )
            cards.append(
                {
                    "id": record.id,
                    "name": manifest.name,
                    "description": manifest.description,
                    "source": record.source,
                    "path": record.path,
                    "status": record.status,
                    "status_label": _status_label(record),
                    "enabled": record.enabled,
                    "loaded": runtime.is_loaded(record.id) or record.loaded,
                    "error": record.error,
                    "fields": fields,
                    "focused": focus == record.id,
                }
            )
        if focus:
            cards.sort(key=lambda card: (not card["focused"], card["id"]))
        return {
            "config_cards": cards,
            "focus_plugin": focus,
            "error": error or request.query_params.get("error", ""),
            "notice": notice or request.query_params.get("notice", ""),
            "warn": warn or request.query_params.get("warn", ""),
        }

    def _render(
        request: Request,
        *,
        error: str = "",
        notice: str = "",
        warn: str = "",
        status_code: int = 200,
    ) -> Response:
        context = _context(request, error=error, notice=notice, warn=warn)
        return templates.TemplateResponse(
            request,
            "settings_config.html",
            build_context(
                request,
                "settings",
                active_settings_href=SETTINGS_CONFIG_HREF,
                **context,
            ),
            status_code=status_code,
        )

    @router.get("/settings/config")
    async def settings_config_page(request: Request) -> Response:
        _require_admin(request)
        return _render(request)

    @router.post("/settings/config/{plugin_id}")
    async def settings_config_submit(request: Request, plugin_id: str) -> Response:
        _require_admin(request)
        runtime = _runtime(request)
        record = runtime.get(plugin_id)
        if record is None or record.manifest is None:
            raise NotFoundError(f"未找到插件: {plugin_id}", code="plugin_not_found")
        schema = record.manifest.config_schema
        if not schema:
            raise NotFoundError(
                f"插件 {plugin_id} 未声明配置 schema", code="plugin_config_schema_missing"
            )
        form = await request.form()
        submitted = {key: _form_text(form, key) for key in schema}
        values, errors = validate_plugin_config(schema, submitted)
        if errors:
            message = "；".join(errors)
            return RedirectResponse(
                f"{SETTINGS_CONFIG_HREF}?plugin={quote(plugin_id)}&error={quote(message)}",
                status_code=303,
            )
        config = runtime.config
        set_plugin_config(config, plugin_id, values)
        updated = runtime.apply_plugin_config(plugin_id, values)
        if updated is not None and updated.status == "error":
            detail = updated.error or "插件加载失败"
            message = f"已保存插件 {plugin_id} 的配置，但插件重新加载失败: {detail}"
            return RedirectResponse(
                f"{SETTINGS_CONFIG_HREF}?plugin={quote(plugin_id)}&error={quote(message)}",
                status_code=303,
            )
        if updated is not None and updated.status == "disabled" and not updated.enabled:
            message = f"已保存插件 {plugin_id} 的配置（插件当前已禁用，启用后生效）"
            return RedirectResponse(
                f"{SETTINGS_CONFIG_HREF}?plugin={quote(plugin_id)}&notice={quote(message)}",
                status_code=303,
            )
        message = f"已保存并热应用插件 {plugin_id} 的配置"
        return RedirectResponse(
            f"{SETTINGS_CONFIG_HREF}?plugin={quote(plugin_id)}&notice={quote(message)}",
            status_code=303,
        )

    return router
