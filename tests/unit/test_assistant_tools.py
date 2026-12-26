"""Assistant tool extensions: registry, schema, owner isolation, write confirmation."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.config import AiConfig
from task_center.services import access, auth, captures, periods, reviews
from task_center.storage.db import Database
from task_center.tool_registry import (
    BUILTIN_READ_TOOLS,
    BUILTIN_WRITE_TOOLS,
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
def _clean_registry():
    registry = reset_tool_registry()
    yield registry
    reset_tool_registry()


def _ctx(database, actor, config, *, owner_id=None):
    return {
        "db": database,
        "actor": actor,
        "owner_id": owner_id or actor.id,
        "config": config,
        "ai_config": config.ai,
    }


def test_builtin_tools_registered_with_permissions_and_strict_schemas() -> None:
    registry = reset_tool_registry()
    names = set(registry.names())
    assert set(BUILTIN_READ_TOOLS) <= names
    assert set(BUILTIN_WRITE_TOOLS) <= names
    for name in BUILTIN_READ_TOOLS:
        tool = registry.require(name)
        assert tool.permission == PERMISSION_READ
        assert tool.requires_confirmation is False
        assert tool.source == "kernel"
    for name in BUILTIN_WRITE_TOOLS:
        tool = registry.require(name)
        assert tool.permission == PERMISSION_WRITE
        assert tool.requires_confirmation is True
        assert tool.source == "kernel"
    # Strict schemas: additionalProperties false everywhere.
    for name in [*BUILTIN_READ_TOOLS, *BUILTIN_WRITE_TOOLS]:
        schema = registry.require(name).schema
        assert schema.get("additionalProperties") is False, name
    assert registry.require("get_run_summary").schema["required"] == ["run_id"]
    assert registry.require("create_plan_item").schema["required"] == ["title"]
    assert registry.require("update_review_intent").schema["required"] == ["intent"]
    assert "required" not in registry.require("create_capture").schema


async def test_read_tools_owner_isolation(database, actors, config) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    week_admin = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    week_bob = await periods.ensure_period(database, "week", "2026-W51", actor=bob)
    await captures.create_capture(database, title="admin cap", actor=admin)
    await captures.create_capture(database, title="bob cap", actor=bob)

    # list_periods is scoped by context owner.
    admin_periods = await registry.execute(
        "list_periods", {}, context=_ctx(database, admin, config), owner_id=admin.id
    )
    assert admin_periods.ok
    assert [p["id"] for p in admin_periods.result["periods"]] == [week_admin["id"]]
    bob_periods = await registry.execute(
        "list_periods", {}, context=_ctx(database, bob, config), owner_id=bob.id
    )
    assert [p["id"] for p in bob_periods.result["periods"]] == [week_bob["id"]]
    # Bob requesting admin's owner_id via context is rejected (cannot view).
    cross = await registry.execute(
        "list_periods", {}, context=_ctx(database, bob, config, owner_id=admin.id)
    )
    assert not cross.ok and cross.status == "error"
    assert "NotFoundError" in cross.error

    admin_caps = await registry.execute(
        "get_captures", {"limit": 10}, context=_ctx(database, admin, config)
    )
    assert [c["title"] for c in admin_caps.result["captures"]] == ["admin cap"]
    bob_caps = await registry.execute(
        "get_captures", {"limit": 10}, context=_ctx(database, bob, config)
    )
    assert [c["title"] for c in bob_caps.result["captures"]] == ["bob cap"]

    # Reads still need db context: structured error, not crash.
    no_db = await registry.execute("list_requests", {})
    assert not no_db.ok and no_db.status == "error"
    assert "数据库上下文不可用" in no_db.error


async def test_new_read_tools_happy_paths(database, actors, config) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)
    # Requests: admin asks own agent.
    agent = await auth.create_user(
        database, name="admin-agent", user_type="agent", created_by=admin.id
    )
    from task_center.storage.models import AgentRequest

    async with database.write_lock, database.session() as session:
        stamp = "2026-12-20T00:00:00Z"
        session.add(
            AgentRequest(
                id="req_test1",
                from_user_id=admin.id,
                to_user_id=agent["id"],
                actor_id=admin.id,
                instruction="do something",
                attachments=[],
                status="pending",
                result_ref=None,
                message="",
                created_at=stamp,
                updated_at=stamp,
                finished_at=None,
            )
        )
        await session.commit()
    requests_result = await registry.execute("list_requests", {"limit": 5}, context=ctx)
    assert requests_result.ok
    assert [r["id"] for r in requests_result.result["requests"]] == ["req_test1"]
    assert requests_result.result["total"] == 1
    # Bob sees none of admin's requests.
    bob_requests = await registry.execute("list_requests", {}, context=_ctx(database, bob, config))
    assert bob_requests.result["requests"] == []

    deliveries = await registry.execute("list_deliveries", {"limit": 5}, context=ctx)
    assert deliveries.ok
    assert deliveries.result["deliveries"] == []
    assert deliveries.result["copies"] == []

    runs = await registry.execute("get_recent_runs", {"limit": 5}, context=ctx)
    assert runs.ok and runs.result["runs"] == [] and runs.result["total"] == 0

    missing_run = await registry.execute("get_run_summary", {"run_id": "r_missing"}, context=ctx)
    assert not missing_run.ok and missing_run.status == "error"
    assert "NotFoundError" in missing_run.error

    status = await registry.execute("get_ai_status", {}, context=ctx)
    assert status.ok
    assert status.result["enabled"] in {True, False}
    assert "profiles" in status.result
    serialized = json.dumps(status.result)
    assert "api_key" not in serialized
    assert "key_api" not in serialized

    plugins = await registry.execute("list_plugins", {}, context=ctx)
    assert plugins.ok
    assert isinstance(plugins.result["plugins"], list)


async def test_get_ai_status_and_list_plugins_with_mock_config(database, actors, config) -> None:
    _admin, _bob = actors
    registry = reset_tool_registry()
    ai_config = AiConfig(enabled=True, provider="mock", model="mock-model")
    status = await registry.execute("get_ai_status", {}, context={"ai_config": ai_config})
    assert status.ok
    assert status.result["state"] == "ready"
    assert status.result["default_profile"] == "default"
    assert any(profile["name"] == "default" for profile in status.result["profiles"])
    assert "base_url" not in json.dumps(status.result)

    fake_plugins = {
        "list": lambda: [
            {
                "id": "assistant",
                "name": "AI 助手",
                "version": "0.1.0",
                "status": "disabled",
                "enabled": False,
                "loaded": False,
                "provides": ["nav:assistant"],
                "consumes": [],
                "description": "",
                "error": None,
                "path": "/secret/plugins/assistant/plugin.toml",
            }
        ]
    }
    listed = await registry.execute("list_plugins", {}, context={"plugin_registry": fake_plugins})
    assert listed.ok
    plugin = listed.result["plugins"][0]
    assert plugin["id"] == "assistant"
    assert plugin["status"] == "disabled"
    assert plugin["provides"] == ["nav:assistant"]
    assert "path" not in plugin
    assert "/secret" not in json.dumps(listed.result)


async def test_write_tools_require_confirmation_and_validate(database, actors, config) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    ctx = _ctx(database, admin, config)

    # No confirmation -> refused, no data written.
    refused = await registry.execute(
        "create_capture", {"title": "from ai", "body": "x"}, context=ctx
    )
    assert not refused.ok and refused.status == "confirmation_required"
    assert await captures.list_captures(database, actor=admin) == []

    # Denied confirmation -> refused.
    denied = await registry.execute(
        "create_capture",
        {"title": "from ai"},
        confirm=lambda name, args: False,
        context=ctx,
    )
    assert not denied.ok and denied.status == "confirmation_denied"
    assert await captures.list_captures(database, actor=admin) == []

    # Invalid args rejected before confirmation.
    invalid = await registry.execute(
        "create_capture", {"title": "x", "bogus": 1}, confirm=lambda n, a: True, context=ctx
    )
    assert not invalid.ok and invalid.status == "invalid_args"
    invalid_plan = await registry.execute(
        "create_plan_item", {}, confirm=lambda n, a: True, context=ctx
    )
    assert not invalid_plan.ok and invalid_plan.status == "invalid_args"

    # Confirmed capture create succeeds and belongs to actor's space.
    created = await registry.execute(
        "create_capture",
        {"title": "from ai", "body": "captured", "source": "text"},
        confirm=lambda n, a: True,
        context=ctx,
    )
    assert created.ok and created.confirmed is True
    assert created.result["owner_id"] == admin.id
    rows = await captures.list_captures(database, actor=admin)
    assert [row["id"] for row in rows] == [created.result["id"]]
    assert await captures.list_captures(database, actor=bob) == []

    # Create plan item confirmed.
    plan = await registry.execute(
        "create_plan_item",
        {"title": "重点", "detail": "说明"},
        confirm=lambda n, a: True,
        context=ctx,
    )
    assert plan.ok
    assert plan.result["owner_id"] == admin.id
    assert plan.result["title"] == "重点"

    # Update review intent via review_id; other human fields untouched.
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    review = await reviews.save_summary(database, week["id"], "## 输出\n内容", actor=admin)
    await reviews.save_review(
        database,
        review["id"],
        fields={"output_text": "human output", "intent": "old intent"},
        actor=admin,
    )
    updated = await registry.execute(
        "update_review_intent",
        {"review_id": review["id"], "intent": "new intent"},
        confirm=lambda n, a: True,
        context=ctx,
    )
    assert updated.ok
    assert updated.result["intent"] == "new intent"
    assert updated.result["output_text"] == "human output"
    assert updated.result["input_summary"] == ""

    # Update via period_id creates/reuses review and sets intent.
    by_period = await registry.execute(
        "update_review_intent",
        {"period_id": week["id"], "intent": "via period"},
        confirm=lambda n, a: True,
        context=ctx,
    )
    assert by_period.ok and by_period.result["intent"] == "via period"
    assert by_period.result["output_text"] == "human output"

    # Bob cannot update admin's review, even with confirmation.
    cross = await registry.execute(
        "update_review_intent",
        {"review_id": review["id"], "intent": "hijack"},
        confirm=lambda n, a: True,
        context=_ctx(database, bob, config, owner_id=admin.id),
    )
    assert not cross.ok and cross.status == "error"
    still = await reviews.get_review(database, review["id"], actor=admin)
    assert still["intent"] == "via period"


async def test_write_tools_owner_isolation_on_cross_space(database, actors, config) -> None:
    admin, bob = actors
    registry = reset_tool_registry()
    # Bob cannot write into admin's space.
    cross = await registry.execute(
        "create_capture",
        {"title": "hijack"},
        confirm=lambda n, a: True,
        context=_ctx(database, bob, config, owner_id=admin.id),
    )
    assert not cross.ok and cross.status == "error"
    assert await captures.list_captures(database, actor=admin) == []
    # Missing db context yields a structured error, not a crash.
    no_db = await registry.execute("create_capture", {"title": "x"}, confirm=lambda n, a: True)
    assert not no_db.ok and no_db.status == "error"


async def test_tool_audit_owner_and_confirmation_flags(database, actors, config) -> None:
    admin, _bob = actors
    registry = reset_tool_registry()
    registry.clear_audit()
    result = await registry.execute(
        "create_capture",
        {"title": "audited"},
        confirm=lambda n, a: True,
        owner_id=admin.id,
        actor_id=admin.id,
        context=_ctx(database, admin, config),
    )
    assert result.ok
    entry = registry.audit()[-1]
    assert entry["tool"] == "create_capture"
    assert entry["permission"] == "write"
    assert entry["confirmed"] is True
    assert entry["owner_id"] == admin.id
    assert entry["args_keys"] == ["title"]


async def test_gateway_read_only_tool_execution_with_new_tools(database, actors, config) -> None:
    admin, _bob = actors
    await captures.create_capture(database, title="gateway cap", actor=admin)
    tool_registry = reset_tool_registry()
    gateway = AIGateway(
        AiConfig(enabled=True, provider="mock", model="mock-model"),
        db=database,
        tool_registry=tool_registry,
    )
    result = await gateway.execute_tool(
        "get_captures",
        {"limit": 5},
        owner_id=admin.id,
        actor_id=admin.id,
        context=_ctx(database, admin, config),
    )
    assert result.ok
    assert [item["title"] for item in result.result["captures"]] == ["gateway cap"]
    # Write tool through generic execute_tool without confirm is refused.
    denied = await gateway.execute_tool(
        "create_capture",
        {"title": "nope"},
        owner_id=admin.id,
        actor_id=admin.id,
        context=_ctx(database, admin, config),
    )
    assert not denied.ok and denied.status == "confirmation_required"
