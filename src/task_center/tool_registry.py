"""Tool Registry: schema-validated AI tools with read/write permissions.

Design rules from planning §6:

* Tools declare ``name``, ``description``, JSON ``schema``, ``handler``,
  ``permission`` (``read`` | ``write``) and ``requires_confirmation`` (writes
  default to requiring confirmation; reads default to not).
* Every call validates arguments against the schema before running.
* Write tools only run through an approval callback; if no callback is
  supplied, or it declines, the call is refused and audited.
* Handlers are service-layer callables (never SQL).  Kernel audit records are
  emitted to ``ToolRegistry.audit`` and to an optional audit sink.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from task_center.ai_schema import validate_json_schema

PERMISSION_READ = "read"
PERMISSION_WRITE = "write"
PERMISSIONS = (PERMISSION_READ, PERMISSION_WRITE)

ConfirmationCallback = Callable[[str, dict[str, Any]], Any]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[..., Any]
    permission: str = PERMISSION_READ
    requires_confirmation: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    source: str = "kernel"

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("tool name 不能为空")
        if self.permission not in PERMISSIONS:
            raise ValueError(f"无效 tool 权限: {self.permission!r}")

    def to_schema_dict(self) -> dict[str, Any]:
        """OpenAI-style function schema for the model."""

        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.schema,
            "permission": self.permission,
            "requires_confirmation": self.requires_confirmation,
        }


@dataclass
class ToolCallResult:
    ok: bool
    tool: str
    status: str  # ok | error | timeout | cancelled | confirmation_* | invalid_args
    result: Any = None
    error: str = ""
    permission: str = PERMISSION_READ
    confirmed: bool | None = None
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tool": self.tool,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "permission": self.permission,
            "confirmed": self.confirmed,
            "duration_ms": self.duration_ms,
        }


class ToolRegistry:
    """Registry + executor for AI tools (kernel-owned + plugin contributions)."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self._audit: list[dict[str, Any]] = []
        self._audit_sink: Callable[[dict[str, Any]], None] | None = None

    # -- registration --------------------------------------------------
    def register(self, tool: ToolDefinition, *, overwrite: bool = False) -> ToolDefinition:
        name = tool.name.strip()
        if name in self._tools and not overwrite:
            raise ValueError(f"tool 已注册: {name}")
        self._tools[name] = tool
        return tool

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def register_tool(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        handler: Callable[..., Any],
        *,
        permission: str = PERMISSION_READ,
        requires_confirmation: bool | None = None,
        metadata: dict[str, Any] | None = None,
        source: str = "kernel",
        overwrite: bool = False,
    ) -> ToolDefinition:
        confirm = (
            requires_confirmation
            if requires_confirmation is not None
            else permission == PERMISSION_WRITE
        )
        tool = ToolDefinition(
            name=name,
            description=description,
            schema=schema,
            handler=handler,
            permission=permission,
            requires_confirmation=confirm,
            metadata=dict(metadata or {}),
            source=source,
        )
        return self.register(tool, overwrite=overwrite)

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def require(self, name: str) -> ToolDefinition:
        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(f"未知 tool: {name}")
        return tool

    def list(self) -> builtins.list[ToolDefinition]:
        return [self._tools[name] for name in sorted(self._tools)]

    def names(self) -> builtins.list[str]:
        return sorted(self._tools)

    def schemas(self, names: builtins.list[str] | None = None) -> builtins.list[dict[str, Any]]:
        if names is None:
            return [tool.to_schema_dict() for tool in self.list()]
        result: builtins.list[dict[str, Any]] = []
        for name in names:
            tool = self._tools.get(name)
            if tool is not None:
                result.append(tool.to_schema_dict())
        return result

    def clear(self) -> None:
        self._tools.clear()

    # -- audit ---------------------------------------------------------
    def set_audit_sink(self, sink: Callable[[dict[str, Any]], None] | None) -> None:
        self._audit_sink = sink

    def audit(self) -> builtins.list[dict[str, Any]]:
        return [dict(item) for item in self._audit]

    def clear_audit(self) -> None:
        self._audit.clear()

    def _record(
        self,
        tool: ToolDefinition,
        args: dict[str, Any],
        *,
        status: str,
        ok: bool,
        confirmed: bool | None,
        error: str,
        actor_id: str | None,
        owner_id: str | None,
        duration_ms: int,
        trigger: str = "direct",
        invocation_id: str | None = None,
        conversation_id: str | None = None,
        error_kind: str = "",
    ) -> None:
        if not error_kind:
            if status == "error":
                error_kind = "unknown_tool" if "未知 tool" in error else "tool_error"
            elif status != "ok":
                error_kind = status
        entry: dict[str, Any] = {
            "tool": tool.name,
            "permission": tool.permission,
            "status": status,
            "ok": ok,
            "confirmed": confirmed,
            "error": error,
            "error_kind": error_kind,
            "owner_id": owner_id,
            "actor_id": actor_id,
            "source": tool.source,
            "trigger": trigger,
            "invocation_id": invocation_id,
            "conversation_id": conversation_id,
            "duration_ms": duration_ms,
            "args_keys": sorted(args),
        }
        self._audit.append(entry)
        if self._audit_sink is not None:
            with contextlib.suppress(Exception):  # audit sink must not break tool calls
                self._audit_sink(entry)

    # -- execution -----------------------------------------------------
    async def execute(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        confirm: ConfirmationCallback | None = None,
        owner_id: str | None = None,
        actor_id: str | None = None,
        context: dict[str, Any] | None = None,
        invocation_id: str | None = None,
        conversation_id: str | None = None,
        trigger: str = "direct",
        timeout_seconds: float | None = None,
    ) -> ToolCallResult:
        import time

        started = time.monotonic()
        args_dict = dict(args or {})
        assoc: dict[str, Any] = {
            "trigger": trigger,
            "invocation_id": invocation_id,
            "conversation_id": conversation_id,
        }
        tool = self._tools.get(name)
        if tool is None:
            self._record(
                ToolDefinition(name=name, description="", schema={}, handler=lambda: None),
                args_dict,
                status="error",
                ok=False,
                confirmed=None,
                error="未知 tool",
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=0,
                **assoc,
            )
            return ToolCallResult(ok=False, tool=name, status="error", error=f"未知 tool: {name}")
        errors = validate_json_schema(args_dict, tool.schema)
        if errors:
            duration = int((time.monotonic() - started) * 1000)
            self._record(
                tool,
                args_dict,
                status="invalid_args",
                ok=False,
                confirmed=None,
                error="; ".join(errors),
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=duration,
                **assoc,
            )
            return ToolCallResult(
                ok=False,
                tool=name,
                status="invalid_args",
                error="; ".join(errors),
                permission=tool.permission,
                duration_ms=duration,
            )
        confirmed: bool | None = None
        if tool.permission == PERMISSION_WRITE and tool.requires_confirmation:
            if confirm is None:
                duration = int((time.monotonic() - started) * 1000)
                self._record(
                    tool,
                    args_dict,
                    status="confirmation_required",
                    ok=False,
                    confirmed=False,
                    error="写工具需要用户确认",
                    actor_id=actor_id,
                    owner_id=owner_id,
                    duration_ms=duration,
                    **assoc,
                )
                return ToolCallResult(
                    ok=False,
                    tool=name,
                    status="confirmation_required",
                    error="写工具需要用户确认",
                    permission=tool.permission,
                    confirmed=False,
                    duration_ms=duration,
                )
            try:
                decision = confirm(name, args_dict)
                if inspect.isawaitable(decision):
                    decision = await decision
                approved = bool(decision)
            except Exception as exc:
                approved = False
                confirmation_error = f"确认回调失败: {type(exc).__name__}: {exc}"
            else:
                confirmation_error = ""
            confirmed = approved
            if not approved:
                duration = int((time.monotonic() - started) * 1000)
                message = confirmation_error or "用户拒绝执行写工具"
                self._record(
                    tool,
                    args_dict,
                    status="confirmation_denied",
                    ok=False,
                    confirmed=False,
                    error=message,
                    actor_id=actor_id,
                    owner_id=owner_id,
                    duration_ms=duration,
                    **assoc,
                )
                return ToolCallResult(
                    ok=False,
                    tool=name,
                    status="confirmation_denied",
                    error=message,
                    permission=tool.permission,
                    confirmed=False,
                    duration_ms=duration,
                )
        kwargs = dict(args_dict)
        if context:
            try:
                parameter_names = set(inspect.signature(tool.handler).parameters)
            except (TypeError, ValueError):
                parameter_names = set()
            if "_context" in parameter_names:
                kwargs["_context"] = context

        async def _invoke() -> Any:
            if inspect.iscoroutinefunction(tool.handler):
                return await tool.handler(**kwargs)
            # Sync handlers may block: run them in a worker thread so the event
            # loop stays responsive and ``wait_for`` can cancel the wait.
            outcome = await asyncio.to_thread(tool.handler, **kwargs)
            if inspect.isawaitable(outcome):
                outcome = await outcome
            return outcome

        if timeout_seconds is not None and timeout_seconds <= 0:
            duration = int((time.monotonic() - started) * 1000)
            message = "工具执行超时（剩余预算不足）"
            self._record(
                tool,
                args_dict,
                status="timeout",
                ok=False,
                confirmed=confirmed,
                error=message,
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=duration,
                error_kind="timeout",
                **assoc,
            )
            return ToolCallResult(
                ok=False,
                tool=name,
                status="timeout",
                error=message,
                permission=tool.permission,
                confirmed=confirmed,
                duration_ms=duration,
            )
        try:
            if timeout_seconds is None:
                result = await _invoke()
            else:
                result = await asyncio.wait_for(_invoke(), timeout=timeout_seconds)
        except TimeoutError:
            duration = int((time.monotonic() - started) * 1000)
            message = f"工具执行超时（{timeout_seconds}s）"
            self._record(
                tool,
                args_dict,
                status="timeout",
                ok=False,
                confirmed=confirmed,
                error=message,
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=duration,
                error_kind="timeout",
                **assoc,
            )
            return ToolCallResult(
                ok=False,
                tool=name,
                status="timeout",
                error=message,
                permission=tool.permission,
                confirmed=confirmed,
                duration_ms=duration,
            )
        except asyncio.CancelledError:
            duration = int((time.monotonic() - started) * 1000)
            self._record(
                tool,
                args_dict,
                status="cancelled",
                ok=False,
                confirmed=confirmed,
                error="工具执行已取消",
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=duration,
                error_kind="cancelled",
                **assoc,
            )
            raise
        except Exception as exc:
            duration = int((time.monotonic() - started) * 1000)
            message = f"{type(exc).__name__}: {exc}"
            self._record(
                tool,
                args_dict,
                status="error",
                ok=False,
                confirmed=confirmed,
                error=message,
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=duration,
                **assoc,
            )
            return ToolCallResult(
                ok=False,
                tool=name,
                status="error",
                error=message,
                permission=tool.permission,
                confirmed=confirmed,
                duration_ms=duration,
            )
        duration = int((time.monotonic() - started) * 1000)
        self._record(
            tool,
            args_dict,
            status="ok",
            ok=True,
            confirmed=confirmed,
            error="",
            actor_id=actor_id,
            owner_id=owner_id,
            duration_ms=duration,
            **assoc,
        )
        return ToolCallResult(
            ok=True,
            tool=name,
            status="ok",
            result=result,
            permission=tool.permission,
            confirmed=confirmed,
            duration_ms=duration,
        )


