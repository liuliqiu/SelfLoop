"""Persistent AI tool-call audit (issue #23): unit tests with mock provider only."""

from __future__ import annotations

import json
from typing import Any

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway, list_ai_invocations
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.services import access, ai_tool_audit, auth, captures
from task_center.storage.db import Database
from task_center.tool_registry import (
    PERMISSION_READ,
    PERMISSION_WRITE,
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
async def actors(database):
    admin = await access.ensure_default_admin(database)
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    return admin, bob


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


def _provider(responses: list[Any]) -> MockProvider:
    return MockProvider(list(responses))


def _gateway(db, provider, *, registry=None) -> AIGateway:
    return AIGateway(
        _ai_config(),
        db=db,
        provider_factory=lambda profile: provider,
        tool_registry=registry,
    )


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


async def _tool_rows(database, actor, **kwargs):
    return await ai_tool_audit.list_tool_invocations(
        database, actor=actor, owner_id=actor.id, **kwargs
    )


async def test_per_tool_rows_shared_invocation_and_persist_across_sessions(
    database, config, actors
) -> None:
    admin, _bob = actors
    await captures.create_capture(database, title="secret body", body="private", actor=admin)
    registry = reset_tool_registry()

    def boom(**_kwargs: Any) -> Any:
        raise RuntimeError("boom-unique-error")

    registry.register_tool(
        name="boom_tool",
        description="raises",
        schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=boom,
        permission=PERMISSION_READ,
        source="kernel",
        overwrite=True,
    )
    provider = _provider(
        [
            _json(
                {
                    "tool_calls": [
                        {"name": "get_captures", "arguments": {"limit": 3}},
                        {"name": "boom_tool", "arguments": {}},
                        {"name": "list_periods", "arguments": {"kind": "bad-kind"}},
                        {"name": "create_capture", "arguments": {"title": "should not run"}},
                        {"name": "delete_everything", "arguments": {}},
                    ]
                }
            ),
            _json({"answer": "done"}),
        ]
    )
    gateway = _gateway(database, provider, registry=registry)
    from task_center.services import assistant

    result = await assistant.run_turn(database, config, admin, "查一下", gateway=gateway)
    assert result["ok"]

    # Two model calls -> two ai_invocations rows; all tool attempts in step 1
    # share that step's model invocation id.
    invocations = await list_ai_invocations(database, actor=admin, owner_id=admin.id)
    assert len(invocations) == 2
    invocation_ids = {row["id"] for row in invocations}
    final_invocation_id = result["message"]["ai_generated"]["invocation_id"]
    assert final_invocation_id in invocation_ids

    rows = await _tool_rows(database, admin)
    by_tool = {}
    for row in rows:
        by_tool.setdefault(row["tool"], []).append(row)
    assert len(rows) == 5
    assert by_tool["get_captures"][0]["status"] == "ok"
    assert by_tool["get_captures"][0]["ok"] is True
    assert by_tool["boom_tool"][0]["status"] == "error"
    assert "boom-unique-error" in by_tool["boom_tool"][0]["error"]
    assert by_tool["list_periods"][0]["status"] == "invalid_args"
    assert by_tool["create_capture"][0]["status"] == "rejected"
    assert by_tool["create_capture"][0]["error_kind"] == "write_not_allowed"
    assert by_tool["create_capture"][0]["permission"] == "write"
    assert by_tool["delete_everything"][0]["status"] == "rejected"
    assert by_tool["delete_everything"][0]["error_kind"] == "unknown_tool"

    # Every tool row is associated with the same model invocation and the
    # conversation, and carries metadata only (no args/result body copied).
    tool_invocation_ids = {row["invocation_id"] for row in rows}
    assert len(tool_invocation_ids) == 1
    step_invocation_id = next(iter(tool_invocation_ids))
    assert step_invocation_id in invocation_ids
    assert step_invocation_id != final_invocation_id
    for row in rows:
        assert row["owner_id"] == admin.id
        assert row["actor_id"] == admin.id
        assert row["invocation_id"] == step_invocation_id
        assert row["conversation_id"] == result["conversation"]["id"]
        assert row["source"] == "assistant"
        assert "duration_ms" in row and isinstance(row["duration_ms"], int)
        assert "secret body" not in json.dumps(row, ensure_ascii=False)
        assert "arguments" not in row
        assert "result" not in row

    # Persisted: a brand-new database session/handle still reads the rows.
    reopened = await Database.open(config)
    try:
        persisted = await _tool_rows(reopened, admin)
        assert len(persisted) == 5
        assert {row["id"] for row in persisted} == {row["id"] for row in rows}
        # Tool audit rows do not change ai_invocations model-call stats.
        invocations_after = await list_ai_invocations(reopened, actor=admin, owner_id=admin.id)
        assert len(invocations_after) == len(invocations) == 2
    finally:
        await reopened.close()


async def test_confirmation_required_and_gateway_records(database, actors) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    gateway = _gateway(database, _provider(["x"]), registry=registry)
    result = await gateway.execute_tool(
        "create_capture",
        {"title": "hello"},
        confirm=None,
        owner_id=admin.id,
        actor_id=admin.id,
        invocation_id="aiinv_external",
        conversation_id="conv_external",
        trigger="gateway",
    )
    assert result.status == "confirmation_required"
    rows = await _tool_rows(database, admin)
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "create_capture"
    assert row["status"] == "confirmation_required"
    assert row["confirmed"] is False
    assert row["permission"] == PERMISSION_WRITE
    assert row["source"] == "gateway"
    assert row["invocation_id"] == "aiinv_external"
    assert row["conversation_id"] == "conv_external"

    # Tool not in allow-list is also persistently recorded as rejected.
    blocked = await gateway.execute_tool(
        "create_capture",
        {"title": "hello"},
        confirm=lambda name, args: True,
        owner_id=admin.id,
        actor_id=admin.id,
        allowed_tools=["list_periods"],
        invocation_id="aiinv_external",
    )
    assert blocked.status == "error"
    rows = await _tool_rows(database, admin)
    rejected = [row for row in rows if row["status"] == "rejected"]
    assert len(rejected) == 1
    assert rejected[0]["error_kind"] == "tool_not_allowed"
    assert rejected[0]["invocation_id"] == "aiinv_external"
    assert await captures.list_captures(database, actor=admin) == []


async def test_pending_suggestion_is_not_a_successful_execution(database, config, actors) -> None:
    admin, _bob = actors
    provider = _provider(
        [
            _json(
                {
                    "answer": "建议如下",
                    "proposed_actions": [
                        {
                            "tool": "create_capture",
                            "arguments": {"title": "pending only"},
                            "summary": "创建捕获",
                        },
                        {
                            "tool": "drop_database",
                            "arguments": {},
                            "summary": "bad",
                        },
                        {
                            "tool": "create_capture",
                            "arguments": {"bogus": 1},
                            "summary": "bad args",
                        },
                    ],
                }
            )
        ]
    )
    gateway = _gateway(database, provider)
    from task_center.services import assistant

    result = await assistant.run_turn(database, config, admin, "给建议", gateway=gateway)
    assert result["ok"]
    assert result["pending_actions"]
    rows = await _tool_rows(database, admin)
    statuses = sorted(row["status"] for row in rows)
    assert statuses == ["invalid_args", "pending_suggestion", "rejected"]
    assert all(row["ok"] is False for row in rows)
    assert not any(row["status"] == "ok" for row in rows)
    assert await captures.list_captures(database, actor=admin) == []


async def test_adopt_action_is_recorded_and_owner_scoped(database, config, actors) -> None:
    admin, bob = actors
    provider = _provider(
        [
            _json(
                {
                    "answer": "建议创建",
                    "proposed_actions": [
                        {
                            "tool": "create_capture",
                            "arguments": {"title": "adopted title"},
                            "summary": "创建捕获",
                        }
                    ],
                }
            )
        ]
    )
    gateway = _gateway(database, provider)
    from task_center.services import assistant

    result = await assistant.run_turn(database, config, admin, "给建议", gateway=gateway)
    action = result["pending_actions"][0]
    adopted = await assistant.adopt_action(
        database, config, admin, result["conversation"]["id"], action["id"]
    )
    assert adopted["ok"]
    rows = await _tool_rows(database, admin)
    adopted_rows = [row for row in rows if row["source"] == "adopt"]
    assert len(adopted_rows) == 1
    assert adopted_rows[0]["status"] == "ok"
    assert adopted_rows[0]["ok"] is True
    assert adopted_rows[0]["confirmed"] is True
    assert adopted_rows[0]["conversation_id"] == result["conversation"]["id"]
    assert adopted_rows[0]["invocation_id"] == action["invocation_id"]

    # Owner isolation: Bob cannot list admin's tool audit rows.
    from task_center.errors import NotFoundError

    assert await _tool_rows(database, bob) == []
    with pytest.raises(NotFoundError):
        await ai_tool_audit.list_tool_invocations(database, actor=bob, owner_id=admin.id)
