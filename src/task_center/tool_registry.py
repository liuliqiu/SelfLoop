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
from task_center.services.redaction import redact_text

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

    def __post_init__(self) -> None:
        if isinstance(self.error, str):
            self.error = redact_text(self.error)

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
        safe_error = redact_text(error or "")
        entry: dict[str, Any] = {
            "tool": tool.name,
            "permission": tool.permission,
            "status": status,
            "ok": ok,
            "confirmed": confirmed,
            "error": safe_error,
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
            from task_center.errors import ValidationError

            duration = int((time.monotonic() - started) * 1000)
            message = f"{type(exc).__name__}: {exc}"
            if isinstance(exc, ValidationError):
                # Domain-level argument/range validation -> structured invalid_args.
                status = "invalid_args"
                error_kind = str(exc.code or "invalid_args")
            else:
                status = "error"
                error_kind = ""
            self._record(
                tool,
                args_dict,
                status=status,
                ok=False,
                confirmed=confirmed,
                error=message,
                error_kind=error_kind,
                actor_id=actor_id,
                owner_id=owner_id,
                duration_ms=duration,
                **assoc,
            )
            return ToolCallResult(
                ok=False,
                tool=name,
                status=status,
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
    "get_activity_overview",
    "list_cards",
    "get_card",
    "list_summaries",
    "get_summary",
    "list_files",
    "read_file",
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
        offset: int = 0,
        start_date: str | None = None,
        end_date: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_captures_read(
            _context,
            status=status,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
        )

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
        offset: int = 0,
        box: str = "all",
        status: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_requests_read(
            _context,
            box=box,
            status=status,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
        )

    async def _list_deliveries(
        limit: int = 20,
        offset: int = 0,
        box: str = "all",
        kind: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_deliveries_read(
            _context,
            box=box,
            kind=kind,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
        )

    async def _get_recent_runs(
        limit: int = 10,
        offset: int = 0,
        start_date: str | None = None,
        end_date: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_runs_read(
            _context,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
        )

    async def _get_activity_overview(
        start_date: str | None = None,
        end_date: str | None = None,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.activity_overview_read(
            _context, start_date=start_date, end_date=end_date
        )

    async def _list_cards(
        start_date: str | None = None,
        end_date: str | None = None,
        tag: str | None = None,
        limit: int = 20,
        offset: int = 0,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_cards_read(
            _context,
            start_date=start_date,
            end_date=end_date,
            tag=tag,
            limit=limit,
            offset=offset,
        )

    async def _get_card(
        card_id: str,
        offset: int = 0,
        limit: int = 6000,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.get_card_read(
            _context, card_id=card_id, offset=offset, limit=limit
        )

    async def _list_summaries(
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 20,
        offset: int = 0,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_summaries_read(
            _context,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
        )

    async def _get_summary(
        summary_id: str,
        offset: int = 0,
        limit: int = 6000,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.get_summary_read(
            _context, summary_id=summary_id, offset=offset, limit=limit
        )

    async def _list_files(
        search: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        suffix: str | None = None,
        limit: int = 20,
        offset: int = 0,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.list_files_read(
            _context,
            search=search,
            start_date=start_date,
            end_date=end_date,
            suffix=suffix,
            limit=limit,
            offset=offset,
        )

    async def _read_file(
        path: str,
        offset: int = 0,
        limit: int = 4000,
        _context: dict[str, Any] | None = None,
    ) -> Any:
        from task_center.services import assistant_reads

        return await assistant_reads.read_file_read(_context, path=path, offset=offset, limit=limit)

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
        registry_obj: Any = None
        runtime_obj = context.get("plugin_runtime")
        if runtime_obj is not None:
            registry_obj = getattr(runtime_obj, "registry", None)
            if registry_obj is None and hasattr(runtime_obj, "list"):
                registry_obj = runtime_obj
        if registry_obj is None:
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
                        "requires": getattr(record, "requires", []),
                        "conflicts_with": getattr(record, "conflicts_with", []),
                        "conflict_reason": getattr(record, "conflict_reason", None),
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
                        "requires": list(data.get("requires") or []),
                        "conflicts_with": list(data.get("conflicts_with") or []),
                        "conflict_reason": data.get("conflict_reason"),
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
            review = await reviews_service.get_review_for_period(
                db, period_id, actor=acting, owner_id=target
            )
            if review is None:
                raise ValueError("该周期还没有静态总结")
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
            description=(
                "列出捕获（可按 status 过滤，可选 start_date/end_date 闭区间本地日期，"
                "按 occurred_at 筛选）；返回 items/total/returned/has_more；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["inbox", "linked", "archived"]},
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_captures),
            permission=PERMISSION_READ,
        )
    if registry.get("list_requests") is None:
        registry.register_tool(
            name="list_requests",
            description=(
                "列出当前 owner 的智能体请求（可按 box/status 与 start_date/end_date 过滤，"
                "按 created_at）；返回 items/total/returned/has_more；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                    "box": {"type": "string", "enum": ["all", "sent", "received"]},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "running", "done", "failed"],
                    },
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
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
            description=(
                "列出当前 owner 的投递记录与副本概览（可选 start_date/end_date 闭区间本地日期，"
                "按 created_at）；返回 items/total/returned/has_more；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                    "box": {"type": "string", "enum": ["all", "sent", "received"]},
                    "kind": {"type": "string"},
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_deliveries),
            permission=PERMISSION_READ,
        )
    if registry.get("get_recent_runs") is None:
        registry.register_tool(
            name="get_recent_runs",
            description=(
                "列出当前 owner 的运行记录（可选 start_date/end_date 闭区间本地日期，"
                "按 created_at）；返回 items/total/returned/has_more；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "offset": {"type": "integer", "minimum": 0},
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                },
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
    if registry.get("get_activity_overview") is None:
        registry.register_tool(
            name="get_activity_overview",
            description=(
                "一次聚合当前 owner 在日期范围内的周计划卡片、周总结/父子总结、捕获、运行、"
                "请求、交付、文件中心文件：返回时区/日期范围、各类别总数、最多 5 个代表项"
                "（ID/日期/短摘要/来源路由）、has_more/remaining；不返回正文/参数/文件内容；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_activity_overview),
            permission=PERMISSION_READ,
        )
    if registry.get("list_cards") is None:
        registry.register_tool(
            name="list_cards",
            description=(
                "列出当前 owner 的周计划卡片（按 entry_date，闭区间 start_date/end_date，"
                "可按 tag 过滤）；分页 limit/offset，返回 items/total/returned/has_more；"
                "仅摘要，完整正文用 get_card；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                    "tag": {"type": "string", "maxLength": 80},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_cards),
            permission=PERMISSION_READ,
        )
    if registry.get("get_card") is None:
        registry.register_tool(
            name="get_card",
            description=(
                "按 card_id 读取当前 owner 的周计划卡片元数据与正文（Markdown 字符区间 "
                "offset/limit，可续读）；owner 隔离；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "card_id": {"type": "string", "minLength": 1},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20000},
                },
                "required": ["card_id"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_card),
            permission=PERMISSION_READ,
        )
    if registry.get("list_summaries") is None:
        registry.register_tool(
            name="list_summaries",
            description=(
                "列出当前 owner 的周总结/父子总结（与 start_date/end_date 有交集即纳入）；"
                "分页 limit/offset，返回 items/total/returned/has_more；仅摘要；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_summaries),
            permission=PERMISSION_READ,
        )
    if registry.get("get_summary") is None:
        registry.register_tool(
            name="get_summary",
            description=(
                "按 summary_id 读取当前 owner 的总结正文与元数据（可读取子总结或父总结；"
                "字符区间 offset/limit 可续读）；owner 隔离；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "summary_id": {"type": "string", "minLength": 1},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20000},
                },
                "required": ["summary_id"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_get_summary),
            permission=PERMISSION_READ,
        )
    if registry.get("list_files") is None:
        registry.register_tool(
            name="list_files",
            description=(
                "列出当前用户可见的文件中心文件元数据（允许根内，按 mtime 可用 "
                "start_date/end_date 过滤，可按名称 search 与 suffix 过滤）；分页 limit/offset，"
                "返回 items/total/returned/has_more；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "search": {"type": "string", "maxLength": 200},
                    "start_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "起始本地日期 YYYY-MM-DD（含）",
                    },
                    "end_date": {
                        "type": "string",
                        "minLength": 10,
                        "maxLength": 10,
                        "description": "结束本地日期 YYYY-MM-DD（含）",
                    },
                    "suffix": {"type": "string", "maxLength": 20},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_list_files),
            permission=PERMISSION_READ,
        )
    if registry.get("read_file") is None:
        registry.register_tool(
            name="read_file",
            description=(
                "在文件中心允许根/扩展名/大小与 owner 范围内读取文本文件摘录"
                "（md/txt/json/csv/html/xml 等；支持 offset/limit 字符区间续读；"
                "PDF/二进制文档正文依赖 #25 阅读器能力，当前不支持）；只读"
            ),
            schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20000},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            handler=_handler_kwargs(_read_file),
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