BUILTIN_READ_TOOLS = (
    "list_periods",
    "get_review",
    "get_captures",
    "list_requests",
    "list_deliveries",
    "get_recent_runs",
    "get_run_summary",
    "get_ai_status",
    "list_plugins",
)
BUILTIN_WRITE_TOOLS = (
    "create_capture",
    "update_review_intent",
    "create_plan_item",
)

_REGISTRY: ToolRegistry | None = None
_BUILTINS_REGISTERED = False


def _register_builtin_tools(registry: ToolRegistry) -> None:
    """Register minimal read-only kernel tools backed by public services."""

    async def _list_periods(
        kind: str | None = None,
        status: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import periods as periods_service

        context = _context or {}
        db = context.get("db")
        if db is None:
            return {"error": "数据库上下文不可用"}
        rows = await periods_service.list_periods(
            db,
            actor=context.get("actor"),
            owner_id=context.get("owner_id"),
            kind=kind,
            status=status,
        )
        return {"periods": rows}

    async def _get_review(
        review_id: str,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import reviews as reviews_service

        context = _context or {}
        db = context.get("db")
        if db is None:
            return {"error": "数据库上下文不可用"}
        return await reviews_service.get_review(
            db,
            review_id,
            actor=context.get("actor"),
            owner_id=context.get("owner_id"),
        )

    async def _get_captures(
        status: str | None = None,
        limit: int = 20,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import captures as captures_service

        context = _context or {}
        db = context.get("db")
        if db is None:
            return {"error": "数据库上下文不可用"}
        rows = await captures_service.list_captures(
            db,
            actor=context.get("actor"),
            owner_id=context.get("owner_id"),
            status=status,
            limit=limit,
        )
        return {"captures": rows}

    async def _context_parts(
        _context: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], Any, Any, str]:
        from task_center.services import access

        context = _context or {}
        db = context.get("db")
        if db is None:
            raise RuntimeError("数据库上下文不可用")
        acting = await access.resolve_actor(db, context.get("actor"))
        target = str(context.get("owner_id") or acting.id)
        return context, db, acting, target

    async def _list_requests(
        limit: int = 20,
        box: str = "all",
        status: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import access
        from task_center.services import requests as requests_service

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_view(db, acting, target)
        rows = await requests_service.list_requests(db, actor=acting, box=box, status=status)
        scoped = [
            row
            for row in rows
            if row.get("from_user_id") == target or row.get("to_user_id") == target
        ]
        return {"requests": scoped[:limit], "total": len(scoped)}

    async def _list_deliveries(
        limit: int = 20,
        box: str = "all",
        kind: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import access
        from task_center.services import delivery as delivery_service

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_view(db, acting, target)
        deliveries = await delivery_service.list_deliveries(
            db, acting, box=box, owner_id=target, kind=kind
        )
        copies = await delivery_service.list_copies(db, acting, owner_id=target, kind=kind)
        return {"deliveries": deliveries[:limit], "copies": copies[:limit]}

    async def _get_recent_runs(
        limit: int = 10,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import access
        from task_center.services import runs as runs_service

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_view(db, acting, target)
        data = await runs_service.list_runs(db, limit=limit, actor=acting, owner_ids=[target])
        return {"runs": data["items"], "total": data["total"]}

    async def _get_run_summary(
        run_id: str,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.errors import NotFoundError
        from task_center.services import access
        from task_center.services import runs as runs_service
        from task_center.services.common import run_dict

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_view(db, acting, target)
        run = await runs_service.get_run(db, run_id, actor=acting)
        if run.owner_id != target:
            raise NotFoundError("运行不存在", details={"run_id": run_id})
        data = run_dict(run)
        keys = (
            "id",
            "owner_id",
            "script_name",
            "task_name",
            "status",
            "created_at",
            "started_at",
            "finished_at",
            "duration_ms",
            "exit_code",
            "error_type",
            "error_message",
            "summary",
            "summary_text",
            "command_preview",
            "requested_from",
        )
        return {key: data.get(key) for key in keys}

    async def _get_ai_status(_context: dict[str, Any] | None = None) -> Any:
        from task_center.ai_gateway import AIGateway
        from task_center.config import AiConfig, Config

        context = _context or {}
        raw_config = context.get("config") or context.get("ai_config")
        if raw_config is None:
            raise RuntimeError("AI 配置上下文不可用")
        ai_config = raw_config.ai if isinstance(raw_config, Config) else raw_config
        if not isinstance(ai_config, AiConfig):
            raise RuntimeError("AI 配置上下文无效")
        status = AIGateway(ai_config).status()
        profiles = [
            {
                "name": item.get("name"),
                "provider": item.get("provider"),
                "model": item.get("model"),
                "key_available": item.get("key_available"),
                "timeout_seconds": item.get("timeout_seconds"),
                "max_output_tokens": item.get("max_output_tokens"),
                "budget_usd": item.get("budget_usd"),
            }
            for item in status.get("profiles", [])
        ]
        return {
            "enabled": status.get("enabled"),
            "state": status.get("state"),
            "default_profile": status.get("default_profile"),
            "key_available": status.get("key_available"),
            "budget_usd": status.get("budget_usd"),
            "rate_limit_per_minute": status.get("rate_limit_per_minute"),
            "profiles": profiles,
        }

    async def _list_plugins(_context: dict[str, Any] | None = None) -> Any:
        context = _context or {}
        registry_obj = context.get("plugin_registry") or context.get("plugins")
        if isinstance(registry_obj, dict) and callable(registry_obj.get("list")):
            registry_obj = type("_Plugins", (), {"list": staticmethod(registry_obj["list"])})()
        if registry_obj is None:
            raw_config = context.get("config")
            if raw_config is not None:
                from task_center.plugins import PluginRegistry

                registry_obj = PluginRegistry.from_config(raw_config)
                registry_obj.discover()
        items: list[dict[str, Any]] = []
        if registry_obj is not None:
            for record in registry_obj.list():
                if isinstance(record, dict):
                    data: dict[str, Any] = dict(record)
                elif hasattr(record, "to_dict"):
                    data = record.to_dict()
                else:
                    data = {
                        "id": getattr(record, "id", None),
                        "name": getattr(record, "name", None),
                        "version": getattr(record, "version", ""),
                        "status": getattr(record, "status", None),
                        "enabled": getattr(record, "enabled", False),
                        "loaded": getattr(record, "loaded", False),
                        "provides": getattr(record, "provides", []),
                        "consumes": getattr(record, "consumes", []),
                        "description": getattr(record, "description", ""),
                        "error": getattr(record, "error", None),
                    }
                items.append(
                    {
                        "id": data.get("id"),
                        "name": data.get("name"),
                        "version": data.get("version"),
                        "status": data.get("status"),
                        "enabled": data.get("enabled"),
                        "loaded": data.get("loaded"),
                        "provides": list(data.get("provides") or []),
                        "consumes": list(data.get("consumes") or []),
                        "description": data.get("description") or "",
                        "error": data.get("error"),
                    }
                )
        return {"plugins": items}

    async def _create_capture(
        title: str = "",
        body: str = "",
        link: str | None = None,
        source: str = "manual",
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import access
        from task_center.services import captures as captures_service

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_write(db, acting, target)
        return await captures_service.create_capture(
            db,
            title=title,
            body=body,
            link=link,
            source=source,
            actor=acting,
            owner_id=target,
        )

    async def _update_review_intent(
        intent: str,
        review_id: str | None = None,
        period_id: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import access
        from task_center.services import reviews as reviews_service

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_write(db, acting, target)
        if review_id:
            await reviews_service.get_review(db, review_id, actor=acting, owner_id=target)
            return await reviews_service.save_review(
                db,
                review_id,
                actor=acting,
                owner_id=target,
                fields={"intent": intent},
            )
        if period_id:
            review = await reviews_service.get_or_create_review(
                db, period_id, actor=acting, owner_id=target
            )
            return await reviews_service.save_review(
                db,
                str(review["id"]),
                actor=acting,
                owner_id=target,
                fields={"intent": intent},
            )
        raise ValueError("需要 review_id 或 period_id")

    async def _create_plan_item(
        title: str,
        detail: str = "",
        period_id: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import access
        from task_center.services import captures as captures_service

        _ctx, db, acting, target = await _context_parts(_context)
        await access.assert_can_write(db, acting, target)
        return await captures_service.create_plan_item(
            db,
            title=title,
            detail=detail,
            period_id=period_id,
            actor=acting,
            owner_id=target,
        )

    def _handler_kwargs(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Any]:
        return fn

    if registry.get("list_periods") is None:
        registry.register_tool(
            name="list_periods",
            description="列出当前 owner 的周期（可按 kind/status 过滤）；只读",
            schema={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["week", "month", "quarter", "year", "multi_year"],
                    },
                    "status": {"type": "string", "enum": ["open", "closed", "archived"]},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_periods),
            permission=PERMISSION_READ,
        )
    if registry.get("get_review") is None:
        registry.register_tool(
            name="get_review",
            description="按 review id 读取复盘；只读",
            schema={
                "type": "object",
                "properties": {"review_id": {"type": "string", "minLength": 1}},
                "required": ["review_id"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_review),
            permission=PERMISSION_READ,
        )
    if registry.get("get_captures") is None:
        registry.register_tool(
            name="get_captures",
            description="列出近期捕获（可按 status 过滤）；只读",
            schema={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["inbox", "linked", "archived"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_captures),
            permission=PERMISSION_READ,
        )
    if registry.get("list_requests") is None:
        registry.register_tool(
            name="list_requests",
            description="列出当前 owner 的智能体请求（可按 box/status 过滤）；只读",
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "box": {"type": "string", "enum": ["all", "sent", "received"]},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "running", "done", "failed"],
                    },
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_requests),
            permission=PERMISSION_READ,
        )
    if registry.get("list_deliveries") is None:
        registry.register_tool(
            name="list_deliveries",
            description="列出当前 owner 的投递记录与收到的副本概览；只读",
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "box": {"type": "string", "enum": ["all", "sent", "received"]},
                    "kind": {"type": "string"},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_deliveries),
            permission=PERMISSION_READ,
        )
    if registry.get("get_recent_runs") is None:
        registry.register_tool(
            name="get_recent_runs",
            description="列出当前 owner 最近的运行记录；只读",
            schema={
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_recent_runs),
            permission=PERMISSION_READ,
        )
    if registry.get("get_run_summary") is None:
        registry.register_tool(
            name="get_run_summary",
            description="按 run_id 读取当前 owner 的运行摘要；只读",
            schema={
                "type": "object",
                "properties": {"run_id": {"type": "string", "minLength": 1}},
                "required": ["run_id"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_run_summary),
            permission=PERMISSION_READ,
        )
    if registry.get("get_ai_status") is None:
        registry.register_tool(
            name="get_ai_status",
            description="读取当前 AI 状态摘要（enabled/state/profiles，不含密钥）；只读",
            schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_ai_status),
            permission=PERMISSION_READ,
        )
    if registry.get("list_plugins") is None:
        registry.register_tool(
            name="list_plugins",
            description="列出已发现插件的 id/name/status/loaded/provides/consumes 摘要；只读",
            schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_plugins),
            permission=PERMISSION_READ,
        )
    if registry.get("create_capture") is None:
        registry.register_tool(
            name="create_capture",
            description="创建一条捕获（收件箱）；写操作，需用户确认",
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "maxLength": 200},
                    "body": {"type": "string", "maxLength": 200000},
                    "link": {"type": "string", "maxLength": 4000},
                    "source": {
                        "type": "string",
                        "enum": [
                            "manual",
                            "link",
                            "text",
                            "file",
                            "run",
                            "upload",
                            "health",
                            "other",
                        ],
                    },
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_create_capture),
            permission=PERMISSION_WRITE,
            requires_confirmation=True,
        )
    if registry.get("update_review_intent") is None:
        registry.register_tool(
            name="update_review_intent",
            description="更新复盘 Intent 字段（不覆盖其他人工栏）；写操作，需用户确认",
            schema={
                "type": "object",
                "properties": {
                    "intent": {"type": "string", "maxLength": 4000},
                    "review_id": {"type": "string", "minLength": 1},
                    "period_id": {"type": "string", "minLength": 1},
                },
                "required": ["intent"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_update_review_intent),
            permission=PERMISSION_WRITE,
            requires_confirmation=True,
        )
    if registry.get("create_plan_item") is None:
        registry.register_tool(
            name="create_plan_item",
            description="创建一个计划项（可选关联周期）；写操作，需用户确认",
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "minLength": 1, "maxLength": 200},
                    "detail": {"type": "string", "maxLength": 20000},
                    "period_id": {"type": "string", "minLength": 1},
                },
                "required": ["title"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_create_plan_item),
            permission=PERMISSION_WRITE,
            requires_confirmation=True,
        )


def get_tool_registry() -> ToolRegistry:
    global _REGISTRY, _BUILTINS_REGISTERED
    if _REGISTRY is None:
        _REGISTRY = ToolRegistry()
    if not _BUILTINS_REGISTERED:
        _BUILTINS_REGISTERED = True
        _register_builtin_tools(_REGISTRY)
    return _REGISTRY


def register_tool(
    name: str,
    description: str,
    schema: dict[str, Any],
    handler: Callable[..., Any],
    *,
    permission: str = PERMISSION_READ,
    requires_confirmation: bool | None = None,
    metadata: dict[str, Any] | None = None,
    source: str = "kernel",
) -> ToolDefinition:
    return get_tool_registry().register_tool(
        name,
        description,
        schema,
        handler,
        permission=permission,
        requires_confirmation=requires_confirmation,
        metadata=metadata,
        source=source,
    )


def unregister_tool(name: str) -> bool:
    return get_tool_registry().unregister(name)


def reset_tool_registry() -> ToolRegistry:
    global _REGISTRY, _BUILTINS_REGISTERED
    _REGISTRY = ToolRegistry()
    _BUILTINS_REGISTERED = False
    return get_tool_registry()
