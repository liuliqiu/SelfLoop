"""AI tool-call audit page/API tests (issue #23, mock provider only)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from auth_helpers import authed_client, login
from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.services import access, assistant, auth


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def _gateway(db: Any, responses: list[Any]) -> AIGateway:
    config = AiConfig(
        enabled=True,
        provider="mock",
        model="mock-model",
        budget_usd=10.0,
        rate_limit_per_minute=120,
    )
    provider = MockProvider(list(responses))
    return AIGateway(config, db=db, provider_factory=lambda profile: provider)


async def _run_admin_turn(app: Any) -> dict[str, Any]:
    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    gateway = _gateway(
        state.database,
        [
            _json(
                {
                    "tool_calls": [
                        {"name": "list_periods", "arguments": {}},
                        {"name": "list_periods", "arguments": {"kind": "bad"}},
                        {"name": "create_capture", "arguments": {"title": "nope"}},
                        {"name": "unknown_tool_xyz", "arguments": {}},
                    ]
                }
            ),
            _json({"answer": "admin 回答"}),
        ],
    )
    return await assistant.run_turn(state.database, state.config, admin, "查一下", gateway=gateway)


async def test_ai_audit_page_and_api_show_tool_rows_with_invocation_link(
    client: httpx.AsyncClient, app: Any
) -> None:
    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    turn = await _run_admin_turn(app)
    assert turn["ok"]
    conversation_id = turn["conversation"]["id"]

    # API: tool rows persisted; combined audit endpoint includes both lists.
    audit = await client.get("/api/v1/ai/audit")
    assert audit.status_code == 200
    payload = audit.json()
    tool_rows = payload["tool_invocations"]
    invocation_ids = {row["id"] for row in payload["invocations"]}
    assert len(payload["invocations"]) == 2
    assert len(tool_rows) == 4
    statuses = {row["tool"] + ":" + row["status"] for row in tool_rows}
    assert "list_periods:ok" in statuses
    assert "list_periods:invalid_args" in statuses
    assert "create_capture:rejected" in statuses
    assert "unknown_tool_xyz:rejected" in statuses
    for row in tool_rows:
        assert row["owner_id"] == admin.id
        assert row["invocation_id"] in invocation_ids
        assert row["conversation_id"] == conversation_id
        assert isinstance(row["duration_ms"], int)

    # Tool audit does not affect ai_invocations model-call usage stats.
    usage = await client.get("/api/v1/ai/usage")
    assert usage.status_code == 200
    usage_data = usage.json()
    assert usage_data["calls"] == 2
    assert usage_data["succeeded"] == 2
    assert usage_data["failed"] == 0

    # /ai/audit page shows per-tool rows (status/error/duration/invocation link).
    page = await client.get("/ai/audit")
    assert page.status_code == 200
    html = page.text
    assert "工具调用审计" in html
    assert 'data-tool-name="list_periods"' in html
    assert 'data-tool-status="invalid_args"' in html
    assert 'data-tool-name="create_capture"' in html
    assert 'data-tool-name="unknown_tool_xyz"' in html
    assert "data-tool-invocation" in html
    assert "ms" in html
    assert next(iter(invocation_ids)) in html
    # Existing model audit + usage blocks remain.
    assert "最近 AI 调用审计" in html
    assert "data-ai-usage" in html


async def test_tool_audit_owner_isolation_on_page_and_api(
    client: httpx.AsyncClient, app: Any
) -> None:
    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    await _run_admin_turn(app)

    bob_row = await auth.create_user(state.database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(state.database, bob_row["id"]))
    bob_gateway = _gateway(
        state.database,
        [
            _json({"tool_calls": [{"name": "list_periods", "arguments": {}}]}),
            _json({"answer": "bob 回答"}),
        ],
    )
    bob_turn = await assistant.run_turn(
        state.database, state.config, bob, "bob 查", gateway=bob_gateway
    )
    assert bob_turn["ok"]

    # Admin page shows only admin's tool rows (not bob's conversation/tools).
    admin_page = await client.get("/ai/audit")
    assert admin_page.status_code == 200
    assert "工具调用审计" in admin_page.text
    assert bob_turn["conversation"]["id"] not in admin_page.text
    bob_rows_api = await client.get("/api/v1/ai/tool-invocations")
    assert bob_rows_api.status_code == 200
    assert all(row["owner_id"] == admin.id for row in bob_rows_api.json()["items"])
    assert all(
        row["conversation_id"] != bob_turn["conversation"]["id"]
        for row in bob_rows_api.json()["items"]
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as bob_c:
        await login(bob_c, name="bob", password="pw-bob")
        bob_page = await bob_c.get("/ai/audit")
        assert bob_page.status_code == 200
        assert "工具调用审计" in bob_page.text
        bob_invocation_id = bob_turn["message"]["ai_generated"]["invocation_id"]
        assert bob_invocation_id in bob_page.text
        assert "unknown_tool_xyz" not in bob_page.text
        # Bob cannot peek at admin's space via owner_id.
        denied = await bob_c.get("/ai/audit", params={"owner_id": admin.id})
        assert denied.status_code == 404

    # Admin cannot see Bob's rows either (no admin bypass).
    async with authed_client(app) as admin_c:
        admin_api = await admin_c.get(
            "/api/v1/ai/tool-invocations", params={"conversation_id": "conv_any"}
        )
        assert admin_api.status_code == 200
        assert admin_api.json()["items"] == []
