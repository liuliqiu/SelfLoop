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
    status: str  # ok | error | confirmation_required | confirmation_denied | invalid_args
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
    ) -> None:
        entry: dict[str, Any] = {
            "tool": tool.name,
            "permission": tool.permission,
            "status": status,
            "ok": ok,
            "confirmed": confirmed,
            "error": error,
            "owner_id": owner_id,
            "actor_id": actor_id,
            "source": tool.source,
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
    ) -> ToolCallResult:
        import time

        started = time.monotonic()
        args_dict = dict(args or {})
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
        try:
            kwargs = dict(args_dict)
            if context:
                try:
                    parameter_names = set(inspect.signature(tool.handler).parameters)
                except (TypeError, ValueError):
                    parameter_names = set()
                if "_context" in parameter_names:
                    kwargs["_context"] = context
            result = tool.handler(**kwargs)
            if inspect.isawaitable(result):
                result = await result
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
