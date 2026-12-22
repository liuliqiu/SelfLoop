"""ToolRegistry: schema validation, permissions, write confirmation, audit."""

from __future__ import annotations

import pytest

from task_center.tool_registry import (
    PERMISSION_READ,
    PERMISSION_WRITE,
    ToolDefinition,
    ToolRegistry,
    reset_tool_registry,
)


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    calls: list[dict[str, object]] = []

    def read_handler(limit: int = 10) -> dict[str, object]:
        calls.append({"limit": limit})
        return {"items": [1, 2][:limit], "limit": limit}

    def write_handler(title: str) -> dict[str, object]:
        calls.append({"title": title})
        return {"created": title}

    registry.register_tool(
        "list_items",
        "list items",
        {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
            "additionalProperties": False,
        },
        read_handler,
        permission=PERMISSION_READ,
    )
    registry.register_tool(
        "create_item",
        "create item",
        {
            "type": "object",
            "properties": {"title": {"type": "string", "minLength": 1}},
            "required": ["title"],
            "additionalProperties": False,
        },
        write_handler,
        permission=PERMISSION_WRITE,
    )
    registry.calls = calls  # type: ignore[attr-defined]
    return registry


async def test_read_tool_validates_and_runs_with_audit() -> None:
    registry = _registry()
    result = await registry.execute("list_items", {"limit": 2}, owner_id="u1", actor_id="u1")
    assert result.ok and result.status == "ok"
    assert result.result == {"items": [1, 2], "limit": 2}
    assert result.permission == PERMISSION_READ
    audit = registry.audit()
    assert audit[-1]["tool"] == "list_items"
    assert audit[-1]["status"] == "ok"
    assert audit[-1]["owner_id"] == "u1"
    assert audit[-1]["permission"] == "read"


async def test_schema_validation_rejects_bad_args() -> None:
    registry = _registry()
    bad = await registry.execute("list_items", {"limit": 0})
    assert not bad.ok and bad.status == "invalid_args"
    assert "minimum" in bad.error or "不能小于" in bad.error
    extra = await registry.execute("list_items", {"bogus": 1})
    assert not extra.ok and extra.status == "invalid_args"
    missing = await registry.execute("create_item", {})
    assert not missing.ok and missing.status == "invalid_args"
    assert registry.audit()[-1]["status"] == "invalid_args"


async def test_write_tool_requires_confirmation_by_default() -> None:
    registry = _registry()
    tool = registry.require("create_item")
    assert tool.permission == PERMISSION_WRITE
    assert tool.requires_confirmation is True
    # No confirmation callback -> refused, handler not called.
    refused = await registry.execute("create_item", {"title": "hello"})
    assert not refused.ok and refused.status == "confirmation_required"
    assert refused.confirmed is False
    assert registry.calls == []


async def test_write_tool_confirmation_allow_and_deny() -> None:
    registry = _registry()

    def approve(name: str, args: dict[str, object]) -> bool:
        return name == "create_item" and args.get("title") == "ok"

    allowed = await registry.execute("create_item", {"title": "ok"}, confirm=approve)
    assert allowed.ok and allowed.confirmed is True
    assert allowed.result == {"created": "ok"}
    denied = await registry.execute("create_item", {"title": "no"}, confirm=approve)
    assert not denied.ok and denied.status == "confirmation_denied"
    assert denied.confirmed is False
    assert len(registry.calls) == 1
    statuses = [entry["status"] for entry in registry.audit()]
    assert statuses[-2:] == ["ok", "confirmation_denied"]


async def test_async_confirmation_callback_and_exception_isolation() -> None:
    registry = _registry()

    async def async_confirm(name: str, args: dict[str, object]) -> bool:
        return True

    ok = await registry.execute("create_item", {"title": "a"}, confirm=async_confirm)
    assert ok.ok

    def broken_confirm(name: str, args: dict[str, object]) -> bool:
        raise RuntimeError("boom")

    failed = await registry.execute("create_item", {"title": "b"}, confirm=broken_confirm)
    assert not failed.ok and failed.status == "confirmation_denied"
    assert "确认回调失败" in failed.error


async def test_handler_exception_returns_error_result() -> None:
    registry = ToolRegistry()

    def boom(x: int) -> None:
        raise ValueError("bad")

    registry.register_tool(
        "boom",
        "fails",
        {"type": "object", "properties": {"x": {"type": "integer"}}},
        boom,
    )
    result = await registry.execute("boom", {"x": 1})
    assert not result.ok and result.status == "error"
    assert "ValueError" in result.error


async def test_unknown_tool_is_audited_and_safe() -> None:
    registry = _registry()
    result = await registry.execute("missing_tool", {})
    assert not result.ok and result.status == "error"
    assert "未知 tool" in result.error
    assert registry.audit()[-1]["status"] == "error"


async def test_audit_sink_receives_entries_even_when_sink_fails() -> None:
    registry = _registry()
    seen: list[dict[str, object]] = []
    registry.set_audit_sink(seen.append)
    await registry.execute("list_items", {"limit": 1})
    assert seen and seen[0]["tool"] == "list_items"

    def broken_sink(entry: dict[str, object]) -> None:
        raise RuntimeError("sink down")

    registry.set_audit_sink(broken_sink)
    result = await registry.execute("list_items", {"limit": 1})
    assert result.ok  # audit sink failure never breaks tool calls


def test_registration_validation_and_schemas() -> None:
    registry = ToolRegistry()
    with pytest.raises(ValueError):
        registry.register(ToolDefinition(name="", description="", schema={}, handler=lambda: None))
    with pytest.raises(ValueError):
        ToolDefinition(
            name="x",
            description="",
            schema={},
            handler=lambda: None,
            permission="admin",
        )
    registry.register_tool(
        "read_one", "desc", {"type": "object"}, lambda: 1, permission=PERMISSION_READ
    )
    with pytest.raises(ValueError):
        registry.register_tool(
            "read_one", "desc", {"type": "object"}, lambda: 1, permission=PERMISSION_READ
        )
    schemas = registry.schemas()
    assert schemas[0]["name"] == "read_one"
    assert schemas[0]["permission"] == "read"
    assert schemas[0]["requires_confirmation"] is False
    assert registry.names() == ["read_one"]
    assert registry.unregister("read_one") is True
    assert registry.unregister("read_one") is False


async def test_context_injection_for_builtin_style_handler() -> None:
    registry = ToolRegistry()

    def handler(query: str = "", _context: dict[str, object] | None = None) -> dict[str, object]:
        return {"query": query, "owner": (_context or {}).get("owner_id")}

    registry.register_tool(
        "ctx_tool",
        "uses context",
        {"type": "object", "properties": {"query": {"type": "string"}}},
        handler,
    )
    result = await registry.execute(
        "ctx_tool", {"query": "hi"}, context={"owner_id": "u1"}, owner_id="u1"
    )
    assert result.ok
    assert result.result == {"query": "hi", "owner": "u1"}


async def test_builtin_read_tools_and_isolation() -> None:
    registry = reset_tool_registry()
    names = registry.names()
    assert {"list_periods", "get_review", "get_captures"} <= set(names)
    # Without a db context the builtin tool reports a structured error value.
    result = await registry.execute("list_periods", {})
    assert result.ok  # handler runs and returns {"error": ...} data
    assert isinstance(result.result, dict)
    assert "error" in result.result
    # Read tools need no confirmation.
    assert registry.require("list_periods").requires_confirmation is False
    assert registry.require("list_periods").permission == PERMISSION_READ
