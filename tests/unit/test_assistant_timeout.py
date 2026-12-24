"""Issue #24: the assistant turn timeout budget covers tool execution too.

All model responses are scripted via MockProvider / fake providers; tools are
fake local handlers.  No real AI provider is called.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.services import access, ai_tool_audit, assistant, captures
from task_center.storage.db import Database
from task_center.tool_registry import (
    PERMISSION_READ,
    ToolRegistry,
    get_tool_registry,
    reset_tool_registry,
)


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def admin(database):
    return await access.ensure_default_admin(database)


@pytest.fixture(autouse=True)
def _clean_tools():
    reset_tool_registry()
    yield
    reset_tool_registry()


def _ai_config(**overrides: Any) -> AiConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "provider": "mock",
        "model": "mock-model",
        "budget_usd": 10.0,
        "rate_limit_per_minute": 120,
    }
    values.update(overrides)
    return AiConfig(**values)


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def _gateway(db, responses: list[Any]) -> tuple[AIGateway, MockProvider]:
    provider = MockProvider(list(responses))
    gateway = AIGateway(
        _ai_config(),
        db=db,
        provider_factory=lambda profile: provider,
    )
    return gateway, provider


def _register_slow_read(name: str, *, delay: float = 1.0) -> None:
    async def handler(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        await asyncio.sleep(delay)
        return {"slow": True}

    get_tool_registry().register_tool(
        name,
        "slow read tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        handler,
        permission=PERMISSION_READ,
    )


async def _tool_audit(database, admin) -> list[dict[str, Any]]:
    return await ai_tool_audit.list_tool_invocations(database, actor=admin, owner_id=admin.id)


async def test_slow_tool_exceeds_turn_budget_and_is_cancelled(database, config, admin) -> None:
    _register_slow_read("slow_read", delay=1.0)
    gateway, provider = _gateway(
        database,
        responses=[
            _json({"tool_calls": [{"name": "slow_read", "arguments": {}}]}),
            _json({"answer": "never requested"}),
        ],
    )
    started = time.monotonic()
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "查慢工具",
        gateway=gateway,
        timeout_seconds=0.15,
    )
    elapsed = time.monotonic() - started
    # Returns near the deadline, clearly before the 1s tool would finish.
    assert elapsed < 0.7
    assert result["ok"] is False
    assert result["status"] == "timeout"
    assert result["error_kind"] == "timeout"
    assert "超时" in result["error"]
    assert "超时" in result["message"]["content"]
    # No further model step was started.
    assert len(provider.calls) == 1
    assert len(result["tools"]) == 1
    tool = result["tools"][0]
    assert tool["name"] == "slow_read"
    assert tool["ok"] is False
    assert tool["status"] != "ok"
    assert tool["status"] == "timeout"
    # Persisted tool audit matches the in-memory tool status (never ok).
    rows = await _tool_audit(database, admin)
    assert len(rows) == 1
    assert rows[0]["tool"] == "slow_read"
    assert rows[0]["status"] == "timeout"
    assert rows[0]["ok"] is False
    assert rows[0]["error_kind"] == "timeout"
    # Assistant message keeps the partial tool state persisted.
    stored_tools = result["conversation"]["messages"][-1]["tools"]
    assert stored_tools[0]["status"] == "timeout"


async def test_sync_blocking_tool_is_cancelled_without_blocking_loop(
    database, config, admin
) -> None:
    def blocking_handler(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        time.sleep(1.0)
        return {"slow": True}

    get_tool_registry().register_tool(
        "blocking_read",
        "sync slow read tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        blocking_handler,
        permission=PERMISSION_READ,
    )
    gateway, provider = _gateway(
        database,
        responses=[
            _json({"tool_calls": [{"name": "blocking_read", "arguments": {}}]}),
            _json({"answer": "never requested"}),
        ],
    )
    started = time.monotonic()
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "同步慢工具",
        gateway=gateway,
        timeout_seconds=0.15,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.7
    assert result["status"] == "timeout"
    assert result["tools"][0]["status"] == "timeout"
    assert result["tools"][0]["ok"] is False
    assert len(provider.calls) == 1
    rows = await _tool_audit(database, admin)
    assert [row["status"] for row in rows] == ["timeout"]


async def test_model_and_tools_share_one_absolute_deadline(database, config, admin) -> None:
    _register_slow_read("slow_read", delay=1.0)

    async def fast_handler(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        await asyncio.sleep(0.04)
        return {"fast": True}

    get_tool_registry().register_tool(
        "fast_read",
        "fast read tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        fast_handler,
        permission=PERMISSION_READ,
    )
    gateway, provider = _gateway(
        database,
        responses=[
            {
                "text": _json({"tool_calls": [{"name": "fast_read", "arguments": {}}]}),
                "delay": 0.05,
            },
            {
                "text": _json({"tool_calls": [{"name": "slow_read", "arguments": {}}]}),
                "delay": 0.05,
            },
            _json({"answer": "never requested"}),
        ],
    )
    started = time.monotonic()
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "多步",
        gateway=gateway,
        timeout_seconds=0.25,
    )
    elapsed = time.monotonic() - started
    # The completed fast call + model delays eat into the shared budget: the
    # slow tool cannot get its own fresh 0.25s, and the turn ends well before 1s.
    assert elapsed < 0.8
    assert result["status"] == "timeout"
    assert len(provider.calls) == 2
    by_name = {tool["name"]: tool for tool in result["tools"]}
    assert by_name["fast_read"]["status"] == "ok"
    assert by_name["fast_read"]["ok"] is True
    assert by_name["fast_read"]["result"] == {"fast": True}
    assert by_name["slow_read"]["status"] == "timeout"
    assert by_name["slow_read"]["ok"] is False
    rows = await _tool_audit(database, admin)
    statuses = {row["tool"]: row["status"] for row in rows}
    assert statuses == {"fast_read": "ok", "slow_read": "timeout"}


async def test_timeout_skips_remaining_tools_in_batch_and_next_steps(
    database, config, admin
) -> None:
    _register_slow_read("slow_read", delay=1.0)
    invoked: list[str] = []

    async def marker_handler(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        invoked.append("marker")
        return {"ok": True}

    get_tool_registry().register_tool(
        "marker_read",
        "marker read tool",
        {"type": "object", "properties": {}, "additionalProperties": False},
        marker_handler,
        permission=PERMISSION_READ,
    )
    gateway, provider = _gateway(
        database,
        responses=[
            _json(
                {
                    "tool_calls": [
                        {"name": "slow_read", "arguments": {}},
                        {"name": "marker_read", "arguments": {}},
                    ]
                }
            ),
            _json({"answer": "never requested"}),
        ],
    )
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "批量工具",
        gateway=gateway,
        timeout_seconds=0.15,
    )
    assert result["status"] == "timeout"
    assert invoked == []  # remaining tool in the batch was never started
    assert len(provider.calls) == 1
    statuses = [(tool["name"], tool["status"], tool["ok"]) for tool in result["tools"]]
    assert statuses == [
        ("slow_read", "timeout", False),
        ("marker_read", "cancelled", False),
    ]
    rows = await _tool_audit(database, admin)
    audit_statuses = {(row["tool"], row["status"], row["ok"]) for row in rows}
    assert audit_statuses == {
        ("slow_read", "timeout", False),
        ("marker_read", "cancelled", False),
    }
    assert all(row["ok"] is False for row in rows)


async def test_timeout_does_not_adopt_or_write_proposals(database, config, admin) -> None:
    _register_slow_read("slow_read", delay=1.0)
    gateway, provider = _gateway(
        database,
        responses=[
            _json(
                {
                    "tool_calls": [
                        {"name": "create_capture", "arguments": {"title": "不应写入"}},
                        {"name": "slow_read", "arguments": {}},
                    ]
                }
            ),
            _json(
                {
                    "answer": "建议创建捕获",
                    "proposed_actions": [
                        {
                            "tool": "create_capture",
                            "arguments": {"title": "超时后建议"},
                            "summary": "创建捕获",
                        }
                    ],
                }
            ),
        ],
    )
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "写操作超时",
        gateway=gateway,
        timeout_seconds=0.15,
    )
    assert result["status"] == "timeout"
    assert len(provider.calls) == 1  # second model response never requested
    assert result["pending_actions"] == []
    assert result["message"]["actions"] == []
    assert await captures.list_captures(database, actor=admin) == []
    statuses = {tool["name"]: tool["status"] for tool in result["tools"]}
    assert statuses["create_capture"] == "rejected"
    assert statuses["slow_read"] != "ok"
    rows = await _tool_audit(database, admin)
    assert all(row["ok"] is False for row in rows)
    assert not any(row["status"] in {"ok", "pending_suggestion"} for row in rows)


async def test_normal_speed_read_tools_unchanged_with_tool_timeout_wired(
    database, config, admin
) -> None:
    await captures.create_capture(database, title="正常", actor=admin)
    gateway, provider = _gateway(
        database,
        responses=[
            _json({"tool_calls": [{"name": "get_captures", "arguments": {"limit": 5}}]}),
            _json({"answer": "完成"}),
        ],
    )
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "查捕获",
        gateway=gateway,
        timeout_seconds=2.0,
    )
    assert result["ok"] and result["status"] == "ok"
    assert result["steps"] == 2
    assert len(provider.calls) == 2
    assert result["tools"][0]["status"] == "ok"
    assert result["tools"][0]["ok"] is True
    rows = await _tool_audit(database, admin)
    assert [row["status"] for row in rows] == ["ok"]


async def test_tool_registry_enforces_timeout_results_distinct(database, config, admin) -> None:
    registry = ToolRegistry()

    async def slow(_context: dict[str, Any] | None = None) -> dict[str, Any]:
        await asyncio.sleep(1.0)
        return {"slow": True}

    registry.register_tool(
        "slow",
        "slow",
        {"type": "object", "properties": {}, "additionalProperties": False},
        slow,
        permission=PERMISSION_READ,
    )
    started = time.monotonic()
    result = await registry.execute("slow", {}, owner_id=admin.id, timeout_seconds=0.1)
    assert time.monotonic() - started < 0.6
    assert result.ok is False
    assert result.status == "timeout"
    entry = registry.audit()[-1]
    assert entry["status"] == "timeout"
    assert entry["ok"] is False
    assert entry["error_kind"] == "timeout"
    # Non-positive remaining budget refuses to start at all.
    zero = await registry.execute("slow", {}, owner_id=admin.id, timeout_seconds=0.0)
    assert zero.status == "timeout"
    assert zero.ok is False
